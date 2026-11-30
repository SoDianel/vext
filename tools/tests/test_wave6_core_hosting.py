"""Core hosting extraction boundaries, using Python fakes and real scratch arrays.

No DLL is loaded and no audio/MIDI device or GUI thread is started.
"""
import ctypes
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from app.hosting import clap, vst2, vst3


@pytest.mark.parametrize("names,wanted,message", [
    ([], None, "this shell exposes no plugins"),
    ([("A", 1), ("B", 2)], None, "this is a shell with several plugins: A, B"),
    ([("A", 1)], "missing", "this shell doesn't expose 'missing'"),
    ([("A", 1)], lambda n: False, "this shell doesn't expose that plugin"),
    ([("A", 1)], None, None),
    ([("A", 1), ("B", 2)], "B", None),
])
def test_vst2_init_shell_selection_order_and_errors(monkeypatch, names, wanted, message):
    calls = []
    entry = SimpleNamespace()
    monkeypatch.setattr(vst2.ctypes, "CDLL", lambda *a, **kw: SimpleNamespace(VSTPluginMain=entry))

    def instantiate(self):
        calls.append(("instantiate", self._shell_id))
        self._eff = SimpleNamespace(numInputs=2, numOutputs=2, flags=0)

    def dispatch(self, opcode, **kwargs):
        calls.append(("dispatch", opcode))
        return vst2.kPlugCategShell if opcode == vst2.effGetPlugCategory else 0

    monkeypatch.setattr(vst2.Vst2Plugin, "_instantiate", instantiate)
    monkeypatch.setattr(vst2.Vst2Plugin, "_dispatch", dispatch)
    monkeypatch.setattr(vst2.Vst2Plugin, "shell_plugins", lambda self: calls.append(("names",)) or names)
    monkeypatch.setattr(vst2.Vst2Plugin, "_string", lambda self, opcode: "text")
    monkeypatch.setattr(vst2.Vst2Plugin, "_alloc", lambda self: calls.append(("alloc",)))
    monkeypatch.setattr(vst2.Vst2Plugin, "_resume", lambda self: calls.append(("resume",)))
    if message:
        with pytest.raises(vst2.Vst2Error) as exc:
            vst2.Vst2Plugin("C:/fake.dll", SimpleNamespace(), shell_name=wanted)
        assert message in str(exc.value)
        assert calls == [("instantiate", 0), ("dispatch", vst2.effGetPlugCategory), ("names",)]
        return
    p = vst2.Vst2Plugin("C:/fake.dll", SimpleNamespace(), shell_name=wanted)
    selected = 2 if wanted == "B" else 1
    assert calls[:5] == [("instantiate", 0), ("dispatch", vst2.effGetPlugCategory), ("names",),
                         ("dispatch", vst2.effClose), ("instantiate", selected)]
    assert calls[-2:] == [("alloc",), ("resume",)] and p._shell_id == selected


@pytest.mark.parametrize("inputs,outputs", [(0, 0), (1, 1), (2, 2), (4, 3)])
@pytest.mark.parametrize("replacing", [False, True])
def test_vst2_call_buffers_midi_clock_and_partial_block(monkeypatch, inputs, outputs, replacing):
    p = object.__new__(vst2.Vst2Plugin)
    p._np, p.sample_rate, p.block_size = np, 10, 2
    p.num_inputs, p.num_outputs = inputs, outputs
    p._lock = threading.Lock()
    p._in, p._out = np.full((max(inputs, 1), 2), 99, np.float32), np.full((max(outputs, 1), 2), 99, np.float32)
    p._in_ptrs, p._out_ptrs, p._effp = "in", "out", "plugin"
    p._replacing = replacing
    p._time = vst2.VstTimeInfo(sampleRate=10, tempo=120, flags=vst2.kVstTransportPlaying)
    calls, snapshots = [], []
    monkeypatch.setattr(vst2.win_editor.kernel32, "GetCurrentThreadId", lambda: 42)
    p._reconfigure = lambda rate: calls.append(("rate", rate)) or setattr(p, "sample_rate", rate)
    p.reset = lambda: calls.append(("reset",))
    p._send_midi = lambda midi, start, n: calls.append(("midi", midi, start, n))

    def process(kind, ptr, ins, outs, n):
        assert p._lock.locked() and (ptr, ins, outs) == ("plugin", "in", "out")
        assert not np.any(p._out[:, :n])
        snapshots.append(p._in[:, :n].copy())
        for ch in range(outputs):
            p._out[ch, :n] = ch + 3
        calls.append((kind, n))

    p._eff = SimpleNamespace(process=lambda *a: process("old", *a), processReplacing=lambda *a: process("new", *a))
    audio = np.array([[1, 2, 3], [5, 6, 7]], np.float32)
    result = p(audio, 20, reset=True, midi=[(0, b"x")])
    assert calls == [("rate", 20), ("reset",), ("midi", [(0, b"x")], 0, 2),
                     ("new" if replacing else "old", 2), ("midi", [(0, b"x")], 2, 1),
                     ("new" if replacing else "old", 1)]
    expected = np.zeros((2, 3), np.float32)
    if outputs:
        expected[0] = 3
        expected[1] = 4 if outputs >= 2 else 3
    np.testing.assert_array_equal(result, expected)
    if inputs == 1:
        np.testing.assert_array_equal(snapshots[0], [[3, 4]])
    elif inputs >= 2:
        np.testing.assert_array_equal(snapshots[0][:2], audio[:, :2])
        assert not np.any(snapshots[0][2:])
    else:
        assert not np.any(snapshots[0])
    assert (p._audio_thread, p._time.samplePos, p._time.ppqPos, p._time.barStartPos) == (42, 3, .3, 0)


@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("main_in,main_out", [(None, None), (0, 0)])
def test_clap_call_block_buffers_errors_and_event_reset(monkeypatch, channels, main_in, main_out):
    p = object.__new__(clap.ClapPlugin)
    p._np, p.sample_rate, p.MAX_BLOCK = np, 10, 2
    p._restart_requested, p._active, p._processing = False, True, False
    p._lock = threading.Lock()
    p._transport_lock = threading.Lock()
    p._tempo, p._playing, p._project_samples, p._cont_samples = 100.0, False, 0, 0
    p._transport_ev = clap.clap_event_transport()
    p._p, p._steady, p._ev_count = "plugin", 7, 0
    p._main_in, p._main_out = main_in, main_out
    p._in_arrays = [(np.full((channels, 2), 99, np.float32), None)]
    p._out_arrays = [(np.full((channels, 2), 99, np.float32), None)]
    p._process = clap.clap_process()
    calls, snapshots = [], []
    monkeypatch.setattr(clap.win_editor.kernel32, "GetCurrentThreadId", lambda: 42)

    def fill(midi, start, n):
        assert p._lock.locked()
        calls.append(("midi", start, n))
        p._ev_count = 4

    p._fill_events = fill

    def process(ptr, data):
        assert ptr == "plugin" and p._lock.locked() and p._ev_count == 4
        n = p._process.frames_count
        calls.append(("process", n, p._process.steady_time))
        snapshots.append(p._in_arrays[0][0][:, :n].copy())
        assert not np.any(p._out_arrays[0][0][:, :n])
        p._out_arrays[0][0][:, :n] = np.arange(channels)[:, None] + 3
        return clap.CLAP_PROCESS_ERROR if len(snapshots) == 1 else 1

    p._plugin = SimpleNamespace(start_processing=lambda ptr: calls.append(("start",)) or True,
                                reset=lambda ptr: calls.append(("reset",)), process=process)
    result = p(np.array([1, 2, 3], np.float32), 10, reset=True, midi=[(0, b"x")])
    assert calls == [("start",), ("reset",), ("midi", 0, 2), ("process", 2, 7),
                     ("midi", 2, 1), ("process", 1, 9)]
    expected = np.zeros((2, 3), np.float32)
    if main_out is not None:
        expected[:, 2] = [3, 4 if channels == 2 else 3]
    np.testing.assert_array_equal(result, expected)
    np.testing.assert_array_equal(snapshots[0], np.tile([[1, 2]], (channels, 1)) if main_in is not None else np.zeros((channels, 2)))
    assert p._ev_count == 0 and p._steady == 10 and p._audio_thread == 42

    def fail(*args):
        raise RuntimeError("process failed")
    p._plugin.process = fail
    with pytest.raises(RuntimeError, match="process failed"):
        p(np.array([1], np.float32), 10, midi=[(0, b"x")])
    assert p._ev_count == 0 and p._steady == 10 and not p._lock.locked()


@pytest.mark.parametrize("empty,event_in,refuse", [
    (False, True, True),
    (False, False, False),
    (True, False, False),
    (True, True, False),
])
def test_vst3_setup_bus_arrangements_activation_and_buffers(monkeypatch, empty, event_in, refuse):
    p = object.__new__(vst3.Vst3Plugin)
    p._component, p._processor, p._subcats, p.MAX_BLOCK = "component", "processor", b"", 4
    calls = []
    ins = [] if empty else [(1, vst3.kDefaultActive), (2, 0)]
    outs = [] if empty else [(1, vst3.kDefaultActive)]
    arrangements = {
        **{(vst3.kInput, i): vst3.vst3_abi.arrangement_for_channels(ch) for i, (ch, _) in enumerate(ins)},
        **{(vst3.kOutput, i): vst3.vst3_abi.arrangement_for_channels(ch) for i, (ch, _) in enumerate(outs)},
    }

    def count(media, direction):
        if media == vst3.kAudio:
            return len(ins if direction == vst3.kInput else outs)
        return (2 if direction == vst3.kInput else 1) if event_in else 0

    def info(media, direction, index, ptr):
        channels, flags = (ins if direction == vst3.kInput else outs)[index]
        b = ctypes.cast(ptr, ctypes.POINTER(vst3.BusInfo)).contents
        b.channelCount, b.flags = channels, flags
        b.busType = vst3.kMain if index == 0 else 1
        return 0

    def set_arrangements(in_arr, n_in, out_arr, n_out):
        w_in = [in_arr[i] for i in range(n_in)]
        w_out = [out_arr[i] for i in range(n_out)]
        calls.append(("arrange", w_in, w_out))
        if refuse and w_in == [vst3.kSpeakerStereo] * 2:
            return 1
        for i, v in enumerate(w_in):
            arrangements[(vst3.kInput, i)] = v
        for i, v in enumerate(w_out):
            arrangements[(vst3.kOutput, i)] = v
        return 0

    def get_arrangement(direction, index, out):
        calls.append(("get_arrangement", direction, index))
        out._obj.value = arrangements[(direction, index)]
        return 0

    def method(ptr, slot, *types):
        if ptr == "component":
            return {7: count, 8: info, 10: lambda *a: calls.append(("activate", *a)) or 0}[slot]
        assert ptr == "processor"
        return {3: set_arrangements, 4: get_arrangement}[slot]

    monkeypatch.setattr(vst3, "_method", method)
    if empty and not event_in:
        with pytest.raises(vst3.Vst3Error, match="the plugin has no audio input or output"):
            p._setup_buses()
        assert calls == []
        return
    p._setup_buses()
    if empty:
        assert not any(c[0] in ("arrange", "get_arrangement") for c in calls)
        assert [c for c in calls if c[0] == "activate"] == [
            ("activate", vst3.kEvent, vst3.kInput, 0, 1),
            ("activate", vst3.kEvent, vst3.kInput, 1, 0),
            ("activate", vst3.kEvent, vst3.kOutput, 0, 1),
        ]
        assert p._in_data == [] and p._out_data == []
        assert p._in_bufs_ptr is None and p._out_bufs_ptr is None
        assert (p.channels, p._out_ch, p.no_output, p.accepts_midi, p.midi_out_capable, p.is_instrument) == (
            0, 0, True, True, True, False
        )
        return
    assert calls[0] == ("arrange", [vst3.kSpeakerStereo] * 2, [vst3.kSpeakerStereo])
    if refuse:
        assert calls[1] == ("arrange", [vst3.kSpeakerMono, vst3.kSpeakerStereo], [vst3.kSpeakerMono])
    activations = [c for c in calls if c[0] == "activate"]
    assert activations[:3] == [("activate", vst3.kAudio, vst3.kInput, 0, 1),
                              ("activate", vst3.kAudio, vst3.kInput, 1, 0),
                              ("activate", vst3.kAudio, vst3.kOutput, 0, 1)]
    assert activations[3:] == ([("activate", vst3.kEvent, vst3.kInput, 0, 1),
                               ("activate", vst3.kEvent, vst3.kInput, 1, 0),
                               ("activate", vst3.kEvent, vst3.kOutput, 0, 1)] if event_in else [])
    exp_ch = 1 if refuse else 2
    assert [a.shape for a in p._in_data] == [(exp_ch, 4), (2, 4)]
    assert [a.shape for a in p._out_data] == [(exp_ch, 4)]
    assert not any(np.any(a) for a in p._in_data + p._out_data)
    assert (p.channels, p._out_ch, p.no_output, p.accepts_midi) == (exp_ch, exp_ch, False, event_in)
