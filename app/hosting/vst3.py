"""VEXT's own VST3 host: ctypes over the VST3 C++ ABI (COM vtables), no SDK and no build step.

Vst3Plugin is VEXT's only VST3 host: every VST3 plugin, and every Waves plugin through its WaveShell, opens
through it. It follows Steinberg's host workflow: setIoMode, initialize (once per object), the controller from the
component or from getControllerClassId, IComponentHandler, IConnectionPoint connect, setComponentState, bus
arrangements and activateBus, then setupProcessing, setActive, setProcessing; teardown runs in reverse. It hosts:
  * stereo audio in and out (a mono bus is adapted both ways); every other audio bus gets a silent buffer
  * analyzer routing: a plugin with no audio output (Blue Cat's FreqAnalyst) is fed the audio, and the input is
    what's heard (`no_output`)
  * instruments and MIDI-capable effects: note on/off and poly pressure directly, and CC, channel pressure and
    pitch bend through IMidiMapping (the enums are in app/hosting/vst3_abi.py)
  * edits made in the plugin's GUI, queued by IComponentHandler and sent to the processor as parameter changes
  * processor-to-controller output parameters (meters), pushed to the controller on the editor's idle tick
  * restartComponent for latency and IO changes, host transport (tempo, position) and latency reporting
  * the editor, embedded in a VEXT window (app/hosting/vst3_editor.py)

CaptureModule and the `capture_module` argument serve the Waves WaveShell capture server: one factory kept for the
whole server, and only the controller is initialised (no audio engine), as before.

The plugin's DLL is never unloaded: AVOX Choir crashes on unload (observed). The worker ends with _exit_now.
processMode is kRealtime in ProcessSetup and ProcessData (analyzers and PACE-protected plugins need it).
Plugin state saved by the old pedalboard (JUCE) host is still read: see graph_set_state and juce_state.py.

Threading: construction, setActive, setupProcessing, createView, setParamNormalized, terminate and bus rebuilds run
on the worker's main thread (MainThread.call from other threads). process() runs on the render thread.
"""

import collections
import contextlib
import ctypes
import math
import threading
import time
from ctypes import POINTER, byref, c_int16, c_int32, c_uint32, c_uint64, c_ubyte, c_float, c_void_p

from app.hosting import tempo_hint, vst3_abi, win_editor
from app.hosting.vst3_abi import (
    IID_IAudioProcessor,
    IID_IComponent,
    IID_IConnectionPoint,
    IID_IEditController,
    IID_IMidiMapping,
    IID_IPluginFactory2,
    IID_IPluginFactory3,
    IID_IProcessContextRequirements,
    kInternalError,
    kInvalidArgument,
    kNotImplemented,
    kSystemTimeValid,
    AudioBusBuffers,
    BusInfo,
    Event,
    PClassInfo,
    PClassInfo2,
    ProcessContext,
    ProcessData,
    ProcessSetup,
    Vst3Error,
    _method,
    _query,
    _release,
    kAfterTouch,
    kAudio,
    kEvent,
    kInput,
    kIoChanged,
    kLatencyChanged,
    kMidiCCAssignmentChanged,
    kParamTitlesChanged,
    kParamValuesChanged,
    kIsLive,
    kMain,
    kNoteOffEvent,
    kNoteOnEvent,
    kOutput,
    kPitchBend,
    kPlaying,
    kPolyPressureEvent,
    kProjectTimeMusicValid,
    kBarPositionValid,
    kContTimeValid,
    kDefaultActive,
    kRealtime,
    kReloadComponent,
    kResultFalse,
    kResultOk,
    kSample32,
    kSpeakerMono,
    kSpeakerStereo,
    ParameterInfo,
    kTempoValid,
    kTimeSigValid,
    SLOT_IEditController_getParameterCount,
    SLOT_IEditController_getParameterInfo,
)
from app.hosting.vst3_editor import Vst3EditorMixin
from app.hosting.vst3_objects import ComponentHandler, EventList, HostApplication, MemoryStream, ParameterChanges

NO_FACTORY_REASON = "the plugin has no VST3 factory"
AUDIO_CLASS = b"Audio Module Class"  # kVstAudioEffectClass


MAX_STATE_BYTES = 64 * 1024 * 1024
MAX_MIDI_OUT = 4096
TEMPO = 100.0  # the same default as vst2.TEMPO
_CONTEXT_VALID_FLAGS = (kTempoValid | kTimeSigValid | kProjectTimeMusicValid | kBarPositionValid
                        | kContTimeValid | kSystemTimeValid)
_ITU_SURROUND_COEFF = 0.70710678  # 1 / sqrt(2) per ITU-R BS.775


def _speaker_index(arr: int, bit: int) -> int | None:
    """Channel index of `bit` within `arr` (ascending speaker-bit order), or None if absent."""
    if not (arr & bit):
        return None
    return vst3_abi.speaker_count(arr & (bit - 1))


def _ok(result: int) -> bool:
    """A tresult is kResultOk (ctypes c_int32 returns 0x8000xxxx as negative: mask first)."""
    return (result & 0xFFFFFFFF) == kResultOk


def _buffer(data: bytes):
    """A NUL-free byte buffer for a TUID or IID argument. Keep the reference while the call runs."""
    return ctypes.create_string_buffer(bytes(data), len(data))


def _class_entry(info) -> dict:
    """One class of a factory (PClassInfo, or PClassInfo2 which also has subCategories and vendor)."""
    return {
        "cid": bytes(info.cid),
        "category": info.category,
        "title": info.name.decode("utf-8", "replace"),
        "subs": getattr(info, "subCategories", b""),
        "vendor": getattr(info, "vendor", b""),
    }


def _enumerate_classes(factory: int, factory2) -> list[dict]:
    """Every class of the factory: getClassInfo2 when the factory has IPluginFactory2, else getClassInfo."""
    classes = []
    for i in range(max(0, _method(factory, 4, c_int32)())):
        if factory2:
            info = PClassInfo2()
            result = _method(factory2, 7, c_int32, c_int32, POINTER(PClassInfo2))(i, byref(info))
        else:
            info = PClassInfo()
            result = _method(factory, 5, c_int32, c_int32, POINTER(PClassInfo))(i, byref(info))
        if _ok(result):
            classes.append(_class_entry(info))
    return classes


def _main_index(infos) -> int | None:
    """The first bus of kMain; else bus 0; None when there are no buses."""
    for i, info in enumerate(infos):
        if info.busType == kMain:
            return i
    return 0 if infos else None


def _bus_buffers(datas: list) -> tuple:
    """AudioBusBuffers for every bus: one numpy scratch buffer per bus, (channels, MAX) float32. Returns the array of
    AudioBusBuffers and the pointer arrays (both must stay referenced while the plugin is set up)."""
    bufs = (AudioBusBuffers * len(datas))()
    pointer_arrays = []
    for i, data in enumerate(datas):
        channels = data.shape[0]
        ptrs = (POINTER(c_float) * channels)(*[data[c].ctypes.data_as(POINTER(c_float)) for c in range(channels)])
        pointer_arrays.append(ptrs)
        bufs[i].numChannels = channels
        bufs[i].silenceFlags = 0
        bufs[i].channelBuffers32 = ctypes.cast(ptrs, POINTER(POINTER(c_float)))
    return bufs, pointer_arrays


def _event(kind: int, rel: int) -> Event:
    """An Event with the fields every MIDI event gets (busIndex 0, live)."""
    ev = Event()
    ev.busIndex = 0
    ev.sampleOffset = rel
    ev.ppqPosition = 0.0
    ev.flags = kIsLive
    ev.type = kind
    return ev


_MODULES: dict = {}  # normalised path -> (dll, factory): a module is loaded and InitDll'd once per process


def open_module(binary: str):
    """(dll, IPluginFactory pointer) of a VST3 binary, loaded and initialised once per process: a shell listing
    and the plugin opened afterwards share it. Raises OSError (Windows could not load it) or Vst3Error."""
    key = binary.lower()
    if key in _MODULES:
        return _MODULES[key]
    dll = ctypes.WinDLL(binary, winmode=0x8)  # LOAD_WITH_ALTERED_SEARCH_PATH
    try:
        dll.InitDll()  # optional entry point
    except AttributeError:
        pass
    try:
        get_factory = dll.GetPluginFactory
    except AttributeError:
        raise Vst3Error(NO_FACTORY_REASON) from None
    get_factory.restype = c_void_p
    factory = get_factory()
    if not factory:
        raise Vst3Error(NO_FACTORY_REASON)
    _MODULES[key] = (dll, factory)
    return dll, factory


def _factory_vendor(factory: int) -> str:
    """The factory's own vendor (IPluginFactory getFactoryInfo), '' when it won't say."""
    info = vst3_abi.PFactoryInfo()
    try:
        result = _method(factory, vst3_abi.SLOT_IPluginFactory_getFactoryInfo, c_int32,
                         POINTER(vst3_abi.PFactoryInfo))(byref(info))
    except OSError:
        return ""
    return info.vendor.decode("utf-8", "replace") if _ok(result) else ""


def class_summary(binary: str) -> tuple[list[dict], str]:
    """(every class of the factory, the factory's vendor) of a VST3 binary. Nothing is instantiated."""
    _dll, factory = open_module(binary)
    factory2 = _query(factory, IID_IPluginFactory2)
    try:
        classes = _enumerate_classes(factory, factory2)
    finally:
        _release(factory2)
    return classes, _factory_vendor(factory)


def audio_class_names(binary: str) -> list[str]:
    """The plugins a VST3 file offers (a WaveShell: one per licensed Waves plugin), by the factory's own class list
    (IPluginFactory countClasses/getClassInfo, category "Audio Module Class"). Nothing is instantiated."""
    _dll, factory = open_module(binary)
    factory2 = _query(factory, IID_IPluginFactory2)
    try:
        classes = _enumerate_classes(factory, factory2)
    finally:
        _release(factory2)
    return [c["title"] for c in classes if c["category"] == AUDIO_CLASS]


class CaptureModule:
    """A capture worker's retained factory and class list, without a scan that instantiates every class."""

    def __init__(self, binary):
        self.dll, self.factory = open_module(binary)
        self.classes = []
        for i in range(_method(self.factory, 4, c_int32)()):
            info = PClassInfo()
            if _ok(_method(self.factory, 5, c_int32, c_int32, POINTER(PClassInfo))(i, byref(info))):
                if info.category == AUDIO_CLASS:
                    self.classes.append(info)

    @property
    def names(self):
        return [c.name.decode("utf-8", "replace") for c in self.classes]



def _note_midi_event(kind, ch, d1, d2, rel) -> Event | None:
    if kind == 0x90 and d2 > 0:
        ev = _event(kNoteOnEvent, rel)
        note = ev.u.noteOn
        note.channel, note.pitch = ch, d1
        note.tuning, note.velocity = 0.0, d2 / 127.0
        note.length, note.noteId = 0, -1
    elif kind in (0x80, 0x90):  # 0x90 with velocity 0 is a note off
        ev = _event(kNoteOffEvent, rel)
        note = ev.u.noteOff
        note.channel, note.pitch = ch, d1
        note.velocity, note.noteId, note.tuning = d2 / 127.0, -1, 0.0
    elif kind == 0xA0:
        ev = _event(kPolyPressureEvent, rel)
        pressure = ev.u.polyPressure
        pressure.channel, pressure.pitch = ch, d1
        pressure.pressure, pressure.noteId = d2 / 127.0, -1
    else:
        return None
    return ev

class Vst3Plugin(Vst3EditorMixin):
    """A VST3 plugin hosted by VEXT (see the module docstring). Same contract as Vst2Plugin and ClapPlugin:
    __call__(audio, sample_rate, reset=False, midi=None) returns (2, n) float32; has_editor, name, reset,
    set_transport, latency_samples and close.

    The editor (show_editor and friends) is Vst3EditorMixin. It runs on the main thread."""

    MAX_BLOCK = 4096
    floating_editor = False
    # Main thread: how long a flush waits for the render lock before it retries on a timer, and the retry period.
    FLUSH_LOCK_WAIT = 0.002
    FLUSH_RETRY_MS = 10
    _FLUSH_TIMER_ID = 0xFF01  # MainThread timer id, far from the CLAP timer ids (small, offset by PLUGIN_TIMER_BASE)

    def __init__(self, binary: str, main_thread: "win_editor.MainThread", rate: int, block: int,
                 hint: str | None = None, name: str | None = None, *,
                 capture_module: "CaptureModule | None" = None) -> None:
        self.main = main_thread
        self.path = binary
        self.sample_rate = int(rate)
        self.block_size = max(1, min(int(block), self.MAX_BLOCK))
        self.name = ""
        self.vendor = ""
        self.is_instrument = False
        self.accepts_midi = False
        self.midi_out_capable = False
        self.sidechain_inputs: list[str] = []
        self.no_output = True  # set from the buses in _setup_buses; True until then (the analyzer routing)
        self.has_editor = False
        self.channels = 0  # main input bus channels (the analyzer's, as before)
        self.editor_hwnd: int | None = None
        self._window = None
        self._view = None
        self._frame = None
        self._lock = threading.Lock()  # process() vs. reconfigure, reset and close
        self._pending_out: dict = {}  # output parameter values for the editor / controller sync
        self._pending_lock = threading.Lock()
        self._param_flush_pending = False
        self._flush_retry_armed = False  # a main-thread timer is retrying a flush that found the render lock busy
        self._midi_out: collections.deque = collections.deque(maxlen=MAX_MIDI_OUT)
        self._midi_out_lock = threading.Lock()
        self._transport_lock = threading.Lock()
        self._playing = False
        self._tempo = TEMPO
        self._time_sig_num = 4
        self._time_sig_den = 4
        self._project_samples = 0
        self._cont_samples = 0
        self._active = False
        self._errors = 0
        self._audio_thread: int | None = None
        self._dll = None
        self._factory = None
        self._host = None
        self._handler = None
        self._component = None
        self._processor = None
        self._controller = None
        self._midi_map = None
        self._separate = False
        self._connections = (None, None)
        self._subcats = b""
        self._main_in: int | None = None
        self._main_out: int | None = None
        self._event_in: int | None = None
        self._event_out: int | None = None
        self.context_needs = 0  # IProcessContextRequirements flags the plugin asked for
        self.latency_revision = 0  # bumped by restartComponent(kLatencyChanged)
        self.params_revision = 0  # bumped by kParamValuesChanged / kParamTitlesChanged
        self._rate_job = False  # a sample-rate change is scheduled on the main thread (see __call__)
        self._target_rate = self.sample_rate
        self._buses_ready = False
        self._renegotiate = False
        self._n_in = 0
        self._n_out = 0
        self._in_ch = 0
        self._out_ch = 0
        self._in_arrs: list[int] = []
        self._out_arrs: list[int] = []
        self._in_data: list = []
        self._out_data: list = []
        self._in_bufs = None
        self._out_bufs = None
        self._in_bufs_ptr = None
        self._out_bufs_ptr = None
        self._in_ptrs: list = []
        self._out_ptrs: list = []
        self._in_params = ParameterChanges()
        self._out_params = ParameterChanges()
        self._events = EventList()
        self._out_events = EventList()  # what the plugin emits (MIDI out); drained and dropped each block
        self._ctx = ProcessContext()
        self._ctx.sampleRate = float(self.sample_rate)
        self._ctx.tempo = TEMPO
        self._ctx.timeSigNumerator = 4
        self._ctx.timeSigDenominator = 4
        self._ctx.state = (kTempoValid | kTimeSigValid | kProjectTimeMusicValid | kBarPositionValid
                           | kContTimeValid | kSystemTimeValid)
        self._ctx_ptr = ctypes.pointer(self._ctx)

        self._factory = self._load_factory(capture_module)
        capture = capture_module is not None
        audio = self._audio_classes(capture_module)
        if not audio:
            raise Vst3Error("the plugin file has no audio module")
        chosen = self._choose_class(audio, name, hint, capture)
        self.name = chosen["title"]
        self.vendor = chosen["vendor"].decode(errors="replace")
        self._subcats = chosen["subs"]
        cid = _buffer(chosen["cid"])

        self._host = HostApplication()
        if not capture:
            self._set_host_context()

        try:
            create = _method(self._factory, 6, c_int32, c_void_p, c_void_p, POINTER(c_void_p))
            self._create_component(create, cid, capture)
            self._create_controller(create)
            self._handler = ComponentHandler(on_restart=self._on_restart)
            if self._controller:  # the handler goes first, then connect and sync (Steinberg's host workflow)
                _method(self._controller, 16, c_int32, c_void_p)(self._handler.ptr)
                self._midi_map = _query(self._controller, IID_IMidiMapping)
            self._connect_controller()
            self._sync_controller_state()
            self._read_context_requirements()
            if not capture:
                self._setup_buses()
                self._activate(self.sample_rate, self.block_size)
            self.has_editor = self._controller is not None
            self.tempo_hint = (tempo_hint.from_context_needs(self.context_needs)
                               or tempo_hint.from_names(self._parameter_names()))
        except Exception:
            self.close()
            raise

    def _load_factory(self, capture_module):
        """Load the native module, or borrow the capture module's existing factory."""
        if capture_module is not None:
            self._dll = capture_module.dll
            return capture_module.factory
        self._dll, factory = open_module(self.path)
        return factory

    def _audio_classes(self, capture_module):
        if capture_module is not None:
            audio = [_class_entry(c) for c in capture_module.classes]
        else:
            factory2 = _query(self._factory, IID_IPluginFactory2)
            try:
                classes = _enumerate_classes(self._factory, factory2)
            finally:
                _release(factory2)
            audio = [c for c in classes if c["category"] == AUDIO_CLASS]
        return audio

    def _set_host_context(self):
        factory3 = _query(self._factory, IID_IPluginFactory3)
        if factory3:
            try:
                _method(factory3, 9, c_int32, c_void_p)(self._host.ptr)  # setHostContext
            finally:
                _release(factory3)

    def _create_component(self, create, cid, capture):
        component = c_void_p()
        iid_component = _buffer(IID_IComponent)
        result = create(ctypes.addressof(cid), ctypes.addressof(iid_component), byref(component))
        if not _ok(result) or not component.value:
            raise Vst3Error("the plugin couldn't create its component")
        self._component = component.value
        # IComponent::setIoMode is the one call allowed (and meant) before initialize; kSimple = 0. Best effort.
        self._try(lambda: _method(self._component, 6, c_int32, c_int32)(0))
        if not _ok(_method(self._component, 3, c_int32, c_void_p)(self._host.ptr)):
            raise Vst3Error("the plugin's component didn't initialize")
        self._processor = _query(self._component, IID_IAudioProcessor)
        if self._processor is None and not capture:
            raise Vst3Error("the plugin has no audio processor")

    def _create_controller(self, create):
        """Use the component's controller, otherwise instantiate its named controller class."""
        self._controller = _query(self._component, IID_IEditController)
        if self._controller is None:
            cid_out = (ctypes.c_ubyte * 16)()
            result = _method(self._component, 5, c_int32, c_void_p)(ctypes.addressof(cid_out))
            if _ok(result) and any(cid_out):
                ctrl_cid = _buffer(bytes(cid_out))
                iid_controller = _buffer(IID_IEditController)
                ctrl = c_void_p()
                result = create(ctypes.addressof(ctrl_cid), ctypes.addressof(iid_controller), byref(ctrl))
                if _ok(result) and ctrl.value:
                    self._controller = ctrl.value
                    self._separate = True
                    _method(self._controller, 3, c_int32, c_void_p)(self._host.ptr)

    def _read_context_requirements(self) -> None:
        """IProcessContextRequirements (VST 3.7), between initialize and setActive: the ProcessContext fields the
        plugin wants. The host fills all of them it has (tempo, time signature, project/continuous/system time), so
        this only records the request (context_needs)."""
        for owner in (self._processor, self._component):
            req = _query(owner, IID_IProcessContextRequirements)
            if req:
                try:
                    self.context_needs = int(_method(req, 3, c_uint32)()) & 0xFFFFFFFF
                except Exception:  # noqa: BLE001
                    self.context_needs = 0
                finally:
                    _release(req)
                return

    def _parameter_names(self) -> list[str]:
        """Titles and short titles of the controller's first MAX_PARAMS parameters (tempo_hint). Best effort: a
        plugin that can't list them just has no name hint."""
        ctrl = self._controller
        if not ctrl:
            return []
        names: list[str] = []
        try:
            count = int(_method(ctrl, SLOT_IEditController_getParameterCount, c_int32)())
            info = ParameterInfo()
            for index in range(max(0, min(count, tempo_hint.MAX_PARAMS))):
                get = _method(ctrl, SLOT_IEditController_getParameterInfo, c_int32, c_int32, c_void_p)
                if _ok(get(index, ctypes.addressof(info))):
                    names += [info.title, info.shortTitle]
        except Exception:  # noqa: BLE001 - the names listed so far
            return names
        return names

    def _connect_controller(self):
        if self._separate:
            a = _query(self._component, IID_IConnectionPoint)
            b = _query(self._controller, IID_IConnectionPoint)
            if a and b:
                _method(a, 3, c_int32, c_void_p)(b)
                _method(b, 3, c_int32, c_void_p)(a)
            self._connections = (a, b)

    def _sync_controller_state(self):
        if self._controller and self._separate:
            try:
                stream = MemoryStream()
                if _ok(_method(self._component, 13, c_int32, c_void_p)(stream.ptr)):
                    stream.rewind()
                    _method(self._controller, 5, c_int32, c_void_p)(stream.ptr)
            except Exception:  # noqa: BLE001 - state sync is best effort
                pass

    @staticmethod
    def _choose_class(audio: list, name: str | None, hint: str | None, capture: bool) -> dict:
        """The class to host: `name` (exact), else `hint` (case-insensitive), else the first. A `name` that matches
        nothing is an error. A capture module must offer the hint."""
        low = (hint or "").lower()
        found = None
        if name:
            found = next((c for c in audio if c["title"] == name), None)
        if found is None and hint:
            found = next((c for c in audio if c["title"].lower() == low), None)
        if found is None and low and not name:  # a catalog name that differs a little ("X" vs "X Stereo")
            found = next((c for c in audio if c["title"].lower().startswith(low) or low.startswith(c["title"].lower())), None)
        if found is None and name:
            raise Vst3Error(f"the file has no plugin named '{name}'")
        if found is None and capture:
            raise Vst3Error("the WaveShell does not offer the requested plugin")
        return found or audio[0]

    # ---- buses ----

    def _query_buses(self, bus_count, bus_info, direction: int) -> list:
        infos = []
        for i in range(max(0, bus_count(kAudio, direction))):
            info = BusInfo()
            bus_info(kAudio, direction, i, byref(info))
            infos.append(info)
        return infos

    def _setup_buses(self) -> None:
        """Bus enumeration, arrangements, activation and scratch buffers for every audio bus (main thread)."""
        import numpy as np

        comp = self._component
        bus_count = _method(comp, 7, c_int32, c_int32, c_int32)
        bus_info = _method(comp, 8, c_int32, c_int32, c_int32, c_int32, POINTER(BusInfo))

        ins = self._query_buses(bus_count, bus_info, kInput)
        outs = self._query_buses(bus_count, bus_info, kOutput)
        event_in = 0 if bus_count(kEvent, kInput) > 0 else None
        self._event_out = 0 if bus_count(kEvent, kOutput) > 0 else None
        self.midi_out_capable = self._event_out is not None
        main_in, main_out = _main_index(ins), _main_index(outs)
        # An analyzer: no main output, or one the plugin doesn't activate by default. Only active
        # buses count (e.g. BC FreqAnalyst's stereo output is "Unused").
        self.no_output = main_out is None or not (outs[main_out].flags & kDefaultActive)
        self.accepts_midi = event_in is not None
        self.is_instrument = ((main_out is not None and (main_in is None or ins[main_in].channelCount == 0)
                               and event_in is not None)
                              or b"Instrument" in self._subcats)
        if main_in is None and main_out is None and event_in is None and self._event_out is None:
            raise Vst3Error("the plugin has no audio input or output")
        self._main_in, self._main_out, self._event_in = main_in, main_out, event_in
        self._n_in, self._n_out = len(ins), len(outs)
        self.sidechain_inputs = [info.name for i, info in enumerate(ins) if i != main_in]

        if ins or outs:
            self._arrange_buses(ins, outs)
            self._in_arrs = [self._final_arrangement(kInput, i, ins[i].channelCount) for i in range(len(ins))]
            self._out_arrs = [self._final_arrangement(kOutput, i, outs[i].channelCount) for i in range(len(outs))]
            in_ch = [max(1, vst3_abi.speaker_count(arr)) for arr in self._in_arrs]
            out_ch = [max(1, vst3_abi.speaker_count(arr)) for arr in self._out_arrs]
        else:
            self._in_arrs, self._out_arrs = [], []
            in_ch, out_ch = [], []
        self._activate_buses(ins, outs, bus_count)
        self._allocate_bus_buffers(in_ch, out_ch, np)
        self._buses_ready = True

    def _current_arrangements(self, buses, direction: int) -> list:
        """What the plugin says each bus is arranged as now (getBusArrangement); 0 where it will not say."""
        out = []
        read = _method(self._processor, 4, c_int32, c_int32, c_int32, POINTER(c_uint64))
        for i in range(len(buses)):
            value = c_uint64(0)
            out.append(value.value if _ok(read(direction, i, byref(value))) else 0)
        return out

    def _arrange_buses(self, ins, outs):
        """Stereo first; on refusal propose from each bus's channel count (arrangement_for_channels);
        on refusal read getBusArrangement and re-submit per the Bus Arrangement Setting Sequence; last, try
        the mono/stereo combinations on the main buses (Waves "Doppler Mono", "Enigma Mono/Stereo": mono in,
        mono or stereo out). A mono input is fed the L/R mean and a mono output is duplicated (_fill_main_input,
        _take_output). Returns a label of the arrangement accepted (None when the plugin kept its own), and
        logs it to stderr."""
        if not (ins or outs):
            return None
        stereo_in, stereo_out = [kSpeakerStereo] * len(ins), [kSpeakerStereo] * len(outs)
        if _ok(self._set_arrangements(stereo_in, stereo_out)):
            return self._log_arrangement("stereo in / stereo out")
        prop_in = [vst3_abi.arrangement_for_channels(b.channelCount) for b in ins]
        prop_out = [vst3_abi.arrangement_for_channels(b.channelCount) for b in outs]
        tried = [(stereo_in, stereo_out)]
        if (prop_in != stereo_in or prop_out != stereo_out) and _ok(self._set_arrangements(prop_in, prop_out)):
            return self._log_arrangement("the plugin's declared channel counts")
        tried.append((prop_in, prop_out))
        own_in = self._current_arrangements(ins, kInput)
        own_out = self._current_arrangements(outs, kOutput)
        final_in = [cur or prop for cur, prop in zip(own_in, prop_in)]
        final_out = [cur or prop for cur, prop in zip(own_out, prop_out)]
        if any(own_in) or any(own_out):
            if (final_in, final_out) not in tried:
                tried.append((final_in, final_out))
                if _ok(self._set_arrangements(final_in, final_out)):
                    return self._log_arrangement("the plugin's own default arrangement")
        for kind, w_in, w_out in self._main_combinations(final_in, final_out):
            if (w_in, w_out) in tried:
                continue
            tried.append((w_in, w_out))
            if _ok(self._set_arrangements(w_in, w_out)):
                return self._log_arrangement(kind)
        self._log_arrangement("none accepted; the plugin keeps its own")
        return None

    def _main_combinations(self, base_in: list, base_out: list):
        """(label, ins, outs) with the main buses set to mono/stereo combinations, other buses as in base."""
        names = {vst3_abi.kSpeakerMono: "mono", kSpeakerStereo: "stereo"}
        order = ((vst3_abi.kSpeakerMono, kSpeakerStereo), (vst3_abi.kSpeakerMono, vst3_abi.kSpeakerMono),
                 (kSpeakerStereo, vst3_abi.kSpeakerMono))
        for arr_in, arr_out in order:
            w_in, w_out = list(base_in), list(base_out)
            if self._main_in is not None and self._main_in < len(w_in):
                w_in[self._main_in] = arr_in
            if self._main_out is not None and self._main_out < len(w_out):
                w_out[self._main_out] = arr_out
            yield f"{names[arr_in]} in / {names[arr_out]} out", w_in, w_out

    def _log_arrangement(self, label: str) -> str:
        import sys

        print(f"[vst3] bus arrangement for {getattr(self, 'name', '?')}: {label}", file=sys.stderr)
        return label

    @staticmethod
    def _check_activate_bus(result: int) -> None:
        value = result & 0xFFFFFFFF
        if value not in (kResultOk, kResultFalse, kNotImplemented):
            raise Vst3Error("the plugin refused bus activation (activateBus)")

    def _activate_buses(self, ins, outs, bus_count):
        activate = _method(self._component, 10, c_int32, c_int32, c_int32, c_int32, c_ubyte)
        self._activate_audio_buses(activate, kInput, ins, self._main_in)
        self._activate_audio_buses(activate, kOutput, outs, self._main_out)
        if self._event_in is not None:
            self._activate_event_buses(activate, kInput, bus_count(kEvent, kInput))
        if self._event_out is not None:
            self._activate_event_buses(activate, kOutput, bus_count(kEvent, kOutput))

    def _activate_audio_buses(self, activate, direction: int, infos, main) -> None:
        """The main bus and any bus the plugin marks kDefaultActive are on; the rest (unfed aux/sidechain) off."""
        for i, info in enumerate(infos):
            want = 1 if (i == main or (info.flags & kDefaultActive)) else 0
            self._check_activate_bus(activate(kAudio, direction, i, want))

    def _activate_event_buses(self, activate, direction: int, count: int) -> None:
        """Only event bus 0 carries VEXT's MIDI; the others stay off."""
        for i in range(count):
            self._check_activate_bus(activate(kEvent, direction, i, 1 if i == 0 else 0))

    def _allocate_bus_buffers(self, in_ch, out_ch, np):
        # Scratch buffers for every audio bus, active or not: a plugin must never see a NULL bus pointer.
        self._in_data = [np.zeros((max(1, c), self.MAX_BLOCK), dtype=np.float32) for c in in_ch]
        self._out_data = [np.zeros((max(1, c), self.MAX_BLOCK), dtype=np.float32) for c in out_ch]
        self._in_bufs, self._in_ptrs = _bus_buffers(self._in_data)
        self._out_bufs, self._out_ptrs = _bus_buffers(self._out_data)
        self._in_bufs_ptr = ctypes.cast(self._in_bufs, POINTER(AudioBusBuffers)) if self._n_in else None
        self._out_bufs_ptr = ctypes.cast(self._out_bufs, POINTER(AudioBusBuffers)) if self._n_out else None
        self._in_ch = in_ch[self._main_in] if self._main_in is not None else 0
        self._out_ch = out_ch[self._main_out] if self._main_out is not None else 0
        self.channels = self._in_ch

    def _set_arrangements(self, w_in: list, w_out: list) -> int:
        ins_arr = (c_uint64 * max(1, len(w_in)))(*w_in)
        outs_arr = (c_uint64 * max(1, len(w_out)))(*w_out)
        set_fn = _method(self._processor, 3, c_int32, POINTER(c_uint64), c_int32, POINTER(c_uint64), c_int32)
        return set_fn(ins_arr, len(w_in), outs_arr, len(w_out))

    def _final_arrangement(self, direction: int, index: int, fallback: int) -> int:
        """Final speaker arrangement bitmask for bus `index`, or fallback from channel count."""
        value = c_uint64(0)
        read = _method(self._processor, 4, c_int32, c_int32, c_int32, POINTER(c_uint64))
        if _ok(read(direction, index, byref(value))) and value.value:
            return int(value.value)
        return vst3_abi.arrangement_for_channels(max(1, int(fallback)))

    def _arrangement_channels(self, direction: int, index: int, fallback: int) -> int:
        """Channels of bus `index` as the plugin arranged it (speaker_count), else fallback; at least 1."""
        value = c_uint64(0)
        read = _method(self._processor, 4, c_int32, c_int32, c_int32, POINTER(c_uint64))
        bits = vst3_abi.speaker_count(value.value) if _ok(read(direction, index, byref(value))) else 0
        if not bits:
            bits = int(fallback)
        return max(1, bits)

    # ---- lifecycle ----

    @staticmethod
    def _hard_failure(result: int) -> bool:
        """A result that means "no" rather than "not implemented": kNotImplemented is how several plugins (Vienna
        Ensemble) answer setProcessing and still work."""
        value = result & 0xFFFFFFFF
        return value not in (kResultOk, kNotImplemented)

    def _activate(self, rate: int, block: int) -> None:
        """canProcessSampleSize, setupProcessing, setActive(1), setProcessing(1), on the main thread. A plugin that
        can't do 32-bit float, or that refuses its setup or activation, is an error (Vst3Error) rather than a
        plugin that loads and plays nothing; setProcessing only fails on a hard error code."""
        processor = self._processor
        sample_res = _method(processor, 5, c_int32, c_int32)(kSample32) & 0xFFFFFFFF
        if sample_res == kResultFalse or self._hard_failure(sample_res):
            raise Vst3Error("the plugin can't process 32-bit float audio (canProcessSampleSize)")
        setup = ProcessSetup(processMode=kRealtime, symbolicSampleSize=kSample32, maxSamplesPerBlock=int(block),
                             sampleRate=float(rate))
        if self._hard_failure(_method(processor, 7, c_int32, POINTER(ProcessSetup))(byref(setup))):
            raise Vst3Error("the plugin refused its processing setup (setupProcessing)")
        if self._hard_failure(_method(self._component, 11, c_int32, c_ubyte)(1)):
            raise Vst3Error("the plugin refused to activate (setActive)")
        self._active = True
        result = _method(processor, 8, c_int32, c_ubyte)(1) & 0xFFFFFFFF
        if result not in (kResultOk, kResultFalse, kNotImplemented):
            self._try(lambda: _method(self._component, 11, c_int32, c_ubyte)(0))
            self._active = False
            raise Vst3Error("the plugin refused to start processing (setProcessing)")

    def _reactivate(self) -> None:
        """Deactivate and activate again (reset, rate change, bus rebuild) on a plugin that is already hosted: a
        failure is reported and leaves it inactive (silent) instead of unwinding into the caller."""
        self._deactivate()
        try:
            if getattr(self, "_renegotiate", False) and getattr(self, "_buses_ready", False):
                self._setup_buses()
            self._activate(self.sample_rate, self.block_size)
        except Vst3Error:
            self._note_error()

    def _deactivate(self) -> None:
        """setProcessing(0), then setActive(0), if active."""
        if self._active:
            try:
                _method(self._processor, 8, c_int32, c_ubyte)(0)
                _method(self._component, 11, c_int32, c_ubyte)(0)
            finally:
                self._active = False

    def _reconfigure(self, rate: int) -> None:
        """Reconfigure sample rate: inline on the main thread, non-blocking schedule otherwise."""
        rate = int(rate)
        is_main = getattr(self.main, "is_main", None)
        if is_main is not None and is_main():
            self._reconfigure_now(rate)
        else:
            self._schedule_rate(rate)

    def _schedule_rate(self, rate: int) -> None:
        """The render thread met another sample rate: reconfigure on the main thread without waiting for it. Until
        that is done, blocks come back silent (processing at the wrong rate would be worse)."""
        self._target_rate = int(rate)
        if self._rate_job:
            return
        self._rate_job = True

        def apply():
            try:
                while True:
                    target = getattr(self, "_target_rate", rate)
                    self._reconfigure_now(target)
                    if getattr(self, "_target_rate", target) == target or self._component is None:
                        break
            finally:
                self._rate_job = False

        self.main.post(apply)

    @contextlib.contextmanager
    def _bounded_lock(self, timeout: float = 0.5):
        """Main-thread callbacks must not block behind process() on the render thread: yields True when the lock
        was taken, False after ``timeout`` (the caller skips)."""
        got = self._lock.acquire(timeout=timeout)
        try:
            yield got
        finally:
            if got:
                self._lock.release()

    def _reconfigure_now(self, rate: int) -> None:
        with self._bounded_lock() as got:
            if not got:
                return  # render thread busy: skip rather than deadlock the main thread
            if self._component is None:
                return
            self.sample_rate = rate
            self._ctx.sampleRate = float(rate)
            self._renegotiate = True
            try:
                self._reactivate()
            finally:
                self._renegotiate = False

    def _on_restart(self, flags: int) -> None:
        """IComponentHandler::restartComponent (any thread). kIoChanged / kReloadComponent: the buses change, so the
        plugin is rebuilt on the main thread. kLatencyChanged: latency_samples reads the plugin live, the revision
        tells watchers. kParamValuesChanged / kParamTitlesChanged: VEXT keeps no parameter cache, the revision is
        bumped. kMidiCCAssignmentChanged: the IMidiMapping is asked again."""
        if flags & kLatencyChanged:
            self.latency_revision += 1
        if flags & (kParamValuesChanged | kParamTitlesChanged):
            self.params_revision += 1
        if flags & kMidiCCAssignmentChanged and self._controller:
            self.main.post(self._refresh_midi_map)
        if flags & (kIoChanged | kReloadComponent):
            self.main.post(self._rebuild)

    def _refresh_midi_map(self) -> None:
        with self._bounded_lock() as got:
            if got and self._controller:
                old, self._midi_map = self._midi_map, _query(self._controller, IID_IMidiMapping)
                self._try(lambda: _release(old))

    def _rebuild(self) -> None:
        with self._bounded_lock() as got:
            if not got:
                return
            if self._component is None or self._processor is None:
                return
            self._deactivate()
            try:
                self._setup_buses()
                self._activate(self.sample_rate, self.block_size)
            except Vst3Error:
                self._note_error()

    @property
    def latency_samples(self) -> int:
        """The plugin's reported latency in frames (clamped at 0); 0 when it reports nothing."""
        try:
            if self._processor is None:
                return 0
            return max(0, int(_method(self._processor, 6, c_int32)()))  # getLatencySamples
        except Exception:  # noqa: BLE001
            return 0

    @property
    def tail_samples(self) -> int:
        """IAudioProcessor::getTailSamples (0 none, 0xFFFFFFFF infinite is reported as 0 here: nothing to wait for)."""
        try:
            value = int(_method(self._processor, 10, c_uint32)()) & 0xFFFFFFFF
            return 0 if value == 0xFFFFFFFF else value
        except Exception:  # noqa: BLE001
            return 0

    # ---- audio ----

    def __call__(self, audio, sample_rate, reset: bool = False, midi=None):
        """`audio` ((channels, n) float32, or 1-D) in, (2, n) float32 out. Processes in chunks of at most block_size
        frames. `midi`: [(frame offset, bytes)] for this call. An analyzer (no output) returns its input."""
        import numpy as np

        audio = np.asarray(audio, dtype=np.float32)
        if audio.ndim == 1:
            audio = audio[None, :]
        self._audio_thread = win_editor.kernel32.GetCurrentThreadId()
        rate = int(sample_rate)
        n_total = audio.shape[1]
        out = np.zeros((2, n_total), dtype=np.float32)
        if rate != self.sample_rate or self._rate_job:
            self._schedule_rate(rate)
            return out
        if reset:
            self.reset()
        with self._lock:  # the bus layout (no_output) only changes under this lock (_rebuild)
            src = None
            if self.no_output:
                src = audio[:2] if audio.shape[0] >= 2 else np.repeat(audio[:1], 2, axis=0)
            for start in range(0, n_total, self.block_size):
                n = min(self.block_size, n_total - start)
                self._block(audio, out, src, start, n, midi)
        return out

    def take_midi_out(self) -> list[dict]:
        """Thread-safe drain of accumulated output events since the last call (bounded at MAX_MIDI_OUT)."""
        with self._midi_out_lock:
            if not self._midi_out:
                return []
            items = list(self._midi_out)
            self._midi_out.clear()
            return items

    def _collect_out_events(self) -> None:
        if self._event_out is None:
            return
        drain = getattr(self._out_events, "drain", None)
        if drain is None:
            return
        events = drain()
        if events:
            with self._midi_out_lock:
                self._midi_out.extend(events)

    def _collect_out_params(self) -> None:
        drain = getattr(self._out_params, "drain", None)
        if drain is not None:
            raw = drain()
            values = dict(raw) if isinstance(raw, list) else raw
        else:
            values = self._out_params.last_values()
        if not values:
            return
        should_post = False
        with self._pending_lock:
            self._pending_out.update(values)
            if self._controller is not None and not self._param_flush_pending and getattr(self.main, "post", None) is not None:
                self._param_flush_pending = True
                should_post = True
        if should_post:
            self.main.post(self._flush_output_params)

    def _flush_output_params(self) -> None:
        """Main thread: pushes the output values the render thread queued into the controller. It never waits behind
        process(): if the render lock stays busy for FLUSH_LOCK_WAIT, the flush stays pending (the flag stays set, so
        no second flush is posted) and retries on a MainThread timer, so the message loop keeps pumping and the
        editor keeps repainting. The values are never dropped: they wait in _pending_out until a flush runs."""
        with self._bounded_lock(timeout=self.FLUSH_LOCK_WAIT) as got:
            if not got:
                self._arm_flush_retry()
                return
            self._disarm_flush_retry()
            with self._pending_lock:  # uncontended here: the render thread cannot be inside _block while we hold _lock
                self._param_flush_pending = False
            if self._controller is not None:
                self._editor_idle()

    def _arm_flush_retry(self) -> None:
        add_timer = getattr(self.main, "add_timer", None)
        if add_timer is None:
            # No timer support (never the real MainThread): drop the pending mark, so the next output block posts a
            # flush. Re-posting from here would spin the message loop while the render lock is busy.
            with self._pending_lock:
                self._param_flush_pending = False
            return
        self._flush_retry_armed = True
        add_timer(self._FLUSH_TIMER_ID, self.FLUSH_RETRY_MS, self._on_flush_retry)

    def _disarm_flush_retry(self) -> None:
        if self._flush_retry_armed:
            self._flush_retry_armed = False
            self.main.remove_timer(self._FLUSH_TIMER_ID)

    def _on_flush_retry(self) -> None:
        self._disarm_flush_retry()
        self._flush_output_params()

    def _block(self, audio, out, src, start: int, n: int, midi) -> None:
        """One chunk of at most block_size frames: inputs, queued edits and MIDI in, process(), the output."""
        ok = False
        try:
            self._fill_inputs(audio[:, start:start + n], n)
            self._in_params.clear()
            for param_id, value in self._handler.take_edits():
                self._in_params.add(param_id, 0, value)
            self._events.clear()
            if midi and self._event_in is not None:
                self._midi_events(midi, start, n)
            self._sync_transport()
            ok = self._active and _ok(self._process(n))
            if ok:
                self._collect_out_events()
                self._collect_out_params()
                if not self.no_output:
                    self._take_output(out, start, n)
        except Exception:  # noqa: BLE001 - one bad block must not take the worker down
            self._note_error()
        if self.no_output:
            out[:, start:start + n] = src[:, start:start + n]  # analyzer routing: what's heard is the input
        self._advance_transport(n)

    def _fill_inputs(self, chunk, n: int) -> None:
        """The main input bus gets the chunk (mono: mean; stereo/surround: L/R in first two channels, rest silent).
        Every other input bus is silent."""
        for i, data in enumerate(self._in_data):
            if i == self._main_in:
                self._fill_main_input(data, chunk, n)
            else:
                data[:, :n] = 0.0

    @staticmethod
    def _fill_main_input(data, chunk, n: int) -> None:
        """Mono bus: the mean of the chunk. Stereo/surround: L/R into the first two channels, the rest silent."""
        if data.shape[0] == 1:
            data[0, :n] = chunk.mean(axis=0) if chunk.shape[0] else 0.0
            return
        data[:, :n] = 0.0
        if chunk.shape[0]:
            data[0, :n] = chunk[0]
            data[1, :n] = chunk[1] if chunk.shape[0] > 1 else chunk[0]

    def graph_get_state(self):
        import base64
        with self._lock:
            component = MemoryStream()
            comp_res = _method(self._component, 13, c_int32, c_void_p)(component.ptr)
            comp_ok = _ok(comp_res)
            if not comp_ok and (comp_res & 0xFFFFFFFF) not in (kNotImplemented, kResultFalse):
                raise RuntimeError("VST3 component state is unavailable")
            ctrl_bytes = None
            if self._controller:
                controller = MemoryStream()
                # Some plugins (e.g. SoundSpot Overtone) store state only on IEditController and return
                # kNotImplemented from IComponent::getState; a combined component returns kNotImplemented here.
                if _ok(_method(self._controller, 7, c_int32, c_void_p)(controller.ptr)):
                    ctrl_bytes = controller.getvalue()
            if not comp_ok and ctrl_bytes is None:
                raise RuntimeError("VST3 component state is unavailable")
            result = {"version": 1, "kind": "vst3", "complete": True}
            if comp_ok:
                result["component"] = base64.b64encode(component.getvalue()).decode("ascii")
            if ctrl_bytes is not None:
                result["controller"] = base64.b64encode(ctrl_bytes).decode("ascii")
            return result

    def graph_set_state(self, state):
        """Restores a state from graph_get_state ("vst3"), or one saved by the old pedalboard host ("raw_state",
        JUCE's blob: see juce_state.py)."""
        kind = state.get("version") == 1 and state.get("kind")
        if kind == "vst3":
            component, controller = self._decode_state(state, "component"), self._decode_state(state, "controller")
        elif kind == "raw_state":
            from app.hosting import juce_state

            component, controller = juce_state.parse_state(self._decode_state(state, "data"))
        else:
            raise ValueError("unsupported VST3 state")
        if component is None and (kind == "raw_state" or controller is None):
            raise ValueError("the saved VST3 state has no component part")
        with self._lock:
            self._apply_state(component, controller)
        return {"complete": bool(state.get("complete"))}

    @staticmethod
    def _decode_state(state, key):
        import base64

        if key not in state:
            return None
        data = base64.b64decode(state[key], validate=True)
        if len(data) > MAX_STATE_BYTES:
            raise ValueError("VST3 state is too large")
        return data

    def _apply_state(self, component: bytes | None, controller: bytes | None) -> None:
        """IComponent::setState, then IEditController::setComponentState with the same bytes, then
        IEditController::setState (the order JUCE and Steinberg's hosts use). Only the component refusing its
        state is an error: a controller that declines (a combined component answers kNotImplemented) is ignored."""
        if component is not None:
            stream = MemoryStream(component)
            if not _ok(_method(self._component, 12, c_int32, c_void_p)(stream.ptr)):
                raise RuntimeError("VST3 component refused its state")
            if self._controller:
                stream.rewind()
                _method(self._controller, 5, c_int32, c_void_p)(stream.ptr)
        if controller is not None and self._controller:
            own = MemoryStream(controller)  # kept referenced while the plugin reads it
            res = _method(self._controller, 6, c_int32, c_void_p)(own.ptr)
            if component is None and not _ok(res):
                raise RuntimeError("VST3 controller refused its state")

    def _process(self, n: int) -> int:
        """IAudioProcessor::process for `n` frames already in the input buffers; returns its tresult."""
        for i in range(self._n_in):
            self._in_bufs[i].silenceFlags = 0
        for i in range(self._n_out):
            self._out_bufs[i].silenceFlags = 0
        for data in self._out_data:
            data[:, :n] = 0.0
        self._out_params.clear()
        self._out_events.clear()
        pd = ProcessData()
        pd.processMode = kRealtime
        pd.symbolicSampleSize = kSample32
        pd.numSamples = n
        pd.numInputs = self._n_in
        pd.numOutputs = self._n_out
        pd.inputs = self._in_bufs_ptr
        pd.outputs = self._out_bufs_ptr
        pd.inputParameterChanges = self._in_params.ptr
        pd.outputParameterChanges = self._out_params.ptr
        pd.inputEvents = self._events.ptr if self._event_in is not None else None
        pd.outputEvents = self._out_events.ptr if self._event_out is not None else None
        pd.processContext = self._ctx_ptr
        return _method(self._processor, 9, c_int32, POINTER(ProcessData))(byref(pd))

    @staticmethod
    def _mix_surround(out, start: int, n: int, data, arr: int) -> None:
        """ITU surround downmix to stereo using speaker bit positions in `arr`."""
        ch = data.shape[0]
        coeff = data.dtype.type(_ITU_SURROUND_COEFF)
        c_idx = _speaker_index(arr, vst3_abi.kSpeakerC)
        if c_idx is not None and c_idx < ch:
            center = coeff * data[c_idx, :n]
            out[0, start:start + n] += center
            out[1, start:start + n] += center
        ls_idx = _speaker_index(arr, vst3_abi.kSpeakerLs)
        if ls_idx is not None and ls_idx < ch:
            out[0, start:start + n] += coeff * data[ls_idx, :n]
        rs_idx = _speaker_index(arr, vst3_abi.kSpeakerRs)
        if rs_idx is not None and rs_idx < ch:
            out[1, start:start + n] += coeff * data[rs_idx, :n]

    def _take_output(self, out, start: int, n: int) -> None:
        """Main output to stereo: mono duplicated, stereo copied, surround ITU-downmixed by speaker bit."""
        data = self._out_data[self._main_out]
        ch = data.shape[0]
        if ch == 1:
            out[:, start:start + n] = data[0:1, :n]
            return
        arr = self._out_arrs[self._main_out] if self._main_out < len(self._out_arrs) else 0
        l_idx = _speaker_index(arr, vst3_abi.kSpeakerL)
        r_idx = _speaker_index(arr, vst3_abi.kSpeakerR)
        if l_idx is None and r_idx is None:
            out[:, start:start + n] = data[:2, :n]
            return
        out[0, start:start + n] = data[l_idx, :n] if l_idx is not None and l_idx < ch else 0.0
        out[1, start:start + n] = data[r_idx, :n] if r_idx is not None and r_idx < ch else 0.0
        if ch > 2:
            self._mix_surround(out, start, n, data, arr)

    def _midi_events(self, midi, start: int, n: int) -> None:
        """MIDI into the event list and the parameter changes (spec 5.3.1). Offsets are relative to this chunk."""
        for offset, data in midi:
            if not start <= offset < start + n:
                continue
            rel = int(offset) - start
            raw = bytes(data)
            if not raw:
                continue
            ch, kind = raw[0] & 0x0F, raw[0] & 0xF0
            d1 = raw[1] if len(raw) > 1 else 0
            d2 = raw[2] if len(raw) > 2 else 0
            if kind in (0xB0, 0xD0, 0xE0):
                self._map_controller(kind, ch, d1, d2, rel)
                continue
            ev = _note_midi_event(kind, ch, d1, d2, rel)
            if ev is not None:
                self._events.add(ev)

    def _map_controller(self, kind: int, ch: int, d1: int, d2: int, rel: int) -> None:
        """CC, channel pressure and pitch bend, through IMidiMapping to the plugin's parameter id. No mapping: dropped."""
        if self._midi_map is None:
            return
        if kind == 0xB0:
            ctrl, value = d1, d2 / 127.0
        elif kind == 0xD0:
            ctrl, value = kAfterTouch, d1 / 127.0
        else:
            ctrl, value = kPitchBend, ((d2 << 7) | d1) / 16383.0
        param = c_uint32(0)
        assign = _method(self._midi_map, 3, c_int32, c_int32, c_int16, c_int16, POINTER(c_uint32))
        if _ok(assign(0, ch, ctrl, byref(param))):  # getMidiControllerAssignment(bus 0, channel, ctrl, &id)
            self._in_params.add(param.value, rel, value)

    def _sync_transport(self) -> None:
        """Snapshot transport state into ProcessContext for this block under a short lock."""
        with self._transport_lock:
            ctx = self._ctx
            ctx.sampleRate = float(self.sample_rate)
            ctx.tempo = self._tempo
            ctx.timeSigNumerator = self._time_sig_num
            ctx.timeSigDenominator = self._time_sig_den
            ctx.projectTimeSamples = self._project_samples
            ctx.continousTimeSamples = self._cont_samples
            ctx.systemTime = time.monotonic_ns()
            ctx.projectTimeMusic = ctx.projectTimeSamples / max(self.sample_rate, 1) * ctx.tempo / 60.0
            bar_beats = 4.0 * ctx.timeSigNumerator / max(1, ctx.timeSigDenominator)
            ctx.barPositionMusic = math.floor(ctx.projectTimeMusic / bar_beats) * bar_beats
            ctx.state = _CONTEXT_VALID_FLAGS | (kPlaying if self._playing else 0)

    def _advance_transport(self, n: int) -> None:
        with self._transport_lock:
            self._cont_samples += n
            if self._playing:
                self._project_samples += n

    def _note_error(self) -> None:
        """Counts a failed block; the first few are printed (a traceback per block would flood the log)."""
        self._errors += 1
        if self._errors <= 3:
            import traceback

            traceback.print_exc()

    @property
    def tempo(self) -> float:
        """The host tempo (BPM) the plugin sees."""
        return self._tempo

    def set_transport(self, bpm=None, playing=None, position=None) -> None:
        """Host time (tempo, play state, position in seconds), visible to the next block without a data race."""
        with self._transport_lock:
            if bpm is not None:
                self._tempo = float(bpm)
            if playing is not None:
                self._playing = bool(playing)
            if position is not None:
                self._project_samples = max(0, int(float(position) * self.sample_rate))

    def set_block_size(self, block: int) -> None:
        """Updates maxSamplesPerBlock (main thread) when the output buffer size changes."""
        target = max(1, min(int(block), self.MAX_BLOCK))
        if target == self.block_size:
            return

        def apply():
            with self._bounded_lock() as got:
                if not got or self._component is None:
                    return
                self.block_size = target
                self._reactivate()

        self.main.call(apply, timeout=10)

    def reset(self) -> None:
        """Clears tails and state: deactivate, then activate again (main thread)."""

        def apply():
            with self._bounded_lock() as got:
                if not got or self._component is None:
                    return  # busy rendering: state is fresh anyway
                self._reactivate()

        self.main.call(apply, timeout=10)

    # ---- teardown ----

    def close(self) -> None:
        """Stops, terminates and releases the plugin, on the main thread. Idempotent. The DLL is never unloaded."""
        if self._component is None:
            return
        self.main.call(self._close, timeout=10)

    @staticmethod
    def _try(fn) -> None:
        """Teardown is best effort: one failing call must not stop the rest."""
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass

    def _close(self) -> None:
        if self._component is None:
            return
        self._try(self._disarm_flush_retry)  # no retry may fire into a released controller
        with self._lock:  # main thread, waits at most for one render block (render never waits on main under _lock)
            self._try(self._deactivate)
            self._try(getattr(self, "_teardown_view", lambda: None))
            a, b = self._connections
            if a and b:
                self._try(lambda: _method(a, 4, c_int32, c_void_p)(b))  # disconnect
                self._try(lambda: _method(b, 4, c_int32, c_void_p)(a))
            self._try(lambda: _release(a))
            self._try(lambda: _release(b))
            self._connections = (None, None)
            controller, separate = self._controller, self._separate
            if controller is not None:
                self._try(lambda: _method(controller, 16, c_int32, c_void_p)(None))  # setComponentHandler(None)
            if controller is not None and separate:
                self._try(lambda: _method(controller, 4, c_int32)())  # terminate
                self._try(lambda: _release(controller))
            component, processor, midi = self._component, self._processor, self._midi_map
            self._try(lambda: _method(component, 4, c_int32)())  # terminate
            self._try(lambda: _release(processor))
            self._try(lambda: _release(midi))
            if controller is not None and not separate:
                self._try(lambda: _release(controller))
            self._try(lambda: _release(component))
            self._component = None
            self._processor = None
            self._midi_map = None
            self._controller = None
