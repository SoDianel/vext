"""Host-side VST3 COM objects (app/hosting/vst3_objects.py), driven through their own vtables the way a plugin
calls them: `_method(obj.ptr, slot, restype, *argtypes)`. Host-side helpers (EventList.add, ParameterChanges.add,
take_edits, last_values) are called directly where the spec has no vtable entry for them.

Run:  .venv-native\\Scripts\\python.exe tools\\tests\\test_vst3_objects.py
"""
import ctypes
import io
import os
import sys
from contextlib import redirect_stderr
from ctypes import POINTER, byref, c_char_p, c_double, c_int32, c_int64, c_uint32, c_void_p, c_wchar_p

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from app.hosting import vst3_objects as objs  # noqa: E402
from app.hosting.vst3_abi import (  # noqa: E402
    Event,
    IID_FUnknown,
    IID_IAttributeList,
    IID_IBStream,
    IID_IComponentHandler,
    IID_IEventList,
    IID_IHostApplication,
    IID_IMessage,
    IID_IParamValueQueue,
    IID_IParameterChanges,
    IID_IPlugFrame,
    ViewRect,
    _iid,
    _method,
    kIBSeekCur,
    kIBSeekEnd,
    kIBSeekSet,
    kInvalidArgument,
    kLatencyChanged,
    kNoInterface,
    kNoteOnEvent,
    kResultFalse,
    kResultOk,
)

MASK = 0xFFFFFFFF
RANDOM_IID = _iid("0F1E2D3C-4B5A-6978-8796-A5B4C3D2E1F0")  # no interface VEXT exposes


def hr(value: int) -> int:
    """Results are declared c_int32; 0x8000xxxx comes back negative. Compare masked."""
    return value & MASK


def raw_qi(obj_ptr: int, iid: bytes) -> tuple[int, int | None]:
    """QueryInterface (slot 0) exactly as a plugin calls it: (HRESULT, interface pointer or None)."""
    iid_buf = ctypes.create_string_buffer(bytes(iid), 16)
    out = c_void_p()
    result = _method(obj_ptr, 0, c_int32, c_void_p, c_void_p)(ctypes.addressof(iid_buf), ctypes.addressof(out))
    return hr(result), out.value


# ---------- MemoryStream (IBStream: read 3, write 4, seek 5, tell 6) ----------

def test_memory_stream_roundtrip():
    s = objs.MemoryStream()
    data = ctypes.create_string_buffer(b"0123456789", 10)
    written = c_int32(-1)
    assert hr(_method(s.ptr, 4, c_int32, c_void_p, c_int32, POINTER(c_int32))(
        ctypes.addressof(data), 10, byref(written))) == kResultOk
    assert written.value == 10
    assert s.getvalue() == b"0123456789"

    res = c_int64(-1)
    assert hr(_method(s.ptr, 5, c_int32, c_int64, c_int32, POINTER(c_int64))(0, kIBSeekSet, byref(res))) == kResultOk
    assert res.value == 0

    out = ctypes.create_string_buffer(8)
    got = c_int32(-1)
    assert hr(_method(s.ptr, 3, c_int32, c_void_p, c_int32, POINTER(c_int32))(
        ctypes.addressof(out), 4, byref(got))) == kResultOk
    assert got.value == 4 and out.raw[:4] == b"0123"

    pos = c_int64(-1)
    assert hr(_method(s.ptr, 6, c_int32, POINTER(c_int64))(byref(pos))) == kResultOk
    assert pos.value == 4


def test_memory_stream_seek_rules():
    s = objs.MemoryStream(b"abc")
    seek = _method(s.ptr, 5, c_int32, c_int64, c_int32, POINTER(c_int64))
    tell = _method(s.ptr, 6, c_int32, POINTER(c_int64))
    assert hr(seek(-1, kIBSeekSet, None)) == kInvalidArgument, "a negative position must be refused"
    assert hr(seek(-4, kIBSeekCur, None)) == kInvalidArgument
    assert hr(seek(100, kIBSeekSet, None)) == kResultOk, "seeking past the end is allowed"
    pos = c_int64(-1)
    tell(byref(pos))
    assert pos.value == 100
    assert hr(seek(-3, kIBSeekEnd, None)) == kResultOk
    tell(byref(pos))
    assert pos.value == 0
    s.rewind()
    tell(byref(pos))
    assert pos.value == 0


def test_memory_stream_null_buffer_is_refused():
    s = objs.MemoryStream(b"abc")
    read = _method(s.ptr, 3, c_int32, c_void_p, c_int32, POINTER(c_int32))
    assert hr(read(None, 2, None)) == kInvalidArgument


# ---------- EventList (IEventList: getEventCount 3, getEvent 4, addEvent 5) ----------

def test_event_list_add_then_get_event():
    el = objs.EventList()
    ev = Event()
    ev.type = kNoteOnEvent
    ev.sampleOffset = 16
    ev.u.noteOn.channel = 0
    ev.u.noteOn.pitch = 60
    ev.u.noteOn.velocity = 0.75
    assert el.add(ev) is True
    assert _method(el.ptr, 3, c_int32)() == 1

    out = Event()
    assert hr(_method(el.ptr, 4, c_int32, c_int32, POINTER(Event))(0, byref(out))) == kResultOk
    assert out.type == kNoteOnEvent and out.sampleOffset == 16
    assert out.u.noteOn.pitch == 60 and out.u.noteOn.velocity == 0.75


def test_event_list_index_out_of_range():
    el = objs.EventList()
    el.add(Event())
    get = _method(el.ptr, 4, c_int32, c_int32, POINTER(Event))
    out = Event()
    assert hr(get(1, byref(out))) == kInvalidArgument
    assert hr(get(-1, byref(out))) == kInvalidArgument
    assert hr(get(0, None)) == kInvalidArgument, "a NULL out pointer is refused"


def test_event_list_full_and_clear():
    el = objs.EventList()
    for _ in range(objs.EventList.CAPACITY):
        assert el.add(Event()) is True
    assert el.add(Event()) is False, "a full list drops the event"
    assert _method(el.ptr, 3, c_int32)() == objs.EventList.CAPACITY
    el.clear()
    assert _method(el.ptr, 3, c_int32)() == 0


def test_event_list_add_event_through_vtable():
    el = objs.EventList()
    ev = Event()
    ev.type = kNoteOnEvent
    ev.u.noteOn.pitch = 72
    assert hr(_method(el.ptr, 5, c_int32, POINTER(Event))(byref(ev))) == kResultOk
    out = Event()
    _method(el.ptr, 4, c_int32, c_int32, POINTER(Event))(0, byref(out))
    assert out.u.noteOn.pitch == 72


# ---------- ParamValueQueue and ParameterChanges ----------

def test_parameter_changes_same_id_is_one_queue_with_two_points():
    pc = objs.ParameterChanges()
    add_data = _method(pc.ptr, 5, c_void_p, POINTER(c_uint32), POINTER(c_int32))
    pid = c_uint32(7)

    index = c_int32(-1)
    queue = add_data(byref(pid), byref(index))
    assert queue and index.value == 0
    add_point = _method(queue, 6, c_int32, c_int32, c_double, POINTER(c_int32))
    point_index = c_int32(-1)
    assert hr(add_point(0, 0.25, byref(point_index))) == kResultOk
    assert point_index.value == 0

    again = add_data(byref(pid), byref(index))
    assert again == queue, "the same id reuses its queue"
    assert index.value == 0
    assert hr(add_point(64, 0.5, byref(point_index))) == kResultOk

    assert _method(pc.ptr, 3, c_int32)() == 1, "one queue for id 7"
    assert _method(queue, 4, c_int32)() == 2, "two points"
    off, val = c_int32(-1), c_double(-1.0)
    assert hr(_method(queue, 5, c_int32, c_int32, POINTER(c_int32), POINTER(c_double))(
        1, byref(off), byref(val))) == kResultOk
    assert off.value == 64 and val.value == 0.5
    assert hr(_method(queue, 5, c_int32, c_int32, POINTER(c_int32), POINTER(c_double))(
        2, byref(off), byref(val))) == kResultFalse, "index past the last point"
    assert pc.last_values() == {7: 0.5}


def test_parameter_changes_get_data_and_pool_reuse():
    pc = objs.ParameterChanges()
    pc.add(7, 0, 0.1)
    queue = _method(pc.ptr, 4, c_void_p, c_int32)(0)
    assert queue, "queue 0 exists"
    assert _method(pc.ptr, 4, c_void_p, c_int32)(1) is None, "index past the count is NULL"

    pc.clear()
    assert _method(pc.ptr, 3, c_int32)() == 0
    assert pc.last_values() == {}
    pc.add(9, 0, 0.9)
    assert _method(pc.ptr, 4, c_void_p, c_int32)(0) == queue, "the pooled queue is reused"
    assert _method(queue, 4, c_int32)() == 1, "and reset: only the new point is there"
    assert pc.last_values() == {9: 0.9}


def test_parameter_changes_queue_limit():
    pc = objs.ParameterChanges()
    for i in range(objs.ParameterChanges.MAX_QUEUES):
        pc.add(i, 0, 0.0)
    pid = c_uint32(100000)
    assert _method(pc.ptr, 5, c_void_p, POINTER(c_uint32), POINTER(c_int32))(byref(pid), None) is None


# ---------- ComponentHandler (IComponentHandler: beginEdit 3, performEdit 4, endEdit 5, restartComponent 6) ----------

def test_component_handler_edits_keep_latest_once():
    ch = objs.ComponentHandler()
    perform = _method(ch.ptr, 4, c_int32, c_uint32, c_double)
    assert hr(_method(ch.ptr, 3, c_int32, c_uint32)(5)) == kResultOk
    assert hr(perform(5, 0.25)) == kResultOk
    assert hr(perform(5, 0.5)) == kResultOk
    assert hr(_method(ch.ptr, 5, c_int32, c_uint32)(5)) == kResultOk
    assert ch.take_edits() == [(5, 0.5)]
    assert ch.take_edits() == [], "the queue is emptied by take_edits"


def test_component_handler_keeps_first_edit_order():
    ch = objs.ComponentHandler()
    perform = _method(ch.ptr, 4, c_int32, c_uint32, c_double)
    perform(3, 0.1)
    perform(5, 0.2)
    perform(3, 0.3)
    assert ch.take_edits() == [(3, 0.3), (5, 0.2)]


def test_component_handler_restart_callback():
    flags = []
    ch = objs.ComponentHandler(on_restart=flags.append)
    assert hr(_method(ch.ptr, 6, c_int32, c_int32)(kLatencyChanged)) == kResultOk
    assert flags == [kLatencyChanged]
    assert hr(objs.ComponentHandler()._restart(None, 2)) == kResultOk, "no callback set is still ok"


# ---------- HostApplication, Message, AttributeList ----------

def test_host_application_name_and_create():
    host = objs.HostApplication()
    name = ctypes.create_unicode_buffer(16)
    assert hr(_method(host.ptr, 3, c_int32, c_void_p)(ctypes.addressof(name))) == kResultOk
    assert name.value == "VEXT"

    made = c_void_p()
    create = _method(host.ptr, 4, c_int32, c_char_p, c_char_p, POINTER(c_void_p))
    assert hr(create(bytes(IID_IMessage), bytes(IID_IMessage), byref(made))) == kResultOk and made.value
    assert raw_qi(made.value, IID_IMessage) == (kResultOk, made.value)
    attrs = c_void_p()
    assert hr(create(bytes(IID_IAttributeList), bytes(IID_IAttributeList), byref(attrs))) == kResultOk
    assert hr(create(bytes(RANDOM_IID), bytes(RANDOM_IID), byref(c_void_p()))) == kNoInterface


def test_message_id_and_attributes():
    msg = objs.Message()
    _method(msg.ptr, 4, None, c_char_p)(b"Ping")  # setMessageID
    id_ptr = _method(msg.ptr, 3, c_void_p)()  # getMessageID: a NUL-terminated string
    assert ctypes.string_at(id_ptr, 5) == b"Ping\0"
    attrs = _method(msg.ptr, 5, c_void_p)()
    assert attrs == msg.attributes.ptr


def test_attribute_list_int_and_string():
    al = objs.AttributeList()
    assert hr(_method(al.ptr, 3, c_int32, c_char_p, c_int64)(b"n", 42)) == kResultOk
    got = c_int64(-1)
    assert hr(_method(al.ptr, 4, c_int32, c_char_p, POINTER(c_int64))(b"n", byref(got))) == kResultOk
    assert got.value == 42
    assert hr(_method(al.ptr, 7, c_int32, c_char_p, c_wchar_p)(b"s", "hello")) == kResultOk
    buf = ctypes.create_unicode_buffer(32)
    assert hr(_method(al.ptr, 8, c_int32, c_char_p, c_void_p, c_uint32)(
        b"s", ctypes.addressof(buf), 64)) == kResultOk
    assert buf.value == "hello"
    assert hr(_method(al.ptr, 4, c_int32, c_char_p, POINTER(c_int64))(b"missing", None)) == kResultFalse


# ---------- PlugFrame (IPlugFrame: resizeView 3) ----------

def test_plug_frame_resize_reports_size():
    sizes = []
    frame = objs.PlugFrame(lambda w, h: sizes.append((w, h)))
    rect = ViewRect(0, 0, 640, 360)
    assert hr(_method(frame.ptr, 3, c_int32, c_void_p, POINTER(ViewRect))(None, byref(rect))) == kResultOk
    assert sizes == [(640, 360)]


# ---------- exceptions never unwind into plugin code ----------

def test_exceptions_return_safe_values():
    def boom(*_a):
        raise ValueError("boom")

    stderr = io.StringIO()
    with redirect_stderr(stderr):
        frame = objs.PlugFrame(boom)
        rect = ViewRect(0, 0, 10, 10)
        assert hr(_method(frame.ptr, 3, c_int32, c_void_p, POINTER(ViewRect))(None, byref(rect))) == kResultFalse

        ch = objs.ComponentHandler(on_restart=boom)
        assert hr(_method(ch.ptr, 6, c_int32, c_int32)(8)) == kResultFalse

        host = objs.HostApplication()
        assert hr(_method(host.ptr, 3, c_int32, c_void_p)(None)) == kResultFalse, "NULL out is refused, not a crash"

        el = objs.EventList()
        assert hr(_method(el.ptr, 4, c_int32, c_int32, POINTER(Event))(0, None)) == kInvalidArgument

        q = objs.ParamValueQueue(1)
        assert hr(_method(q.ptr, 5, c_int32, c_int32, POINTER(c_int32), POINTER(c_double))(0, None, None)) == kResultFalse

    assert "ValueError" in stderr.getvalue(), "the exception is reported, not silently dropped"


def test_guard_returns_default_on_exception():
    wrapped = objs._guard(7, lambda: 1 / 0)
    with redirect_stderr(io.StringIO()):
        assert wrapped() == 7
    assert objs._guard(7, lambda: 3)() == 3


# ---------- QueryInterface ----------

def test_query_interface_for_each_object():
    cases = [
        (objs.MemoryStream(), IID_IBStream),
        (objs.EventList(), IID_IEventList),
        (objs.ParameterChanges(), IID_IParameterChanges),
        (objs.ParamValueQueue(3), IID_IParamValueQueue),
        (objs.ComponentHandler(), IID_IComponentHandler),
        (objs.HostApplication(), IID_IHostApplication),
        (objs.PlugFrame(lambda w, h: None), IID_IPlugFrame),
        (objs.Message(), IID_IMessage),
        (objs.AttributeList(), IID_IAttributeList),
    ]
    for obj, iid in cases:
        name = type(obj).__name__
        assert raw_qi(obj.ptr, iid) == (kResultOk, obj.ptr), f"{name}: its own IID returns itself"
        assert raw_qi(obj.ptr, IID_FUnknown) == (kResultOk, obj.ptr), f"{name}: FUnknown returns itself"
        assert raw_qi(obj.ptr, RANDOM_IID) == (kNoInterface, None), f"{name}: unrelated IID is kNoInterface"


TESTS = [value for name, value in list(globals().items()) if name.startswith("test_") and callable(value)]


def main() -> int:
    failures = 0
    for fn in TESTS:
        try:
            fn()
        except AssertionError as exc:
            failures += 1
            print(f"FAIL  {fn.__name__}: {exc}", flush=True)
        except Exception as exc:  # a crash in a test is a failure too
            failures += 1
            print(f"FAIL  {fn.__name__}: {type(exc).__name__}: {exc}", flush=True)
        else:
            print(f"PASS  {fn.__name__}", flush=True)
    print(f"{len(TESTS) - failures}/{len(TESTS)} passed", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
