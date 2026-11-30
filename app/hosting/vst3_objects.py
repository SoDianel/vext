"""Host-side COM objects for VEXT's native VST3 host: the objects VEXT exposes TO a plugin.

The plugin calls into these through vtables VEXT builds from ctypes callbacks (see ComObject). Contrast with
app/hosting/vst3_abi.py, which holds the ABI for calling INTO the plugin.

Every callback body is wrapped by _guard: an exception becomes a safe return value (kResultFalse, 0 or NULL)
and never unwinds into plugin code.

Interfaces here: IComponentHandler, IHostApplication, IMessage, IAttributeList, IPlugFrame, IBStream, IEventList,
IParameterChanges and IParamValueQueue. Pure ctypes and threading at module level, so it imports in the 32-bit
worker.
"""

import ctypes
import threading
from ctypes import POINTER, c_char_p, c_double, c_int32, c_int64, c_uint32, c_void_p
from typing import Callable

from app.hosting.vst3_abi import (
    Event,
    IID_FUnknown,
    IID_IAttributeList,
    IID_IAudioProcessor,
    IID_IBStream,
    IID_IComponent,
    IID_IComponentHandler,
    IID_IConnectionPoint,
    IID_IEditController,
    IID_IEventList,
    IID_IHostApplication,
    IID_IMessage,
    IID_IMidiMapping,
    IID_IParamValueQueue,
    IID_IParameterChanges,
    IID_IPlugFrame,
    IID_IPlugInterfaceSupport,
    IID_IPlugView,
    IID_IPlugViewContentScaleSupport,
    IID_IProcessContextRequirements,
    ViewRect,
    kAfterTouch,
    kChordEvent,
    kCtrlPolyPressure,
    kCtrlProgramChange,
    kDataEvent,
    kIBSeekCur,
    kIBSeekEnd,
    kIBSeekSet,
    kInvalidArgument,
    kLegacyMIDICCOutEvent,
    kNoInterface,
    kNoteExpressionTextEvent,
    kNoteExpressionValueEvent,
    kNoteOffEvent,
    kNoteOnEvent,
    kPitchBend,
    kPolyPressureEvent,
    kResultFalse,
    kResultOk,
    kScaleEvent,
)

def _guard(default, fn):
    """Wrap a vtable callback: any exception is reported and `default` returned instead."""

    def call(*args):
        try:
            return fn(*args)
        except Exception:
            import traceback

            traceback.print_exc()
            return default

    return call


def _cb(restype, argtypes: tuple, fn, default):
    """A vtable entry: `fn(this, *args)` as a ctypes callback that never raises into the plugin."""
    return ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(_guard(default, fn))


# ---------- COM base ----------

class ComObject:
    """A COM object made in Python: a vtable of ctypes callbacks with thread-safe reference counting."""

    def __init__(self, iids: tuple, methods: list, *, on_zero: Callable[["ComObject"], None] | None = None):
        self._iids = {IID_FUnknown, *iids}
        self._refcount = 1
        self._ref_lock = threading.Lock()
        self._on_zero = on_zero
        base = [
            _cb(c_int32, (c_void_p, POINTER(c_void_p)), self._qi, kNoInterface),
            _cb(c_uint32, (), self._add_ref, 1),
            _cb(c_uint32, (), self._release_ref, 0),
        ]
        self._callbacks = base + methods  # kept alive here
        self._vtable = (c_void_p * len(self._callbacks))(*[ctypes.cast(f, c_void_p) for f in self._callbacks])
        self._object = (c_void_p * 1)(ctypes.addressof(self._vtable))
        self.ptr = ctypes.addressof(self._object)

    def _add_ref(self, _this=None) -> int:
        with self._ref_lock:
            self._refcount += 1
            return self._refcount

    def _release_ref(self, _this=None) -> int:
        with self._ref_lock:
            if self._refcount > 0:
                self._refcount -= 1
            rc = self._refcount
        if rc == 0 and self._on_zero is not None:
            self._on_zero(self)
        return rc

    def _qi(self, _this, iid, out):
        if not out:
            return kInvalidArgument
        if iid and bytes(ctypes.string_at(iid, 16)) in self._iids:
            self._add_ref()
            out[0] = self.ptr
            return kResultOk
        out[0] = None
        return kNoInterface


class AttributeList(ComObject):
    def __init__(self, *, on_zero: Callable[["ComObject"], None] | None = None):
        self.values: dict = {}
        self._buffers: dict = {}
        super().__init__((IID_IAttributeList,), [
            _cb(c_int32, (c_char_p, ctypes.c_int64), lambda _t, k, v: self._set(k, int(v)), kResultFalse),
            _cb(c_int32, (c_char_p, POINTER(c_int64)), lambda _t, k, out: self._get(k, out, int), kResultFalse),
            _cb(c_int32, (c_char_p, c_double), lambda _t, k, v: self._set(k, float(v)), kResultFalse),
            _cb(c_int32, (c_char_p, POINTER(c_double)), lambda _t, k, out: self._get(k, out, float), kResultFalse),
            _cb(c_int32, (c_char_p, ctypes.c_wchar_p), lambda _t, k, v: self._set(k, v or ""), kResultFalse),
            _cb(c_int32, (c_char_p, c_void_p, c_uint32), self._get_string, kResultFalse),
            _cb(c_int32, (c_char_p, c_void_p, c_uint32), self._set_binary, kResultFalse),
            _cb(c_int32, (c_char_p, POINTER(c_void_p), POINTER(c_uint32)), self._get_binary, kResultFalse),
        ], on_zero=on_zero)

    def _set(self, key, value) -> int:
        if not key:
            return kInvalidArgument
        self.values[key] = value
        return kResultOk

    def _set_binary(self, _t, key, data, size) -> int:
        if not key or (size and not data):
            return kInvalidArgument
        self.values[key] = ctypes.string_at(data, size) if data and size else b""
        return kResultOk

    def _get(self, key, out, kind) -> int:
        if not key:
            return kInvalidArgument
        value = self.values.get(key)
        if not isinstance(value, (int, float)) or not out:
            return kResultFalse
        out[0] = kind(value)
        return kResultOk

    def _get_string(self, _t, key, out, size_bytes) -> int:
        if not key:
            return kInvalidArgument
        value = self.values.get(key)
        if not isinstance(value, str) or not out or size_bytes < 2:
            return kResultFalse
        data = (value[: size_bytes // 2 - 1] + "\0").encode("utf-16-le")
        ctypes.memmove(out, data, len(data))
        return kResultOk

    def _get_binary(self, _t, key, data_out, size_out) -> int:
        if not key:
            return kInvalidArgument
        value = self.values.get(key)
        if not isinstance(value, bytes) or not data_out or not size_out:
            return kResultFalse
        buf = self._buffers[key] = ctypes.create_string_buffer(value, len(value) or 1)
        data_out[0] = ctypes.addressof(buf)
        size_out[0] = len(value)
        return kResultOk


class Message(ComObject):
    def __init__(self, *, on_zero: Callable[["ComObject"], None] | None = None):
        self.id = b""
        self._id_buf = ctypes.create_string_buffer(b"", 1)  # NUL-terminated copy of id, kept alive for getMessageID
        self.attributes = AttributeList()
        super().__init__((IID_IMessage,), [
            _cb(c_void_p, (), self._get_id, None),  # getMessageID (returns a pointer, so the buffer stays alive)
            _cb(None, (c_char_p,), self._set_id, None),  # setMessageID
            _cb(c_void_p, (), lambda _t: self.attributes.ptr, None),
        ], on_zero=on_zero)

    def _get_id(self, _t):
        return ctypes.addressof(self._id_buf)

    def _set_id(self, _t, mid) -> None:
        self.id = bytes(mid or b"")
        self._id_buf = ctypes.create_string_buffer(self.id, len(self.id) + 1)


class PlugInterfaceSupport(ComObject):
    """IPlugInterfaceSupport: which plugin-side interfaces this host can use. Plugins ask the host context for it
    (isPlugInterfaceSupported) before offering optional interfaces such as IPlugViewContentScaleSupport."""

    SUPPORTED = frozenset((
        IID_IComponent,
        IID_IAudioProcessor,
        IID_IEditController,
        IID_IConnectionPoint,
        IID_IMidiMapping,
        IID_IProcessContextRequirements,
        IID_IPlugView,
        IID_IPlugViewContentScaleSupport,
    ))

    def __init__(self, owner: ComObject | None = None):
        self._owner = owner
        super().__init__((IID_IPlugInterfaceSupport,), [
            _cb(c_int32, (c_void_p,), self._supported, kResultFalse),
        ])

    def _qi(self, _this, iid, out):
        if not out:
            return kInvalidArgument
        if self._owner is not None and iid and bytes(ctypes.string_at(iid, 16)) != IID_IPlugInterfaceSupport:
            return self._owner._qi(_this, iid, out)
        return super()._qi(_this, iid, out)

    def _supported(self, _t, iid) -> int:
        if not iid:
            return kInvalidArgument
        return kResultOk if bytes(ctypes.string_at(iid, 16)) in self.SUPPORTED else kResultFalse


class HostApplication(ComObject):
    """IHostApplication: the host's name, and messages for IConnectionPoint. Also answers QueryInterface for
    IPlugInterfaceSupport."""

    MAX_LIVE = 4096

    def __init__(self):
        self._live: dict[int, ComObject] = {}
        self._live_lock = threading.Lock()
        self._support = PlugInterfaceSupport(owner=self)
        super().__init__((IID_IHostApplication,), [
            _cb(c_int32, (c_void_p,), self._name, kResultFalse),
            _cb(c_int32, (c_void_p, c_void_p, POINTER(c_void_p)), self._create, kResultFalse),
        ])

    def _qi(self, _this, iid, out):
        if not out:
            return kInvalidArgument
        if iid and bytes(ctypes.string_at(iid, 16)) == IID_IPlugInterfaceSupport:
            self._support._add_ref()
            out[0] = self._support.ptr
            return kResultOk
        return super()._qi(_this, iid, out)

    def _drop_made(self, obj: ComObject) -> None:
        with self._live_lock:
            self._live.pop(obj.ptr, None)

    @staticmethod
    def _name(_t, out) -> int:
        if not out:
            return kResultFalse
        data = "VEXT\0".encode("utf-16-le")
        ctypes.memmove(out, data, len(data))
        return kResultOk

    def _create(self, _t, cid, iid, out) -> int:
        if not out:
            return kInvalidArgument
        if not cid or not iid:
            out[0] = None
            return kInvalidArgument
        cid_bytes = bytes(ctypes.string_at(cid, 16))
        iid_bytes = bytes(ctypes.string_at(iid, 16))
        if cid_bytes == IID_IMessage:
            obj: ComObject = Message(on_zero=self._drop_made)
        elif cid_bytes == IID_IAttributeList:
            obj = AttributeList(on_zero=self._drop_made)
        else:
            out[0] = None
            return kNoInterface
        if iid_bytes not in obj._iids:
            out[0] = None
            return kNoInterface
        with self._live_lock:
            if len(self._live) >= self.MAX_LIVE:
                # Cap leaked objects from plugins that omit Release().
                self._live.pop(next(iter(self._live)), None)
            self._live[obj.ptr] = obj
        out[0] = obj.ptr
        return kResultOk


class ComponentHandler(ComObject):
    """IComponentHandler. Edits from the editor are queued for the processor (take_edits); a restart request
    records flags and forwards to on_restart(flags) without reentrant restart."""

    def __init__(self, on_restart: Callable[[int], None] | None = None):
        self._on_restart = on_restart
        self._lock = threading.Lock()
        self._edits: dict[int, float] = {}  # id -> latest value, in first-edit order
        self._editing: set[int] = set()
        self._restart_flags = 0
        self._in_restart = False
        super().__init__((IID_IComponentHandler,), [
            _cb(c_int32, (c_uint32,), self._begin_edit, kResultFalse),  # beginEdit
            _cb(c_int32, (c_uint32, c_double), self._perform_edit, kResultFalse),  # performEdit
            _cb(c_int32, (c_uint32,), self._end_edit, kResultFalse),  # endEdit
            _cb(c_int32, (c_int32,), self._restart, kResultFalse),  # restartComponent
        ])

    def _begin_edit(self, _t, param_id) -> int:
        with self._lock:
            self._editing.add(int(param_id))
        return kResultOk

    def _perform_edit(self, _t, param_id, value) -> int:
        with self._lock:
            self._edits[int(param_id)] = float(value)
        return kResultOk

    def _end_edit(self, _t, param_id) -> int:
        with self._lock:
            self._editing.discard(int(param_id))
        return kResultOk

    def _restart(self, _t, flags) -> int:
        value = int(flags)
        with self._lock:
            self._restart_flags |= value
            if self._in_restart:
                return kResultOk
            self._in_restart = True
        try:
            if self._on_restart is not None:
                self._on_restart(value)
        finally:
            with self._lock:
                self._in_restart = False
        return kResultOk

    def take_edits(self) -> list[tuple[int, float]]:
        """The queued edits, latest value per id, in first-edit order. The queue is emptied."""
        with self._lock:
            edits, self._edits = self._edits, {}
        return list(edits.items())

    def take_restart_flags(self) -> int:
        """Return accumulated restartComponent flags and clear them."""
        with self._lock:
            flags, self._restart_flags = self._restart_flags, 0
        return flags


class PlugFrame(ComObject):
    """IPlugFrame: the editor asks for another size."""

    def __init__(self, on_resize):
        self._on_resize = on_resize
        super().__init__((IID_IPlugFrame,), [
            _cb(c_int32, (c_void_p, POINTER(ViewRect)), self._resize, kResultFalse),
        ])

    def _resize(self, _t, _view, rect) -> int:
        if rect:
            r = rect[0]
            self._on_resize(r.right - r.left, r.bottom - r.top)
        return kResultOk


class MemoryStream(ComObject):
    """IBStream over a bytearray."""

    def __init__(self, data: bytes = b""):
        self._data = bytearray(data)
        self._pos = 0
        super().__init__((IID_IBStream,), [
            _cb(c_int32, (c_void_p, c_int32, POINTER(c_int32)), self._read, kResultFalse),
            _cb(c_int32, (c_void_p, c_int32, POINTER(c_int32)), self._write, kResultFalse),
            _cb(c_int32, (c_int64, c_int32, POINTER(c_int64)), self._seek, kResultFalse),
            _cb(c_int32, (POINTER(c_int64),), self._tell, kResultFalse),
        ])

    def _read(self, _t, buffer, num_bytes, num_read) -> int:
        n = int(num_bytes)
        if n < 0 or (n and not buffer):
            return kInvalidArgument
        take = min(n, max(0, len(self._data) - self._pos))  # a short read at the end is fine
        if take:
            ctypes.memmove(buffer, bytes(self._data[self._pos:self._pos + take]), take)
            self._pos += take
        if num_read:
            num_read[0] = take
        return kResultOk

    def _write(self, _t, buffer, num_bytes, num_written) -> int:
        n = int(num_bytes)
        if n < 0 or (n and not buffer):
            return kInvalidArgument
        chunk = ctypes.string_at(buffer, n) if n else b""
        end = self._pos + n
        if end > len(self._data):
            self._data.extend(b"\0" * (end - len(self._data)))  # writing past the end grows the stream
        self._data[self._pos:end] = chunk
        self._pos = end
        if num_written:
            num_written[0] = n
        return kResultOk

    def _seek(self, _t, offset, mode, result) -> int:
        base = {kIBSeekSet: 0, kIBSeekCur: self._pos, kIBSeekEnd: len(self._data)}.get(int(mode))
        if base is None:
            return kInvalidArgument
        new_pos = base + int(offset)
        if new_pos < 0:
            return kInvalidArgument
        self._pos = new_pos  # seeking past the end is allowed
        if result:
            result[0] = new_pos
        return kResultOk

    def _tell(self, _t, pos) -> int:
        if not pos:
            return kInvalidArgument
        pos[0] = self._pos
        return kResultOk

    def getvalue(self) -> bytes:
        return bytes(self._data)

    def rewind(self) -> None:
        self._pos = 0


def _clamp_7bit(value: float, scale: float = 1.0) -> int:
    return max(0, min(127, round(float(value) * scale)))


def _legacy_midi_bytes(ch: int, ctrl: int, val1: int, val2: int) -> bytes | None:
    if not (0 <= ch <= 15):
        return None
    v1, v2 = val1 & 0x7F, val2 & 0x7F
    if 0 <= ctrl <= 127:
        return bytes([0xB0 | ch, ctrl, v1])
    if ctrl == kAfterTouch:
        return bytes([0xD0 | ch, v1])
    if ctrl == kPitchBend:
        return bytes([0xE0 | ch, v1, v2])
    if ctrl == kCtrlProgramChange:
        return bytes([0xC0 | ch, v1])
    if ctrl == kCtrlPolyPressure:
        return bytes([0xA0 | ch, v1, v2])
    return None


def _note_event_dict(kind: int, offset: int, ev: Event) -> dict:
    if kind == kNoteOnEvent:
        n = ev.u.noteOn
        ch, pitch = int(n.channel), int(n.pitch)
        midi = bytes([0x90 | ch, max(0, min(127, pitch)), _clamp_7bit(n.velocity, 127.0)]) if 0 <= ch <= 15 else None
        return {
            "type": "note_on",
            "offset": offset,
            "channel": ch,
            "pitch": pitch,
            "velocity": float(n.velocity),
            "tuning": float(n.tuning),
            "length": int(n.length),
            "note_id": int(n.noteId),
            "midi": midi,
        }
    if kind == kNoteOffEvent:
        n = ev.u.noteOff
        ch, pitch = int(n.channel), int(n.pitch)
        midi = bytes([0x80 | ch, max(0, min(127, pitch)), _clamp_7bit(n.velocity, 127.0)]) if 0 <= ch <= 15 else None
        return {
            "type": "note_off",
            "offset": offset,
            "channel": ch,
            "pitch": pitch,
            "velocity": float(n.velocity),
            "tuning": float(n.tuning),
            "note_id": int(n.noteId),
            "midi": midi,
        }
    p = ev.u.polyPressure
    ch, pitch = int(p.channel), int(p.pitch)
    midi = bytes([0xA0 | ch, max(0, min(127, pitch)), _clamp_7bit(p.pressure, 127.0)]) if 0 <= ch <= 15 else None
    return {
        "type": "poly_pressure",
        "offset": offset,
        "channel": ch,
        "pitch": pitch,
        "pressure": float(p.pressure),
        "note_id": int(p.noteId),
        "midi": midi,
    }


def _event_to_dict(ev: Event) -> dict:
    kind = int(ev.type)
    offset = int(ev.sampleOffset)
    if kind in (kNoteOnEvent, kNoteOffEvent, kPolyPressureEvent):
        return _note_event_dict(kind, offset, ev)
    if kind == kLegacyMIDICCOutEvent:
        m = ev.u.midiCCOut
        ch, ctrl = int(m.channel), int(m.controlNumber)
        return {
            "type": "midi_cc_out",
            "offset": offset,
            "channel": ch,
            "control_number": ctrl,
            "value": int(m.value),
            "value2": int(m.value2),
            "midi": _legacy_midi_bytes(ch, ctrl, int(m.value), int(m.value2)),
        }
    if kind == kDataEvent:
        d = ev.u.data
        return {"type": "data", "offset": offset, "channel": 0, "data_type": int(d.type), "size": int(d.size), "midi": None}
    if kind == kNoteExpressionValueEvent:
        ne = ev.u.noteExpressionValue
        return {"type": "note_expression_value", "offset": offset, "channel": 0,
                "type_id": int(ne.typeId), "note_id": int(ne.noteId), "value": float(ne.value), "midi": None}
    if kind == kNoteExpressionTextEvent:
        nt = ev.u.noteExpressionText
        return {"type": "note_expression_text", "offset": offset, "channel": 0,
                "type_id": int(nt.typeId), "note_id": int(nt.noteId), "midi": None}
    if kind == kChordEvent:
        c = ev.u.chord
        return {"type": "chord", "offset": offset, "channel": 0,
                "root": int(c.root), "bass_note": int(c.bassNote), "mask": int(c.mask), "midi": None}
    if kind == kScaleEvent:
        s = ev.u.scale
        return {"type": "scale", "offset": offset, "channel": 0,
                "root": int(s.root), "mask": int(s.mask), "midi": None}
    return {"type": f"unknown_{kind}", "offset": offset, "channel": 0, "raw_type": kind, "midi": None}


class EventList(ComObject):
    """IEventList used for both input (host fills) and output (plugin adds, host drains)."""

    CAPACITY = 512

    def __init__(self):
        self._events = (Event * self.CAPACITY)()
        self._count = 0
        super().__init__((IID_IEventList,), [
            _cb(c_int32, (), lambda _t: self._count, 0),  # getEventCount
            _cb(c_int32, (c_int32, POINTER(Event)), self._get_event, kInvalidArgument),  # getEvent
            _cb(c_int32, (POINTER(Event),), self._add_event, kResultFalse),  # addEvent
        ])

    def clear(self) -> None:
        self._count = 0

    def add(self, event: Event) -> bool:
        """Host side: appends a copy of `event`. False when the list is full (the event is dropped)."""
        if self._count >= self.CAPACITY:
            return False
        ctypes.memmove(ctypes.addressof(self._events[self._count]), ctypes.addressof(event), ctypes.sizeof(Event))
        self._count += 1
        return True

    def drain(self) -> list[dict]:
        """Return and clear all queued events as dicts with optional 1-3 byte MIDI payloads."""
        if not self._count:
            return []
        events = [_event_to_dict(self._events[i]) for i in range(self._count)]
        self._count = 0
        return events

    def _get_event(self, _t, index, out) -> int:
        if not out or index < 0 or index >= self._count:
            return kInvalidArgument
        ctypes.memmove(out, ctypes.addressof(self._events[index]), ctypes.sizeof(Event))
        return kResultOk

    def _add_event(self, _t, event) -> int:
        if not event:
            return kInvalidArgument
        return kResultOk if self.add(event[0]) else kResultFalse


class ParamValueQueue(ComObject):
    """IParamValueQueue: the points of one parameter in one block."""

    MAX_POINTS = 4096

    def __init__(self, param_id: int = 0):
        self.param_id = int(param_id)
        self.points: list[tuple[int, float]] = []  # (sampleOffset, value)
        super().__init__((IID_IParamValueQueue,), [
            _cb(c_uint32, (), lambda _t: self.param_id & 0xFFFFFFFF, 0),  # getParameterId
            _cb(c_int32, (), lambda _t: len(self.points), 0),  # getPointCount
            _cb(c_int32, (c_int32, POINTER(c_int32), POINTER(c_double)), self._get_point, kResultFalse),
            _cb(c_int32, (c_int32, c_double, POINTER(c_int32)), self._add_point, kResultFalse),
        ])

    def reset(self, param_id: int) -> None:
        self.param_id = int(param_id)
        self.points.clear()

    def _get_point(self, _t, index, sample_offset, value) -> int:
        if index < 0 or index >= len(self.points) or not sample_offset or not value:
            return kResultFalse
        offset, val = self.points[index]
        sample_offset[0] = offset
        value[0] = val
        return kResultOk

    def _add_point(self, _t, sample_offset, value, index) -> int:
        if len(self.points) >= self.MAX_POINTS:
            return kResultFalse
        self.points.append((int(sample_offset), float(value)))
        if index:
            index[0] = len(self.points) - 1
        return kResultOk


class ParameterChanges(ComObject):
    """IParameterChanges, used both as input (host fills) and output (plugin fills).

    Queues are pooled: clear() only resets the active count, and a pooled queue is reset when it is reused, so
    nothing is allocated per block once the pool has grown. Queues are never freed while the plugin lives.
    """

    MAX_QUEUES = 256

    def __init__(self):
        self._pool: list[ParamValueQueue] = []  # every queue ever made; the first _count are active
        self._count = 0
        self._by_id: dict[int, int] = {}  # param id -> index of its active queue
        super().__init__((IID_IParameterChanges,), [
            _cb(c_int32, (), lambda _t: self._count, 0),  # getParameterCount
            _cb(c_void_p, (c_int32,), self._get_data, None),  # getParameterData
            _cb(c_void_p, (POINTER(c_uint32), POINTER(c_int32)), self._add_data, None),  # addParameterData
        ])

    def clear(self) -> None:
        self._count = 0
        self._by_id.clear()

    def add(self, param_id: int, offset: int, value: float) -> None:
        """Host side: adds one point for `param_id`. Dropped silently when MAX_QUEUES is reached."""
        index = self._activate(int(param_id))
        if index is not None:
            self._pool[index].points.append((int(offset), float(value)))

    def last_values(self) -> dict[int, float]:
        """The last point of every active queue that has one."""
        return {q.param_id: q.points[-1][1] for q in self._pool[:self._count] if q.points}

    def drain(self) -> list[tuple[int, float]]:
        """Return (param_id, latest_value) pairs for all active queues with points, and clear."""
        out = [(q.param_id, q.points[-1][1]) for q in self._pool[:self._count] if q.points]
        self.clear()
        return out

    def _activate(self, param_id: int) -> int | None:
        """Index of the active queue for `param_id`, taking a pooled one when there is none."""
        index = self._by_id.get(param_id)
        if index is not None:
            return index
        if self._count >= self.MAX_QUEUES:
            return None
        if self._count == len(self._pool):
            self._pool.append(ParamValueQueue(param_id))
        else:
            self._pool[self._count].reset(param_id)
        index = self._count
        self._count += 1
        self._by_id[param_id] = index
        return index

    def _get_data(self, _t, index):
        if 0 <= index < self._count:
            return self._pool[index].ptr
        return None

    def _add_data(self, _t, param_id, index):
        if not param_id:
            return None
        slot = self._activate(int(param_id[0]))
        if slot is None:
            return None
        if index:
            index[0] = slot
        return self._pool[slot].ptr
