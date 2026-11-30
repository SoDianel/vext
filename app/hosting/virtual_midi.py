"""VEXT's virtual MIDI cable: relays only authorized VEXT requests from the fixed VEXT MIDI port.

The port itself is provided by VEXT's own WinMM driver and host library (`vextmidi_host.dll`,
see `app/hosting/midi_host_lib.py`). `native()` returns a `HostShim` that exposes the same five
calls this module uses, so `Cable` stays independent of the host's C ABI.
"""
import ctypes
from ctypes import wintypes
import os
import struct
import threading
import time
from collections import deque

from app import midi_protocol

MAX_MESSAGE = 65535
AUTHORIZATION_TTL = 30.0
MAX_AUTHORIZATIONS = 32


def validate_name(name):
    if not name or not name.strip() or len(name.encode('utf-16-le')) // 2 > 31 or any(c in name for c in '\\/:*?"<>|') or any(ord(c) < 32 for c in name):
        raise ValueError('Port name must be nonempty, at most 31 UTF-16 units, and contain no path characters.')
    return name


def native():
    """The VEXT host shim. Raises OSError ('VEXT MIDI host library not found ...') when absent."""
    if os.name != 'nt' or struct.calcsize('P') != 8:
        raise RuntimeError('VEXT MIDI requires 64-bit Windows Python.')
    from app.hosting import midi_host_lib
    return midi_host_lib.HostShim(midi_host_lib.load())


def error(operation):
    from app.hosting import midi_host_lib
    code = ctypes.get_last_error()
    host_text = midi_host_lib.host_error_text(code)
    if host_text:
        return f'{operation} failed: {host_text}'
    return f'{operation} failed (Windows error {code}): {ctypes.FormatError(code).strip()}'


class Cable:
    def __init__(self, dll, name, messages_per_second=2000, bytes_per_second=262144, on_fault=None):
        validate_name(name)
        if messages_per_second < 1 or bytes_per_second < 1:
            raise ValueError('Rate limits must be positive.')
        self.dll, self.name = dll, name
        self.on_fault = on_fault
        self.message_limit, self.byte_limit = messages_per_second, bytes_per_second
        self.events = deque()
        self.byte_count = 0
        self.received = self.sent = self.ignored = self.failures = self.overflows = 0
        self.muted = False
        self.problem = ''
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.authorization_lock = threading.Lock()
        self.authorizations = {}
        self.close_lock = threading.Lock()
        self.handle = dll.virtualMIDICreatePortEx2(name, None, 0, MAX_MESSAGE, 1 | 12)
        if not self.handle:
            raise OSError(error('Create port (collision, inactive driver, version mismatch or resource exhaustion)'))
        self.thread = threading.Thread(target=self._read, name='midi-cable', daemon=True)
        try:
            self.thread.start()
        except BaseException:
            dll.virtualMIDIClosePort(self.handle)
            self.handle = None
            raise

    def authorize(self, request_id):
        """Allow exactly one copy of a current VEXT request through the cable.

        The host keeps its own copy (it enforces the same rule on its receive path), so the
        request is forwarded to it when the driver object supports that. A refusal by the host
        raises and leaves this table unchanged.
        """
        midi_protocol.command(request_id)  # validate before storing an authorization
        now = time.monotonic()
        with self.authorization_lock:
            self.authorizations = {key: expires for key, expires in self.authorizations.items() if expires > now}
            if len(self.authorizations) >= MAX_AUTHORIZATIONS:
                raise OSError('Too many pending VEXT MIDI requests.')
            forward = getattr(self.dll, 'authorize', None)
            if forward is not None:
                forward(request_id)
            self.authorizations[request_id] = now + AUTHORIZATION_TTL

    def revoke(self, request_id):
        with self.authorization_lock:
            self.authorizations.pop(request_id, None)
            forward = getattr(self.dll, 'revoke', None)
            if forward is not None:
                try:
                    forward(request_id)
                except (OSError, ValueError):
                    pass  # the host is gone or never held it; the local table is already clear

    def _consume(self, message):
        request_id = midi_protocol.request_id(message)
        if request_id is None:
            return False
        with self.authorization_lock:
            expires = self.authorizations.pop(request_id, None)
        return expires is not None and expires > time.monotonic()

    def _receive(self, buffer):
        size = wintypes.DWORD(MAX_MESSAGE)
        if not self.dll.virtualMIDIGetData(self.handle, buffer, ctypes.byref(size)):
            if not self.stopping.is_set():
                self.failures += 1
                if size.value > MAX_MESSAGE:
                    self.overflows += 1
                self.problem = error('Receive (driver may be disabled, unavailable or require a larger buffer)')
                self.muted = True
            return None
        if self.stopping.is_set():
            return None
        self.received += 1
        if not 0 < size.value <= MAX_MESSAGE:
            self.overflows += 1
            self.muted = True
            self.problem = 'Invalid MIDI message size; cable muted.'
            return None
        return size.value

    def _within_limits(self, length):
        now = time.monotonic()
        while self.events and now - self.events[0][0] >= 1:
            self.byte_count -= self.events.popleft()[1]
        if len(self.events) >= self.message_limit or self.byte_count + length > self.byte_limit:
            self.overflows += 1
            self.muted = True
            self.problem = 'Rate/size limit exceeded; cable muted. Stop and restart after removing feedback.'
            return False
        self.events.append((now, length))
        self.byte_count += length
        return True

    def _relay(self, buffer, length):
        if not self._consume(bytes(buffer[:length])):
            self.ignored += 1
            return True
        if not self._within_limits(length):
            return False
        with self.lock:
            if self.stopping.is_set():
                return False
            if not self.dll.virtualMIDISendData(self.handle, buffer, length):
                self.failures += 1
                self.muted = True
                self.problem = error('Send (driver may be disabled or unavailable)')
                return False
            self.sent += 1
        return True

    def _read(self):
        buffer = (ctypes.c_ubyte * MAX_MESSAGE)()
        try:
            while not self.stopping.is_set():
                length = self._receive(buffer)
                if length is None or not self._relay(buffer, length):
                    break
        except Exception as exc:
            self.failures += 1
            self.muted = True
            self.problem = f'Relay failed: {exc}'
        finally:
            if self.muted and self.on_fault:
                try:
                    self.on_fault(self.problem)
                except Exception:
                    pass

    def close(self):
        with self.close_lock:
            self._close()

    def _close(self):
        if self.handle is None:
            return
        self.stopping.set()
        # Shutdown unblocks a pending read; serialise against sends.
        if not self.lock.acquire(timeout=5):
            raise RuntimeError('Send did not stop; port retained until process exit.')
        try:
            if not self.dll.virtualMIDIShutdown(self.handle):
                self.problem = self.problem or error('Shutdown')
        finally:
            self.lock.release()
        self.thread.join(5)
        if self.thread.is_alive():
            # Never close/unload a port while a native read is still using it.
            raise RuntimeError('Receive did not stop; port retained until process exit.')
        self.dll.virtualMIDIClosePort(self.handle)
        self.handle = None
