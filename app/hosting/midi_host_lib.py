"""ctypes binding to VEXT's own virtual MIDI host library (vextmidi_host.dll).

Nothing here loads the DLL at import time. `find_dll()` only looks at files, and
`load()` raises OSError when the library is missing or cannot be bound.

`HostShim` implements the five functions that `app.hosting.virtual_midi.Cable` calls
on its `dll` argument, so the cable code does not change shape. It also forwards
request authorization to the host, which enforces the same rule on its receive path.
"""
import ctypes
import glob
import json
import os
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

PORT_NAME = 'VEXT'
DLL_NAME = 'vextmidi_host.dll'
SETUP_NAME = 'vextmidi-setup.exe'
PACKAGED_DIR_NAME = 'vextmidi'  # packaged layout: <app dir>\vextmidi\ (helper + payload)
PAYLOAD_DIR_NAME = 'payload'  # <app dir>\vextmidi\payload\ (vextmidi64.dll, vextmidi32.dll, manifest.json)
ENV_DLL = 'VEXT_MIDI_HOST_DLL'
ROOT = Path(__file__).resolve().parents[2]  # repository root (app/hosting/ -> app/ -> root)

REQUEST_ID_LEN = 32
POLL_BUFFER = 65536  # largest message (65535) plus the kind byte, as the host requires
MAX_MESSAGE = 65535
POLL_SLICE_MS = 100
SEND_RETRIES = 5

# Host return codes (see desktop/vextmidi/host/src/ffi.rs).
ERR_ARG = -1
ERR_BUFFER_TOO_SMALL = -2
ERR_CORRUPT = -3
ERR_OS = -4
ERR_FULL = -7
ERR_INVALID = -8
ERR_AUTH = -9
ERR_ALREADY_RUNNING = -10
ERR_LAYOUT = -11
ERR_PANIC = -12
ERR_SECTION_TOO_SMALL = -13

# Host failures reach ctypes.get_last_error() as codes in the customer-defined Windows error
# range (bit 29 set), so error() can recognise them and print the text below instead of
# asking FormatError for a message that does not exist.
HOST_ERROR_BASE = 0x20000000
ABORTED = 0x20000100  # shutdown requested while waiting for a message
UNKNOWN_PORT = 0x20000101
ALREADY_OPEN = 0x20000102  # the shim already holds the port (one per process)

HOST_ERROR_TEXT = {
    ERR_ARG: 'invalid argument to the VEXT MIDI host',
    ERR_BUFFER_TOO_SMALL: 'message larger than the receive buffer',
    ERR_CORRUPT: 'shared-memory record failed its integrity checks',
    ERR_OS: 'a Windows call failed inside the VEXT MIDI host',
    ERR_FULL: 'the outbound queue is full (retry later)',
    ERR_INVALID: 'message shape refused (SysEx must start with F0 and end with F7; short messages are 1 to 3 bytes)',
    ERR_AUTH: 'VEXT MIDI request refused (malformed request id or too many pending requests)',
    ERR_ALREADY_RUNNING: 'another VEXT MIDI host is already running',
    ERR_LAYOUT: 'internal layout check failed in the VEXT MIDI host',
    ERR_PANIC: 'internal error in the VEXT MIDI host',
    ERR_SECTION_TOO_SMALL: 'an older VEXT MIDI shared section is too small; it was left untouched',
}


class HostCodeError(OSError):
    """A host call returned a negative code."""

    def __init__(self, operation, code):
        self.code = code
        self.operation = operation
        super().__init__(f'{operation} failed: {HOST_ERROR_TEXT.get(code, f"host error {code}")}')


SHIM_TEXT = {
    ABORTED: 'the port was shut down',
    UNKNOWN_PORT: f"unknown port (only '{PORT_NAME}' is provided)",
    ALREADY_OPEN: 'the VEXT port is already open in this process',
}


def code_for_host_error(code):
    """Last-error value (customer-defined Windows range) for a host failure code."""
    return HOST_ERROR_BASE | (-code & 0xFF)


def host_error_text(code):
    """Readable text for a last-error value this module produced, else None."""
    if code in SHIM_TEXT:
        return SHIM_TEXT[code]
    if code & 0xFFFFFF00 == HOST_ERROR_BASE:
        return HOST_ERROR_TEXT.get(-(code & 0xFF), f'host error {-(code & 0xFF)}')
    return None


def _search_dirs():
    """Yields candidate DLL paths in search order (existence not checked)."""
    env = os.environ.get(ENV_DLL, '').strip()
    if env:
        yield Path(env)
    if getattr(sys, 'frozen', False):
        exe_dir = Path(sys.executable).resolve().parent
        yield exe_dir / DLL_NAME
        yield exe_dir / '_internal' / DLL_NAME
        yield exe_dir / PACKAGED_DIR_NAME / DLL_NAME
    dev = ROOT / 'desktop' / 'vextmidi'
    yield dev / 'target' / 'release' / DLL_NAME
    # Any other build tree (target-a1, target-b2, ...), newest first.
    builds = [Path(p) for p in glob.glob(str(dev / 'target-*' / 'release' / DLL_NAME))]
    for path in sorted(builds, key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True):
        yield path


def find_dll():
    """First existing candidate, or None."""
    for path in _search_dirs():
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


class HostLibrary:
    """The host C ABI with argtypes and restypes set for every export."""

    def __init__(self, path):
        if not hasattr(ctypes, 'WinDLL'):
            raise OSError('The VEXT MIDI host library needs Windows.')
        self.path = Path(path)
        try:
            dll = ctypes.WinDLL(str(self.path), use_last_error=True)
        except OSError as exc:
            raise OSError(f'Loading {self.path} failed: {exc}') from exc
        handle = ctypes.c_void_p
        size = ctypes.c_size_t
        i32 = ctypes.c_int32
        spec = {
            'vextmidi_host_start': ([], handle),
            'vextmidi_host_stop': ([handle], None),
            'vextmidi_host_send': ([handle, ctypes.c_void_p, size], i32),
            'vextmidi_host_poll': ([handle, ctypes.c_void_p, size, i32], i32),
            'vextmidi_host_authorize': ([handle, ctypes.c_void_p], i32),
            'vextmidi_host_revoke': ([handle, ctypes.c_void_p], i32),
            'vextmidi_host_stats_json': ([handle, ctypes.c_void_p, size], i32),
            'vextmidi_host_last_error': ([], i32),
        }
        self._fn = {}
        for name, (args, restype) in spec.items():
            try:
                fn = getattr(dll, name)
            except AttributeError as exc:
                raise OSError(f'{self.path} is not a VEXT MIDI host library (missing {name}).') from exc
            fn.argtypes = args
            fn.restype = restype
            self._fn[name] = fn
        self._dll = dll  # keeps the module mapped

    def _last(self):
        return int(self._fn['vextmidi_host_last_error']())

    def start(self):
        """Opens the host and returns its opaque handle. Raises HostCodeError."""
        handle = self._fn['vextmidi_host_start']()
        if not handle:
            code = self._last()
            raise HostCodeError('Start VEXT MIDI host', code if code < 0 else ERR_OS)
        return int(handle)

    def stop(self, handle):
        self._fn['vextmidi_host_stop'](handle)

    def send(self, handle, data):
        """Queues one message for the driver's input side. Raises HostCodeError."""
        if not data:
            raise HostCodeError('Send to VEXT MIDI host', ERR_ARG)
        code = int(self._fn['vextmidi_host_send'](handle, data, len(data)))
        if code < 0:
            raise HostCodeError('Send to VEXT MIDI host', code)

    def poll(self, handle, buffer, timeout_ms):
        """Next message from the driver's output side.

        Returns 0 on timeout. Otherwise returns the byte count written into `buffer`
        (buffer[0] is the kind, buffer[1:count] the payload). Raises HostCodeError.
        """
        cap = ctypes.sizeof(buffer)
        code = int(self._fn['vextmidi_host_poll'](handle, buffer, cap, int(timeout_ms)))
        if code < 0:
            raise HostCodeError('Receive from VEXT MIDI host', code)
        return code

    def authorize(self, handle, request_id):
        """Grants one request id. Raises ValueError for a malformed id, HostCodeError otherwise."""
        raw = _request_bytes(request_id)
        code = int(self._fn['vextmidi_host_authorize'](handle, raw))
        if code < 0:
            raise HostCodeError('Authorize VEXT MIDI request', code)

    def revoke(self, handle, request_id):
        raw = _request_bytes(request_id)
        return int(self._fn['vextmidi_host_revoke'](handle, raw)) == 1

    def stats(self, handle):
        buf = ctypes.create_string_buffer(65536)
        n = int(self._fn['vextmidi_host_stats_json'](handle, buf, len(buf)))
        if n < 0:
            raise HostCodeError('Read VEXT MIDI host statistics', n)
        return json.loads(buf.raw[:n].decode('ascii'))


def _request_bytes(request_id):
    """Exactly 32 lowercase hex bytes: the host reads exactly 32 bytes from the pointer."""
    if not isinstance(request_id, str) or len(request_id) != REQUEST_ID_LEN or \
            any(c not in '0123456789abcdef' for c in request_id):
        raise ValueError('Invalid VEXT MIDI request ID.')
    return request_id.encode('ascii')


def load(path=None):
    """Binds the host library found by `find_dll()` (or `path`). Raises OSError if absent."""
    found = Path(path) if path else find_dll()
    if found is None:
        raise OSError(f'VEXT MIDI host library not found ({DLL_NAME}). Build desktop/vextmidi, '
                      f'set {ENV_DLL}, or ship the library next to VEXT.')
    return HostLibrary(found)


class _Port:
    def __init__(self, handle):
        self.handle = handle
        self.shutdown = threading.Event()
        self.scratch = (ctypes.c_ubyte * POLL_BUFFER)()


class HostShim:
    """Stands in for the teVirtualMIDI function table that `Cable` uses.

    One shim holds at most one open port (the host is single-instance per machine). The
    `virtualMIDI*` methods mirror the old signatures; failures set ctypes' last error to a
    value `virtual_midi.error()` can print.
    """

    def __init__(self, library):
        self.lib = library
        self._lock = threading.Lock()
        self._port = None
        self._token = 0  # the handle VEXT's Cable holds for the open port; 0 = none

    # -- helpers -------------------------------------------------------------------------

    @staticmethod
    def _fail(code):
        ctypes.set_last_error(code)
        return False

    def _current(self, token):
        """The open port when `token` is the live handle, else None."""
        port = self._port
        if port is None or not token or token != self._token:
            return None
        return port

    # -- the five calls Cable makes --------------------------------------------------------

    def virtualMIDICreatePortEx2(self, name, _unused, _unused_size, _max_message, _flags):
        if name != PORT_NAME:
            ctypes.set_last_error(UNKNOWN_PORT)
            return None
        with self._lock:
            if self._port is not None:
                ctypes.set_last_error(ALREADY_OPEN)
                return None
            try:
                handle = self.lib.start()
            except HostCodeError as exc:
                ctypes.set_last_error(code_for_host_error(exc.code))
                return None
            self._token += 1
            self._port = _Port(handle)
            return self._token

    def virtualMIDIGetData(self, token, buffer, size_ref):
        """Blocks until one message arrives or the port is shut down.

        Copies the payload (without the kind byte) into `buffer` and writes its length through
        `size_ref`. Returns False on shutdown or failure.
        """
        port = self._current(token)
        if port is None:
            return self._fail(code_for_host_error(ERR_ARG))
        size = ctypes.cast(size_ref, ctypes.POINTER(wintypes.DWORD)).contents
        capacity = ctypes.sizeof(buffer)
        while not port.shutdown.is_set():
            try:
                count = self.lib.poll(port.handle, port.scratch, POLL_SLICE_MS)
            except HostCodeError as exc:
                return self._fail(code_for_host_error(exc.code))
            # 0 is a timeout. 1 is a record with no payload (e.g. a WinMM RESET control record
            # forwarded by the driver): it is not a message, so never return it as one.
            if count <= 1:
                continue
            length = count - 1
            if length > capacity:
                size.value = length
                return self._fail(code_for_host_error(ERR_BUFFER_TOO_SMALL))
            ctypes.memmove(buffer, ctypes.addressof(port.scratch) + 1, length)
            size.value = length
            return True
        return self._fail(ABORTED)

    def virtualMIDISendData(self, token, buffer, length):
        port = self._current(token)
        if port is None or not 0 < length <= ctypes.sizeof(buffer):
            return self._fail(code_for_host_error(ERR_ARG))
        data = ctypes.string_at(ctypes.addressof(buffer), length)
        for attempt in range(SEND_RETRIES):
            try:
                self.lib.send(port.handle, data)
                return True
            except HostCodeError as exc:
                if exc.code != ERR_FULL or attempt == SEND_RETRIES - 1:
                    return self._fail(code_for_host_error(exc.code))
                time.sleep(0.01)  # outbound ring full: give the driver a moment to drain it
        return False  # not reached: the last attempt returns above

    def virtualMIDIShutdown(self, token):
        port = self._current(token)
        if port is None:
            return False
        port.shutdown.set()  # unblocks GetData within one poll slice
        return True

    def virtualMIDIClosePort(self, token):
        with self._lock:
            port = self._current(token)
            if port is None:
                return
            self._port = None
            port.shutdown.set()
            self.lib.stop(port.handle)

    # -- authorization (the host enforces it on its receive path too) ----------------------

    def authorize(self, request_id):
        _request_bytes(request_id)  # validated before any native call: the host reads exactly 32 bytes
        with self._lock:
            port = self._port
        if port is None:
            raise OSError('The VEXT MIDI host is not running.')
        self.lib.authorize(port.handle, request_id)

    def revoke(self, request_id):
        _request_bytes(request_id)
        with self._lock:
            port = self._port
        if port is None:
            return False
        try:
            return self.lib.revoke(port.handle, request_id)
        except (ValueError, OSError):
            return False

    def stats(self):
        with self._lock:
            port = self._port
        return self.lib.stats(port.handle) if port is not None else {}
