"""VEXT's own VST3 host (app/hosting/vst3.py): lifecycle order, bus negotiation, shell class enumeration, state
round trips (including state saved by the old JUCE-based host), the no-controller case and the async rate change.
Fake COM objects only; the real-plugin smoke tests at the end skip when the plugin isn't installed."""
import base64
import ctypes
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from app.hosting import juce_state, vst3, vst3_abi, vst3_editor

# A real state blob JUCE's VST3 wrapper wrote (Ali3n Sample Rate Degrader, saved through the old host).
JUCE_BLOB = base64.b64decode(
    "VkMyIUcBAAA8P3htbCB2ZXJzaW9uPSIxLjAiIGVuY29kaW5nPSJVVEYtOCI/PiA8VlNUM1BsdWdpblN0YXRlPjxJQ29tcG9uZW50PjE2OC5WTWpMZ0xGLi4uLk8rZldhckFoY2tJMmJvOGxhOEhSTHQuaUhmVGxhaThGWW80MVk4SFJVVFlUSzNIeE85LkJPUEVqVEEwVFFUVWpUUzRDT1BFalRBMERIb1FWT2hQVlltSVdYalVsSGZYV1hyVVdZOEhSTHYuaUt2SHhLOXZ5S1BFalRBMFRRVFVqVFM0Qy4uLi4uLi4uLi4uZlJVTVRRUElXWjFFRmNrUVRYekVGLkFEZlA0QVdYeU1HLkFEdi4uekEuLi4uLi4uLi5KVTBQRUFrYm9ZV1h6VUZRZ1FXWDwvSUNvbXBvbmVudD48L1ZTVDNQbHVnaW5TdGF0ZT4A")


# ---------- JUCE state blobs ----------

def test_juce_base64_roundtrip_and_known_blob():
    for data in (b"", b"a", b"\x00\xff" * 33, bytes(range(256))):
        assert juce_state.b64_decode(juce_state.b64_encode(data)) == data
    component, controller = juce_state.parse_state(JUCE_BLOB)
    assert len(component) == 168 and controller is None
    assert juce_state.build_state(component) == JUCE_BLOB  # byte-exact with what JUCE wrote


def test_juce_state_with_controller_part_and_garbage():
    blob = juce_state.build_state(b"comp", b"ctrl")
    assert juce_state.parse_state(blob) == (b"comp", b"ctrl")
    for bad in (b"", b"not a blob at all", b"VC2!\x04\x00\x00\x00<a/>\x00"):
        with pytest.raises(juce_state.JuceStateError):
            juce_state.parse_state(bad)


# ---------- helpers: a Vst3Plugin shell and fake COM calls ----------

class FakeStream:
    made = []

    def __init__(self, data=b""):
        self.data, self.ptr = bytes(data), 1000 + len(FakeStream.made)
        FakeStream.made.append(self)

    def rewind(self):
        pass

    def getvalue(self):
        return self.data


def plugin_shell(**attrs):
    p = object.__new__(vst3.Vst3Plugin)
    p._lock = __import__("threading").Lock()
    p._component, p._controller, p._processor = 10, 20, 30
    p._active, p._errors, p._ctx = False, 0, vst3.ProcessContext()
    for key, value in attrs.items():
        setattr(p, key, value)
    return p


def recorder(monkeypatch, results=None):
    """Replaces vst3._method: every call is logged as (pointer, slot, args); `results` maps (ptr, slot) -> tresult."""
    calls, results = [], results or {}

    def method(ptr, slot, *types):
        def invoke(*args):
            calls.append((ptr, slot, args))
            return results.get((ptr, slot), 0)
        return invoke
    monkeypatch.setattr(vst3, "_method", method)
    return calls


# ---------- lifecycle order ----------

def test_activate_order_and_hard_failures(monkeypatch):
    calls = recorder(monkeypatch)
    p = plugin_shell(block_size=256)
    p._activate(48000, 256)
    assert [(c[0], c[1]) for c in calls] == [(30, 5), (30, 7), (10, 11), (30, 8)]  # can/setup/active/processing
    assert p._active
    p._deactivate()
    assert [(c[0], c[1]) for c in calls[4:]] == [(30, 8), (10, 11)] and not p._active  # reverse order
    assert [c[2][0] for c in calls[4:]] == [0, 0]

    for failing, message in (((30, 5), "32-bit"), ((30, 7), "setupProcessing"), ((10, 11), "setActive")):
        recorder(monkeypatch, {failing: 1 if failing == (30, 5) else 0x80004005 - (1 << 32)})
        q = plugin_shell()
        with pytest.raises(vst3.Vst3Error, match=message):
            q._activate(48000, 256)
        assert not q._active


def test_set_processing_not_implemented_is_fine_but_a_hard_error_is_not(monkeypatch):
    recorder(monkeypatch, {(30, 8): 0x80004001 - (1 << 32)})  # kNotImplemented: Vienna Ensemble answers it
    p = plugin_shell()
    p._activate(44100, 128)
    assert p._active
    recorder(monkeypatch, {(30, 8): 0x80070057 - (1 << 32)})  # kInvalidArgument
    q = plugin_shell()
    with pytest.raises(vst3.Vst3Error, match="setProcessing"):
        q._activate(44100, 128)
    assert not q._active


def test_a_failed_reactivation_leaves_the_plugin_silent_not_raising(monkeypatch):
    recorder(monkeypatch, {(30, 7): 1})
    p = plugin_shell(_active=False, sample_rate=48000, block_size=64, _errors=0)
    p._reactivate()  # reset / rate change / rebuild never unwind into the caller
    assert not p._active and p._errors == 1


def test_close_order_is_the_reverse_of_setup(monkeypatch):
    calls = recorder(monkeypatch)
    monkeypatch.setattr(vst3, "_release", lambda ptr: calls.append((ptr, "release", ())))
    p = plugin_shell(_active=True, _connections=(40, 50), _separate=True, _midi_map=60, main=SimpleNamespace(
        call=lambda fn, timeout=None: fn()))
    p.close()
    order = [(c[0], c[1]) for c in calls]
    assert order[:2] == [(30, 8), (10, 11)]                      # setProcessing(0), setActive(0)
    assert order[2:4] == [(40, 4), (50, 4)]                      # disconnect both ways
    assert (20, 16) in order and order.index((20, 4)) < order.index((10, 4))  # controller terminate, then component
    assert p._component is None


# ---------- bus negotiation ----------

def bus(channels):
    return SimpleNamespace(channelCount=channels)


@pytest.mark.parametrize("accepts, expected", [
    ("stereo", [([vst3.kSpeakerStereo], [vst3.kSpeakerStereo])]),
    ("mono", [([vst3.kSpeakerStereo], [vst3.kSpeakerStereo]), ([vst3.kSpeakerMono], [vst3.kSpeakerMono])]),
])
def test_bus_arrangement_stereo_then_mono(monkeypatch, accepts, expected):
    tried = []
    p = plugin_shell(_main_in=0, _main_out=0)

    def set_arrangements(w_in, w_out):
        tried.append((list(w_in), list(w_out)))
        return 0 if (w_in[0] == vst3.kSpeakerStereo) == (accepts == "stereo") else 1
    monkeypatch.setattr(p, "_set_arrangements", set_arrangements)
    p._arrange_buses([bus(1)], [bus(1)])
    assert tried == expected


def test_bus_arrangement_falls_back_to_what_the_plugin_proposes(monkeypatch):
    tried = []
    own_in, own_out = 0b111, 0b11111  # 3 and 5 channels: neither stereo nor mono
    p = plugin_shell(_main_in=0, _main_out=0)
    monkeypatch.setattr(p, "_set_arrangements", lambda i, o: tried.append((list(i), list(o))) or
                        (0 if (i, o) == ([own_in], [own_out]) else 1))
    monkeypatch.setattr(p, "_current_arrangements", lambda buses, d: [own_in] if d == vst3.kInput else [own_out])
    p._arrange_buses([bus(3)], [bus(5)])
    assert tried[-1] == ([own_in], [own_out]) and len(tried) == 2  # stereo (no distinct mono guess), the plugin's own


def test_final_arrangement_sizes_the_buffers(monkeypatch):
    p = plugin_shell(_processor=30)
    values = {(vst3.kInput, 0): 0b111, (vst3.kOutput, 0): vst3.kSpeakerMono}

    def method(ptr, slot, *types):
        def read(direction, index, out):
            out._obj.value = values[(direction, index)]
            return 0
        return read
    monkeypatch.setattr(vst3, "_method", method)
    assert p._arrangement_channels(vst3.kInput, 0, 2) == 3 and p._arrangement_channels(vst3.kOutput, 0, 2) == 1


# ---------- factory classes (a WaveShell's plugins) ----------

def test_enumerate_classes_and_shell_names(monkeypatch):
    names = [(b"Audio Module Class", "C1 comp Mono"), (b"Component Controller Class", "C1 ctl"),
             (b"Audio Module Class", "C1 comp Stereo")]

    def method(ptr, slot, *types):
        if slot == 4:
            return lambda: len(names)

        def class_info2(index, info):
            info._obj.category, info._obj.name = names[index][0], names[index][1].encode()
            return 0
        return class_info2
    monkeypatch.setattr(vst3, "_method", method)
    monkeypatch.setattr(vst3, "_query", lambda obj, iid: 77)
    monkeypatch.setattr(vst3, "_release", lambda obj: None)
    monkeypatch.setattr(vst3, "open_module", lambda binary: (object(), 5))
    assert vst3.audio_class_names("Shell.vst3") == ["C1 comp Mono", "C1 comp Stereo"]


def test_choose_class_name_hint_and_prefix():
    audio = [{"title": "Q3 Mono"}, {"title": "Q3 Stereo"}]
    assert vst3.Vst3Plugin._choose_class(audio, None, "q3 stereo", False)["title"] == "Q3 Stereo"
    assert vst3.Vst3Plugin._choose_class(audio, None, "Q3 Stereo Extra", False)["title"] == "Q3 Stereo"
    assert vst3.Vst3Plugin._choose_class(audio, "Q3 Mono", None, False)["title"] == "Q3 Mono"
    with pytest.raises(vst3.Vst3Error):
        vst3.Vst3Plugin._choose_class(audio, "Nope", None, False)


# ---------- state ----------

def state_rig(monkeypatch, results=None):
    FakeStream.made = []
    monkeypatch.setattr(vst3, "MemoryStream", FakeStream)
    return recorder(monkeypatch, results)


def test_state_restore_order_for_native_and_for_old_juce_state(monkeypatch):
    calls = state_rig(monkeypatch)
    p = plugin_shell()
    native = {"version": 1, "kind": "vst3", "complete": True, "component": base64.b64encode(b"C").decode(),
              "controller": base64.b64encode(b"K").decode()}
    assert p.graph_set_state(native) == {"complete": True}
    assert [(c[0], c[1]) for c in calls] == [(10, 12), (20, 5), (20, 6)]  # setState, setComponentState, setState
    assert [s.data for s in FakeStream.made] == [b"C", b"K"]

    calls.clear()
    FakeStream.made = []
    old = {"version": 1, "kind": "raw_state", "complete": True, "data": base64.b64encode(JUCE_BLOB).decode()}
    assert p.graph_set_state(old) == {"complete": True}
    assert [(c[0], c[1]) for c in calls] == [(10, 12), (20, 5)]
    assert len(FakeStream.made[0].data) == 168
    for bad in ({"version": 2, "kind": "vst3"}, {"version": 1, "kind": "mystery"}):
        with pytest.raises(ValueError):
            p.graph_set_state(bad)


def test_state_controller_declining_is_ignored_but_component_refusal_is_not(monkeypatch):
    state_rig(monkeypatch, {(20, 5): 0x80004001 - (1 << 32), (20, 6): 1})
    p = plugin_shell()
    p._apply_state(b"C", b"K")  # a combined component answers kNotImplemented: not an error
    state_rig(monkeypatch, {(10, 12): 1})
    with pytest.raises(RuntimeError, match="component refused"):
        p._apply_state(b"C", None)


def test_state_roundtrip_through_get(monkeypatch):
    FakeStream.made = []
    monkeypatch.setattr(vst3, "MemoryStream", FakeStream)

    def method(ptr, slot, *types):
        def invoke(handle):
            stream = next(s for s in FakeStream.made if s.ptr == handle)
            stream.data = b"component-state" if ptr == 10 else b"controller-state"
            return 0 if ptr == 10 else 1  # the controller has no state of its own
        return invoke
    monkeypatch.setattr(vst3, "_method", method)
    p = plugin_shell()
    state = p.graph_get_state()
    assert state["kind"] == "vst3" and state["complete"] and "controller" not in state
    assert base64.b64decode(state["component"]) == b"component-state"


# ---------- no controller, restart flags, rate changes ----------

def test_plugin_without_controller_still_has_a_handler(monkeypatch):
    chosen = {"title": "NoCtl", "vendor": b"", "subs": b"", "cid": b"a" * 16}
    monkeypatch.setattr(vst3.Vst3Plugin, "_load_factory", lambda self, module: 10)
    monkeypatch.setattr(vst3.Vst3Plugin, "_audio_classes", lambda self, module: [chosen])
    monkeypatch.setattr(vst3.Vst3Plugin, "_set_host_context", lambda self: None)
    monkeypatch.setattr(vst3.Vst3Plugin, "_setup_buses", lambda self: None)
    monkeypatch.setattr(vst3.Vst3Plugin, "_activate", lambda self, rate, block: None)

    def method(ptr, slot, *types):
        def invoke(*args):
            if (ptr, slot) == (10, 6):
                ctypes.cast(args[2], ctypes.POINTER(ctypes.c_void_p)).contents.value = 20
            return 0  # getControllerClassId leaves a zero class id: no controller
        return invoke
    monkeypatch.setattr(vst3, "_method", method)
    monkeypatch.setattr(vst3, "_query", lambda obj, iid: 21 if iid == vst3.IID_IAudioProcessor else None)
    p = vst3.Vst3Plugin("x.vst3", object(), 48000, 256)
    assert p._controller is None and not p.has_editor
    assert p._handler is not None and p._handler.take_edits() == []  # _block calls this on every block


def test_restart_flags(monkeypatch):
    posted = []
    p = plugin_shell(main=SimpleNamespace(post=posted.append), latency_revision=0, params_revision=0)
    p._on_restart(vst3_abi.kLatencyChanged)
    p._on_restart(vst3_abi.kParamValuesChanged | vst3_abi.kParamTitlesChanged)
    assert (p.latency_revision, p.params_revision) == (1, 1) and posted == []
    p._on_restart(vst3_abi.kMidiCCAssignmentChanged)
    p._on_restart(vst3_abi.kIoChanged)
    assert posted == [p._refresh_midi_map, p._rebuild]


def test_rate_change_never_blocks_the_render_thread(monkeypatch):
    import numpy as np

    class Main:
        posted = []

        def post(self, fn):
            self.posted.append(fn)

        def call(self, *a, **k):
            raise AssertionError("the audio path must not wait for the main thread")
    monkeypatch.setattr(vst3.win_editor.kernel32, "GetCurrentThreadId", lambda: 1)
    p = plugin_shell(main=Main(), sample_rate=48000, _rate_job=False, _audio_thread=None)
    out = p(np.ones((2, 128), np.float32), 44100)
    assert out.shape == (2, 128) and not out.any() and len(Main.posted) == 1 and p._rate_job
    p(np.ones((2, 128), np.float32), 44100)
    assert len(Main.posted) == 1  # one job at a time
    reconfigured = []
    monkeypatch.setattr(p, "_reactivate", lambda: reconfigured.append(p.sample_rate))
    p._component = 10
    Main.posted[0]()
    assert reconfigured == [44100] and not p._rate_job and p._ctx.sampleRate == 44100.0


def test_context_requirements_are_queried_between_initialize_and_activate(monkeypatch):
    p = plugin_shell(context_needs=0)
    released = []
    monkeypatch.setattr(vst3, "_query", lambda obj, iid: 99 if iid == vst3.IID_IProcessContextRequirements else None)
    monkeypatch.setattr(vst3, "_release", released.append)
    recorder(monkeypatch)
    p._read_context_requirements()
    assert released == [99] and p.context_needs == 0


# ---------- the editor's initial onSize (vst3_editor.show_editor) ----------

class _FakeEditorWindow:
    def __init__(self, title, width, height, resizable, **kwargs):
        self.hwnd = 888
        self.closed = False

    def dpi_scale(self):
        return 1.0

    def show(self):
        pass

    def destroy(self):
        self.closed = True


def _show_editor_with_view(monkeypatch, on_size):
    """Runs show_editor on fake views; `on_size(args)` answers IPlugView::onSize. Returns (calls, host)."""
    calls = []
    monkeypatch.setattr(vst3_editor.win_editor, "EditorWindow", _FakeEditorWindow)
    monkeypatch.setattr(vst3_editor, "_query", lambda v, iid: 0)
    monkeypatch.setattr(vst3_editor, "_release", lambda ptr: None)

    def fake_method(ptr, slot, *types):
        def call(*args):
            calls.append(slot)
            if slot == vst3_abi.SLOT_IEditController_createView:
                return 1234
            if slot == vst3_abi.SLOT_IPlugView_getSize:
                rect = ctypes.cast(args[0], ctypes.POINTER(vst3_abi.ViewRect)).contents
                rect.left, rect.top, rect.right, rect.bottom = 0, 0, 500, 318
                return vst3_abi.kResultOk
            if slot == vst3_abi.SLOT_IPlugView_onSize:
                return on_size(args)
            return vst3_abi.kResultOk
        return call

    monkeypatch.setattr(vst3_editor, "_method", fake_method)
    host = vst3_editor.Vst3EditorMixin()
    host._controller = 1
    host.name = "Sync Vx"
    host.hidden_editor = False
    host.editor_hwnd = None
    host._pending_out = {}
    host._pending_lock = threading.Lock()
    host._frame = SimpleNamespace(ptr=99)
    host.main = SimpleNamespace(pump=lambda fn: None)
    return calls, host


def test_show_editor_sends_initial_onsize_after_attach_with_the_view_size(monkeypatch):
    sizes = []

    def accept(args):
        rect = ctypes.cast(args[0], ctypes.POINTER(vst3_abi.ViewRect)).contents
        sizes.append((rect.right - rect.left, rect.bottom - rect.top))
        return vst3_abi.kResultOk

    calls, host = _show_editor_with_view(monkeypatch, accept)
    host.show_editor(threading.Event())
    assert sizes == [(500, 318)]  # one call, even though the size is unchanged from the window's
    assert calls.index(vst3_abi.SLOT_IPlugView_onSize) > calls.index(vst3_abi.SLOT_IPlugView_attached)
    assert host.editor_hwnd is None  # torn down normally


def test_show_editor_survives_an_onsize_the_plugin_refuses(monkeypatch, capsys):
    calls, host = _show_editor_with_view(monkeypatch, lambda args: vst3_abi.kResultFalse)
    host.show_editor(threading.Event())  # must not raise
    assert vst3_abi.SLOT_IPlugView_removed in calls  # the editor still closes cleanly
    assert "[vst3] initial onSize for Sync Vx: 0x1" in capsys.readouterr().err


def test_show_editor_survives_an_onsize_that_raises(monkeypatch, capsys):
    def boom(args):
        raise OSError("plugin crashed in onSize")

    calls, host = _show_editor_with_view(monkeypatch, boom)
    host.show_editor(threading.Event())  # must not raise
    assert vst3_abi.SLOT_IPlugView_removed in calls
    assert "[vst3] initial onSize for Sync Vx: OSError('plugin crashed in onSize')" in capsys.readouterr().err


# ---------- real plugins (skipped when not installed) ----------

VST3_DIR = Path(os.environ.get("CommonProgramFiles", r"C:\Program Files\Common Files")) / "VST3"
SMOKE = [("TAL Software/TAL-Chorus-LX.vst3", False), ("Vox Samples/Ali3n Sample Rate Degrader.vst3", False),
         ("Antares/AVOX CHOIR.vst3", False), ("TAL Software/TAL-NoiseMaker.vst3", True)]

SCRIPT = r'''
import json, os, sys
import numpy as np
sys.path.insert(0, sys.argv[1])
from app.hosting import deps, win_editor
from app.hosting.vst3 import Vst3Plugin
main = win_editor.MainThread()
plugin = Vst3Plugin(deps.vst3_binary(sys.argv[2]), main, 48000, 512)
t = np.arange(4800) / 48000.0
tone = np.stack([np.sin(2 * np.pi * 440 * t)] * 2).astype(np.float32) * 0.5
midi = [(0, b"\x90\x3c\x64")] if plugin.is_instrument else None
peak = 0.0
for _ in range(6):
    out = plugin(tone, 48000, midi=midi)
    midi = None
    peak = max(peak, float(np.abs(out).max()))
state = plugin.graph_get_state()
plugin.graph_set_state(state)
print(json.dumps({"peak": peak, "shape": list(out.shape), "instrument": plugin.is_instrument,
                  "state": state["complete"], "latency": plugin.latency_samples}), flush=True)
import ctypes  # TerminateProcess like host_worker._exit_now: PACE plugins hang in DLL unload at a normal exit
k = ctypes.WinDLL("kernel32")
k.GetCurrentProcess.restype = ctypes.c_void_p
k.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
k.TerminateProcess(k.GetCurrentProcess(), 0)
'''


@pytest.mark.parametrize("relative, instrument", SMOKE)
def test_real_plugin_loads_processes_and_keeps_state(relative, instrument, tmp_path):
    path = VST3_DIR / relative
    if not path.exists():
        pytest.skip(f"{relative} is not installed")
    script = tmp_path / "smoke.py"
    script.write_text(SCRIPT, encoding="utf-8")
    out, err = tmp_path / "out.txt", tmp_path / "err.txt"
    # Files, not pipes: a PACE-protected plugin leaves a helper that inherits the pipe and never closes it.
    with open(out, "w") as o, open(err, "w") as e:
        run = subprocess.run([sys.executable, str(script), str(ROOT), str(path)], stdout=o, stderr=e, timeout=120)
    assert run.returncode == 0, err.read_text()[-600:]
    result = json.loads(out.read_text().strip().splitlines()[-1])
    assert result["shape"] == [2, 4800] and result["instrument"] is instrument and result["state"]
    assert result["peak"] > 0.0  # it made sound: a dead activation would be silence


# ---------- mono-in / mono-out Waves variants (Doppler Mono, Enigma Mono/Stereo) ----------

def test_bus_arrangement_mono_in_stereo_out_fallback(monkeypatch):
    """The plugin declares 2 channels on both buses but only takes mono in / stereo out."""
    tried = []
    p = plugin_shell(_main_in=0, _main_out=0)
    want = ([vst3.kSpeakerMono], [vst3.kSpeakerStereo])

    def set_arrangements(w_in, w_out):
        tried.append((list(w_in), list(w_out)))
        return 0 if (list(w_in), list(w_out)) == want else 1
    monkeypatch.setattr(p, "_set_arrangements", set_arrangements)
    monkeypatch.setattr(p, "_current_arrangements", lambda buses, d: [0] * len(buses))
    label = p._arrange_buses([bus(2)], [bus(2)])
    assert tried[-1] == want and label == "mono in / stereo out"
    assert len(tried) == len({(tuple(a), tuple(b)) for a, b in tried})  # nothing is submitted twice


def test_bus_arrangement_stereo_in_mono_out_and_none(monkeypatch):
    p = plugin_shell(_main_in=0, _main_out=0)
    monkeypatch.setattr(p, "_current_arrangements", lambda buses, d: [0] * len(buses))
    monkeypatch.setattr(p, "_set_arrangements", lambda i, o: 0 if o == [vst3.kSpeakerMono] and i == [vst3.kSpeakerStereo] else 1)
    assert p._arrange_buses([bus(1)], [bus(2)]) == "stereo in / mono out"
    monkeypatch.setattr(p, "_set_arrangements", lambda i, o: 1)
    assert p._arrange_buses([bus(1)], [bus(2)]) is None


def test_mono_input_is_the_lr_mean_and_mono_output_is_duplicated():
    import numpy as np
    chunk = np.array([[1.0, 0.0, 0.5], [0.0, 1.0, 0.5]], dtype=np.float32)
    mono = np.zeros((1, 8), dtype=np.float32)
    vst3.Vst3Plugin._fill_main_input(mono, chunk, 3)
    assert mono[0, :3].tolist() == [0.5, 0.5, 0.5]
    p = plugin_shell(_main_out=0, _out_data=[np.array([[0.1, 0.2, 0.3, 0.4]], dtype=np.float32)], _out_arrs=[vst3.kSpeakerMono])
    out = np.zeros((2, 4), dtype=np.float32)
    p._take_output(out, 0, 4)
    assert out[0].tolist() == out[1].tolist() == pytest.approx([0.1, 0.2, 0.3, 0.4])
