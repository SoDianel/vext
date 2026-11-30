"""WinMM MIDI output: SysEx commands and musical channel messages."""

import ctypes
import time
import threading
from ctypes import wintypes


class Caps(ctypes.Structure):
    _fields_ = [("mid", wintypes.WORD), ("pid", wintypes.WORD), ("version", wintypes.UINT),
                ("name", ctypes.c_wchar * 32), ("technology", wintypes.WORD), ("voices", wintypes.WORD),
                ("notes", wintypes.WORD), ("channels", wintypes.WORD), ("support", wintypes.DWORD)]


class Header(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p), ("length", wintypes.DWORD), ("recorded", wintypes.DWORD),
                ("user", ctypes.c_size_t), ("flags", wintypes.DWORD), ("next", ctypes.c_void_p),
                ("reserved", ctypes.c_size_t), ("offset", wintypes.DWORD), ("reserved2", ctypes.c_size_t * 8)]


def _api():
    api = ctypes.WinDLL("winmm")
    api.midiOutGetDevCapsW.argtypes = [ctypes.c_size_t, ctypes.POINTER(Caps), wintypes.UINT]
    api.midiOutOpen.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.UINT, ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD]
    for name in ("midiOutPrepareHeader", "midiOutLongMsg", "midiOutUnprepareHeader"):
        getattr(api, name).argtypes = [wintypes.HANDLE, ctypes.POINTER(Header), wintypes.UINT]
    api.midiOutReset.argtypes = [wintypes.HANDLE]
    api.midiOutClose.argtypes = [wintypes.HANDLE]
    api.midiOutShortMsg.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.midiOutShortMsg.restype = wintypes.UINT
    return api


def _outputs(*, strict: bool = False) -> list[tuple[int, str]]:
    api = _api()
    names = []
    for index in range(api.midiOutGetNumDevs()):
        caps = Caps()
        if api.midiOutGetDevCapsW(index, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
            names.append((index, caps.name))
        elif strict:
            raise OSError(f"Could not inspect MIDI output {index}.")
    return names


def list_outputs(*, strict: bool = False) -> list[str]:
    return [name for _, name in _outputs(strict=strict)]


def send_sysex(name: str, message: bytes) -> None:
    stream_sysex(name, [message])


_persistent_outputs = {}
_persistent_lock = threading.Lock()


class _OutputSession:
    def __init__(self, name):
        indices = [index for index, candidate in _outputs() if candidate == name]
        if len(indices) != 1:
            raise ValueError(f"Cannot send to MIDI output {name!r}: the name is missing or ambiguous. Refresh devices and select a unique output.")
        self.name, self.api, self.handle = name, _api(), wintypes.HANDLE()
        self.lock = threading.Lock()
        self.closed = False
        if self.api.midiOutOpen(ctypes.byref(self.handle), indices[0], 0, 0, 0):
            raise OSError(f"Could not open MIDI output '{name}'. It may be busy or disconnected.")

    def send(self, message):
        with self.lock:
            if self.closed:
                raise OSError("The FL MIDI output session was closed.")
            _send_message(self.api, self.handle, self.name, message)

    def send_midi(self, message: bytes) -> None:
        """Send one channel or SysEx MIDI message on this open WinMM handle."""
        data = bytes(message)
        if not data:
            return
        with self.lock:
            if self.closed:
                raise OSError("The MIDI output session was closed.")
            if len(data) <= 3 and data[0] != 0xF0:
                packed = data[0]
                if len(data) > 1:
                    packed |= data[1] << 8
                if len(data) > 2:
                    packed |= data[2] << 16
                if self.api.midiOutShortMsg(self.handle, packed):
                    raise OSError(f"Could not send MIDI message to '{self.name}'.")
            else:
                _send_message(self.api, self.handle, self.name, data)

    def close(self):
        with self.lock:
            if not self.closed:
                self.api.midiOutClose(self.handle)
                self.closed = True


def _open_persistent_session(name: str) -> _OutputSession:
    with _persistent_lock:
        session = _persistent_outputs.get(name)
        if session is None:
            session = _OutputSession(name)
            _persistent_outputs[name] = session
        return session


def _discard_persistent_session(name: str, session: _OutputSession) -> None:
    with _persistent_lock:
        if _persistent_outputs.get(name) is session:
            _persistent_outputs.pop(name)
    session.close()


def send_midi(name: str, message: bytes) -> None:
    """Send one MIDI message to `name`, reusing a persistent WinMM output handle."""
    session = _open_persistent_session(name)
    try:
        session.send_midi(message)
    except Exception:
        _discard_persistent_session(name, session)
        raise


def close_outputs():
    with _persistent_lock:
        sessions = list(_persistent_outputs.values())
        _persistent_outputs.clear()
    for session in sessions:
        session.close()


def stream_sysex(name, messages, before_send=None, keep_open=False):
    session = _open_persistent_session(name) if keep_open else _OutputSession(name)
    try:
        for message in messages:
            if before_send:
                before_send(message)
            session.send(message)
    except Exception:
        if keep_open:
            _discard_persistent_session(name, session)
        else:
            session.close()
        raise
    finally:
        if not keep_open:
            session.close()


def _send_message(api, handle, name, message):
    data = ctypes.create_string_buffer(message)
    header = Header(data=ctypes.cast(data, ctypes.c_void_p), length=len(message))
    prepared = False
    queued = False
    try:
        if api.midiOutPrepareHeader(handle, ctypes.byref(header), ctypes.sizeof(header)):
            raise OSError(f"Could not prepare a command for MIDI output '{name}'.")
        prepared = True
        if api.midiOutLongMsg(handle, ctypes.byref(header), ctypes.sizeof(header)):
            raise OSError(f"Could not send a command to MIDI output '{name}'.")
        queued = True
        deadline = time.monotonic() + 2
        while not header.flags & 1:
            if time.monotonic() > deadline:
                raise OSError(f"MIDI output '{name}' timed out sending the command.")
            time.sleep(0.005)
    finally:
        # Reset emits note-off messages on every channel. Only use it to
        # reclaim a still-pending buffer, never after a completed command.
        if queued and not header.flags & 1:
            api.midiOutReset(handle)
        if prepared:
            api.midiOutUnprepareHeader(handle, ctypes.byref(header), ctypes.sizeof(header))
