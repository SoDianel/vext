"""Worker G2 tests: VST3 ABI layouts, speaker helpers, EventList.drain() MIDI conversion,
ComponentHandler thread-safety, MemoryStream edge cases, ParameterChanges.drain(),
HostApplication/PlugInterfaceSupport, and COM QueryInterface/refcounting via real vtables."""

import ctypes
import sys
import threading
from ctypes import POINTER, byref, c_char_p, c_double, c_float, c_int32, c_int64, c_uint32, c_void_p
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.hosting import vst3_abi as abi  # noqa: E402
from app.hosting import vst3_objects as objs  # noqa: E402

MASK32 = 0xFFFFFFFF
PTR64 = ctypes.sizeof(c_void_p) == 8
RANDOM_IID = abi._iid("11223344-5566-7788-99AA-BBCCDDEEFF00")


def hr(val: int) -> int:
    return val & MASK32


def raw_qi(ptr: int, iid: bytes) -> tuple[int, int | None]:
    buf = ctypes.create_string_buffer(bytes(iid), 16)
    out = c_void_p()
    res = abi._method(ptr, 0, c_int32, c_void_p, c_void_p)(ctypes.addressof(buf), ctypes.addressof(out))
    return hr(res), out.value


# ---------- 1. ABI struct sizes, offsets, and alignments (x64) ----------


def test_x64_struct_sizes_and_alignment():
    if not PTR64:
        pytest.skip("x64 layout assertion")
    expected_sizes = [
        (abi.BusInfo, 276, 4),
        (abi.ViewRect, 16, 4),
        (abi.AudioBusBuffers, 24, 8),
        (abi.Chord, 4, 2),
        (abi.FrameRate, 8, 4),
        (abi.ProcessContext, 112, 8),
        (abi.ProcessData, 80, 8),
        (abi.NoteOnEvent, 20, 4),
        (abi.NoteOffEvent, 16, 4),
        (abi.PolyPressureEvent, 12, 4),
        (abi.DataEvent, 16, 8),
        (abi.NoteExpressionValueEvent, 16, 8),
        (abi.NoteExpressionTextEvent, 24, 8),
        (abi.ChordEvent, 16, 8),
        (abi.ScaleEvent, 16, 8),
        (abi.LegacyMIDICCOutEvent, 4, 1),
        (abi._EventUnion, 24, 8),
        (abi.Event, 48, 8),
    ]
    for cls, size, align in expected_sizes:
        assert ctypes.sizeof(cls) == size, cls.__name__
        assert ctypes.alignment(cls) == align, cls.__name__


def test_x64_struct_field_offsets():
    if not PTR64:
        pytest.skip("x64 layout assertion")
    offsets = [
        (abi.BusInfo, "mediaType", 0),
        (abi.BusInfo, "direction", 4),
        (abi.BusInfo, "channelCount", 8),
        (abi.BusInfo, "name", 12),
        (abi.BusInfo, "busType", 268),
        (abi.BusInfo, "flags", 272),
        (abi.ViewRect, "left", 0),
        (abi.ViewRect, "top", 4),
        (abi.ViewRect, "right", 8),
        (abi.ViewRect, "bottom", 12),
        (abi.AudioBusBuffers, "numChannels", 0),
        (abi.AudioBusBuffers, "silenceFlags", 8),
        (abi.AudioBusBuffers, "channelBuffers32", 16),
        (abi.AudioBusBuffers, "channelBuffers64", 16),
        (abi.ProcessContext, "state", 0),
        (abi.ProcessContext, "sampleRate", 8),
        (abi.ProcessContext, "projectTimeSamples", 16),
        (abi.ProcessContext, "systemTime", 24),
        (abi.ProcessContext, "continousTimeSamples", 32),
        (abi.ProcessContext, "projectTimeMusic", 40),
        (abi.ProcessContext, "barPositionMusic", 48),
        (abi.ProcessContext, "cycleStartMusic", 56),
        (abi.ProcessContext, "cycleEndMusic", 64),
        (abi.ProcessContext, "tempo", 72),
        (abi.ProcessContext, "timeSigNumerator", 80),
        (abi.ProcessContext, "timeSigDenominator", 84),
        (abi.ProcessContext, "chord", 88),
        (abi.ProcessContext, "smpteOffsetSubframes", 92),
        (abi.ProcessContext, "frameRate", 96),
        (abi.ProcessContext, "samplesToNextClock", 104),
        (abi.ProcessData, "processMode", 0),
        (abi.ProcessData, "symbolicSampleSize", 4),
        (abi.ProcessData, "numSamples", 8),
        (abi.ProcessData, "numInputs", 12),
        (abi.ProcessData, "numOutputs", 16),
        (abi.ProcessData, "inputs", 24),
        (abi.ProcessData, "outputs", 32),
        (abi.ProcessData, "inputParameterChanges", 40),
        (abi.ProcessData, "outputParameterChanges", 48),
        (abi.ProcessData, "inputEvents", 56),
        (abi.ProcessData, "outputEvents", 64),
        (abi.ProcessData, "processContext", 72),
        (abi.Event, "busIndex", 0),
        (abi.Event, "sampleOffset", 4),
        (abi.Event, "ppqPosition", 8),
        (abi.Event, "flags", 16),
        (abi.Event, "type", 18),
        (abi.Event, "u", 24),
    ]
    for cls, field, expected in offsets:
        assert getattr(cls, field).offset == expected, f"{cls.__name__}.{field}"


def test_audio_bus_buffers_union_aliasing():
    buf = abi.AudioBusBuffers()
    f_arr = (POINTER(c_float) * 1)()
    buf.channelBuffers32 = ctypes.cast(f_arr, POINTER(POINTER(c_float)))
    addr32 = ctypes.cast(buf.channelBuffers32, c_void_p).value
    addr64 = ctypes.cast(buf.channelBuffers64, c_void_p).value
    assert addr32 == addr64 and addr32 is not None


# ---------- 2. Speaker bits, helpers, and event constants ----------


def test_speaker_constants_and_helpers():
    bits = [
        abi.kSpeakerL, abi.kSpeakerR, abi.kSpeakerC, abi.kSpeakerLfe,
        abi.kSpeakerLs, abi.kSpeakerRs, abi.kSpeakerLc, abi.kSpeakerRc,
        abi.kSpeakerS, abi.kSpeakerSl, abi.kSpeakerSr, abi.kSpeakerTc,
        abi.kSpeakerTfl, abi.kSpeakerTfc, abi.kSpeakerTfr,
        abi.kSpeakerTrl, abi.kSpeakerTrc, abi.kSpeakerTrr,
        abi.kSpeakerLfe2, abi.kSpeakerM,
    ]
    for idx, val in enumerate(bits):
        assert val == (1 << idx)
    assert abi.kSpeakerTm == abi.kSpeakerTc
    assert abi.SPEAKER_MONO == abi.kSpeakerM
    assert abi.SPEAKER_STEREO == (abi.kSpeakerL | abi.kSpeakerR)
    assert abi.SPEAKER_51 == (
        abi.kSpeakerL | abi.kSpeakerR | abi.kSpeakerC | abi.kSpeakerLfe | abi.kSpeakerLs | abi.kSpeakerRs
    )
    assert abi.SPEAKER_71 == (abi.SPEAKER_51 | abi.kSpeakerLc | abi.kSpeakerRc)

    assert abi.speaker_count(0) == 0
    assert abi.speaker_count(abi.SPEAKER_MONO) == 1
    assert abi.speaker_count(abi.SPEAKER_STEREO) == 2
    assert abi.speaker_count(abi.SPEAKER_51) == 6
    assert abi.speaker_count(abi.SPEAKER_71) == 8
    assert abi.speaker_count((1 << 64) - 1) == 64

    assert abi.arrangement_for_channels(0) == 0
    assert abi.arrangement_for_channels(-2) == 0
    assert abi.arrangement_for_channels(1) == abi.SPEAKER_MONO
    assert abi.arrangement_for_channels(2) == abi.SPEAKER_STEREO
    assert abi.arrangement_for_channels(6) == abi.SPEAKER_51
    assert abi.arrangement_for_channels(8) == abi.SPEAKER_71
    assert abi.arrangement_for_channels(4) == 0b1111
    assert abi.arrangement_for_channels(64) == 0xFFFFFFFFFFFFFFFF


def test_event_and_controller_constants():
    assert abi.kNoteOnEvent == 0
    assert abi.kNoteOffEvent == 1
    assert abi.kDataEvent == 2
    assert abi.kPolyPressureEvent == 3
    assert abi.kNoteExpressionValueEvent == 4
    assert abi.kNoteExpressionTextEvent == 5
    assert abi.kChordEvent == 6
    assert abi.kScaleEvent == 7
    assert abi.kLegacyMIDICCOutEvent == 65535
    assert abi.kAfterTouch == 128
    assert abi.kPitchBend == 129
    assert abi.kCtrlProgramChange == 130
    assert abi.kCtrlPolyPressure == 131


# ---------- 3. EventList vtable addEvent -> drain & overflow ----------


def _add_via_vtable(el: objs.EventList, ev: abi.Event) -> int:
    add_fn = abi._method(el.ptr, 5, c_int32, POINTER(abi.Event))
    return hr(add_fn(byref(ev)))


def test_event_list_vtable_drain_all_midi_conversions():
    el = objs.EventList()

    ev_on = abi.Event(sampleOffset=12, type=abi.kNoteOnEvent)
    ev_on.u.noteOn.channel = 2
    ev_on.u.noteOn.pitch = 60
    ev_on.u.noteOn.velocity = 100 / 127.0
    assert _add_via_vtable(el, ev_on) == abi.kResultOk

    ev_off = abi.Event(sampleOffset=24, type=abi.kNoteOffEvent)
    ev_off.u.noteOff.channel = 2
    ev_off.u.noteOff.pitch = 60
    ev_off.u.noteOff.velocity = 0.5
    assert _add_via_vtable(el, ev_off) == abi.kResultOk

    ev_poly = abi.Event(sampleOffset=30, type=abi.kPolyPressureEvent)
    ev_poly.u.polyPressure.channel = 3
    ev_poly.u.polyPressure.pitch = 64
    ev_poly.u.polyPressure.pressure = 1.0
    assert _add_via_vtable(el, ev_poly) == abi.kResultOk

    ev_cc = abi.Event(sampleOffset=40, type=abi.kLegacyMIDICCOutEvent)
    ev_cc.u.midiCCOut.controlNumber = 74
    ev_cc.u.midiCCOut.channel = 1
    ev_cc.u.midiCCOut.value = 99
    assert _add_via_vtable(el, ev_cc) == abi.kResultOk

    ev_pb = abi.Event(sampleOffset=50, type=abi.kLegacyMIDICCOutEvent)
    ev_pb.u.midiCCOut.controlNumber = abi.kPitchBend
    ev_pb.u.midiCCOut.channel = 4
    ev_pb.u.midiCCOut.value = 0x12   # LSB
    ev_pb.u.midiCCOut.value2 = 0x56  # MSB
    assert _add_via_vtable(el, ev_pb) == abi.kResultOk

    ev_at = abi.Event(sampleOffset=60, type=abi.kLegacyMIDICCOutEvent)
    ev_at.u.midiCCOut.controlNumber = abi.kAfterTouch
    ev_at.u.midiCCOut.channel = 5
    ev_at.u.midiCCOut.value = 77
    assert _add_via_vtable(el, ev_at) == abi.kResultOk

    ev_pc = abi.Event(sampleOffset=70, type=abi.kLegacyMIDICCOutEvent)
    ev_pc.u.midiCCOut.controlNumber = abi.kCtrlProgramChange
    ev_pc.u.midiCCOut.channel = 6
    ev_pc.u.midiCCOut.value = 42
    assert _add_via_vtable(el, ev_pc) == abi.kResultOk

    ev_lpoly = abi.Event(sampleOffset=75, type=abi.kLegacyMIDICCOutEvent)
    ev_lpoly.u.midiCCOut.controlNumber = abi.kCtrlPolyPressure
    ev_lpoly.u.midiCCOut.channel = 7
    ev_lpoly.u.midiCCOut.value = 48
    ev_lpoly.u.midiCCOut.value2 = 88
    assert _add_via_vtable(el, ev_lpoly) == abi.kResultOk

    ev_ne = abi.Event(sampleOffset=80, type=abi.kNoteExpressionValueEvent)
    ev_ne.u.noteExpressionValue.typeId = 1
    ev_ne.u.noteExpressionValue.noteId = 9
    ev_ne.u.noteExpressionValue.value = 0.25
    assert _add_via_vtable(el, ev_ne) == abi.kResultOk

    ev_data = abi.Event(sampleOffset=90, type=abi.kDataEvent)
    ev_data.u.data.size = 4
    ev_data.u.data.type = abi.kMidiSysEx
    assert _add_via_vtable(el, ev_data) == abi.kResultOk

    assert abi._method(el.ptr, 3, c_int32)() == 10
    drained = el.drain()
    assert len(drained) == 10
    assert abi._method(el.ptr, 3, c_int32)() == 0
    assert el.drain() == []

    assert drained[0]["type"] == "note_on" and drained[0]["offset"] == 12
    assert drained[0]["midi"] == bytes([0x92, 60, 100])
    assert drained[1]["type"] == "note_off" and drained[1]["midi"] == bytes([0x82, 60, 64])
    assert drained[2]["type"] == "poly_pressure" and drained[2]["midi"] == bytes([0xA3, 64, 127])
    assert drained[3]["midi"] == bytes([0xB1, 74, 99])
    assert drained[4]["midi"] == bytes([0xE4, 0x12, 0x56])
    assert drained[5]["midi"] == bytes([0xD5, 77])
    assert drained[6]["midi"] == bytes([0xC6, 42])
    assert drained[7]["midi"] == bytes([0xA7, 48, 88])
    assert drained[8]["type"] == "note_expression_value" and drained[8]["midi"] is None
    assert drained[9]["type"] == "data" and drained[9]["midi"] is None


def test_event_list_vtable_overflow_returns_kresult_false():
    el = objs.EventList()
    add_fn = abi._method(el.ptr, 5, c_int32, POINTER(abi.Event))
    for i in range(objs.EventList.CAPACITY):
        ev = abi.Event(sampleOffset=i, type=abi.kNoteOnEvent)
        ev.u.noteOn.pitch = i % 128
        ev.u.noteOn.velocity = 1.0
        assert hr(add_fn(byref(ev))) == abi.kResultOk
    extra = abi.Event(sampleOffset=999, type=abi.kNoteOnEvent)
    assert hr(add_fn(byref(extra))) == abi.kResultFalse
    assert abi._method(el.ptr, 3, c_int32)() == objs.EventList.CAPACITY
    assert len(el.drain()) == objs.EventList.CAPACITY
    assert el.drain() == []


# ---------- 4. ComponentHandler thread safety & no reentrant restart ----------


def test_component_handler_thread_safety_and_no_reentrant_restart():
    seen = []
    ch = objs.ComponentHandler()

    def on_restart(flags: int):
        seen.append(flags)
        # Reentrant restartComponent call must record flags without recursing into on_restart.
        abi._method(ch.ptr, 6, c_int32, c_int32)(abi.kParamValuesChanged)

    ch._on_restart = on_restart
    assert hr(abi._method(ch.ptr, 6, c_int32, c_int32)(abi.kIoChanged)) == abi.kResultOk
    assert seen == [abi.kIoChanged]
    assert ch.take_restart_flags() == (abi.kIoChanged | abi.kParamValuesChanged)
    assert ch.take_restart_flags() == 0

    # Concurrent beginEdit / performEdit / endEdit + take_edits from multiple threads.
    begin_fn = abi._method(ch.ptr, 3, c_int32, c_uint32)
    perform_fn = abi._method(ch.ptr, 4, c_int32, c_uint32, c_double)
    end_fn = abi._method(ch.ptr, 5, c_int32, c_uint32)
    errors = []

    def worker(tid: int):
        try:
            for step in range(100):
                pid = (tid * 10) + (step % 5)
                assert hr(begin_fn(pid)) == abi.kResultOk
                assert hr(perform_fn(pid, step / 100.0)) == abi.kResultOk
                assert hr(end_fn(pid)) == abi.kResultOk
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    edits = dict(ch.take_edits())
    assert len(edits) <= 40

    # Standalone handler without edit controller works cleanly.
    solo = objs.ComponentHandler(on_restart=None)
    assert hr(abi._method(solo.ptr, 3, c_int32, c_uint32)(1)) == abi.kResultOk
    assert hr(abi._method(solo.ptr, 4, c_int32, c_uint32, c_double)(1, 0.4)) == abi.kResultOk
    assert hr(abi._method(solo.ptr, 5, c_int32, c_uint32)(1)) == abi.kResultOk
    assert hr(abi._method(solo.ptr, 6, c_int32, c_int32)(abi.kLatencyChanged)) == abi.kResultOk
    assert solo.take_edits() == [(1, 0.4)]
    assert solo.take_restart_flags() == abi.kLatencyChanged


# ---------- 5. MemoryStream seek / read / tell edge cases ----------


def test_memory_stream_seek_read_tell_edge_cases():
    s = objs.MemoryStream(b"abcdef")
    read = abi._method(s.ptr, 3, c_int32, c_void_p, c_int32, POINTER(c_int32))
    write = abi._method(s.ptr, 4, c_int32, c_void_p, c_int32, POINTER(c_int32))
    seek = abi._method(s.ptr, 5, c_int32, c_int64, c_int32, POINTER(c_int64))
    tell = abi._method(s.ptr, 6, c_int32, POINTER(c_int64))

    pos = c_int64(-1)
    assert hr(seek(2, abi.kIBSeekSet, byref(pos))) == abi.kResultOk and pos.value == 2
    assert hr(seek(2, abi.kIBSeekCur, byref(pos))) == abi.kResultOk and pos.value == 4
    assert hr(seek(-1, abi.kIBSeekEnd, byref(pos))) == abi.kResultOk and pos.value == 5
    assert hr(seek(99, 999, byref(pos))) == abi.kInvalidArgument
    assert hr(tell(byref(pos))) == abi.kResultOk and pos.value == 5

    # Short read at end of stream.
    buf = ctypes.create_string_buffer(16)
    got = c_int32(-1)
    assert hr(read(ctypes.addressof(buf), 8, byref(got))) == abi.kResultOk
    assert got.value == 1 and buf.raw[:1] == b"f"

    # Read at/past end returns 0 bytes and kResultOk; null buffer or negative size refused even at EOF.
    assert hr(read(ctypes.addressof(buf), 8, byref(got))) == abi.kResultOk and got.value == 0
    assert hr(read(None, 4, byref(got))) == abi.kInvalidArgument
    assert hr(read(ctypes.addressof(buf), -1, byref(got))) == abi.kInvalidArgument
    assert hr(tell(None)) == abi.kInvalidArgument

    # Seek past end then write zero-pads the gap.
    assert hr(seek(10, abi.kIBSeekSet, byref(pos))) == abi.kResultOk and pos.value == 10
    assert hr(read(ctypes.addressof(buf), 4, byref(got))) == abi.kResultOk and got.value == 0
    patch = ctypes.create_string_buffer(b"XY", 2)
    wrote = c_int32(-1)
    assert hr(write(ctypes.addressof(patch), 2, byref(wrote))) == abi.kResultOk and wrote.value == 2
    assert s.getvalue() == b"abcdef\x00\x00\x00\x00XY"


# ---------- 6. ParameterChanges.drain(), HostApplication, PlugInterfaceSupport, QI & Refcounts ----------


def test_parameter_changes_drain():
    pc = objs.ParameterChanges()
    add_data = abi._method(pc.ptr, 5, c_void_p, POINTER(c_uint32), POINTER(c_int32))
    pid = c_uint32(11)
    idx = c_int32(-1)
    q_ptr = add_data(byref(pid), byref(idx))
    assert q_ptr
    add_point = abi._method(q_ptr, 6, c_int32, c_int32, c_double, POINTER(c_int32))
    assert hr(add_point(0, 0.2, None)) == abi.kResultOk
    assert hr(add_point(32, 0.8, None)) == abi.kResultOk
    assert pc.drain() == [(11, 0.8)]
    assert pc.drain() == []
    assert abi._method(pc.ptr, 3, c_int32)() == 0


def test_query_interface_and_refcounts_for_all_objects():
    host = objs.HostApplication()
    support_standalone = objs.PlugInterfaceSupport()
    objects_and_iids = [
        (objs.MemoryStream(), (abi.IID_IBStream,)),
        (objs.EventList(), (abi.IID_IEventList,)),
        (objs.ParameterChanges(), (abi.IID_IParameterChanges,)),
        (objs.ParamValueQueue(1), (abi.IID_IParamValueQueue,)),
        (objs.ComponentHandler(), (abi.IID_IComponentHandler,)),
        (objs.PlugFrame(lambda _w, _h: None), (abi.IID_IPlugFrame,)),
        (objs.Message(), (abi.IID_IMessage,)),
        (objs.AttributeList(), (abi.IID_IAttributeList,)),
        (support_standalone, (abi.IID_IPlugInterfaceSupport,)),
        (host, (abi.IID_IHostApplication,)),
    ]
    for obj, iids in objects_and_iids:
        add_ref = abi._method(obj.ptr, 1, c_uint32)
        release = abi._method(obj.ptr, 2, c_uint32)
        for iid in (abi.IID_FUnknown, *iids):
            res, out_ptr = raw_qi(obj.ptr, iid)
            assert (res, out_ptr) == (abi.kResultOk, obj.ptr)
            assert release() >= 1
        assert add_ref() == 2
        assert release() == 1
        assert raw_qi(obj.ptr, RANDOM_IID) == (abi.kNoInterface, None)

    # HostApplication <-> PlugInterfaceSupport symmetric QI and support checks.
    res, sup_ptr = raw_qi(host.ptr, abi.IID_IPlugInterfaceSupport)
    assert res == abi.kResultOk and sup_ptr == host._support.ptr
    assert raw_qi(sup_ptr, abi.IID_IHostApplication) == (abi.kResultOk, host.ptr)
    assert raw_qi(sup_ptr, abi.IID_FUnknown) == (abi.kResultOk, host.ptr)
    assert abi._method(host.ptr, 2, c_uint32)() >= 1
    assert abi._method(host.ptr, 2, c_uint32)() >= 1
    assert abi._method(sup_ptr, 2, c_uint32)() >= 1

    supported = abi._method(sup_ptr, 3, c_int32, c_void_p)
    for iid in (abi.IID_IPlugView, abi.IID_IPlugViewContentScaleSupport, abi.IID_IProcessContextRequirements):
        buf = ctypes.create_string_buffer(bytes(iid), 16)
        assert hr(supported(ctypes.addressof(buf))) == abi.kResultOk
    bad_buf = ctypes.create_string_buffer(bytes(RANDOM_IID), 16)
    assert hr(supported(ctypes.addressof(bad_buf))) == abi.kResultFalse
    assert hr(supported(None)) == abi.kInvalidArgument

    # HostApplication.createInstance validates class/interface pairs and drops on Release->0.
    create = abi._method(host.ptr, 4, c_int32, c_char_p, c_char_p, POINTER(c_void_p))
    out = c_void_p()
    assert hr(create(bytes(abi.IID_IMessage), bytes(RANDOM_IID), byref(out))) == abi.kNoInterface
    assert out.value is None
    assert hr(create(bytes(abi.IID_IMessage), bytes(abi.IID_FUnknown), byref(out))) == abi.kResultOk and out.value
    assert out.value in host._live
    assert abi._method(out.value, 2, c_uint32)() == 0
    assert out.value not in host._live
