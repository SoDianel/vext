"""End-to-end tests for app/hosting/vst3.py using fake ctypes COM vtable plugins."""
import ctypes
from ctypes import POINTER, c_double, c_float, c_int32, c_ubyte, c_uint32, c_uint64, c_void_p
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.hosting import vst3, vst3_abi  # noqa: E402
from app.hosting.vst3_abi import (  # noqa: E402
    Event,
    IID_FUnknown,
    IID_IAudioProcessor,
    IID_IComponent,
    IID_IConnectionPoint,
    IID_IEditController,
    IID_IEventList,
    IID_IParameterChanges,
    IID_IPluginFactory2,
    IID_IPluginFactory3,
    IID_IProcessContextRequirements,
    PClassInfo,
    PClassInfo2,
    ProcessContext,
    ProcessData,
    ProcessSetup,
    Vst3Error,
    kAudio,
    kBarPositionValid,
    kContTimeValid,
    kDefaultActive,
    kEvent,
    kInput,
    kInternalError,
    kInvalidArgument,
    kIoChanged,
    kLatencyChanged,
    kMain,
    kAux,
    kNoInterface,
    kNotImplemented,
    kNoteOffEvent,
    kNoteOnEvent,
    kOutput,
    kParamTitlesChanged,
    kParamValuesChanged,
    kPlaying,
    kProjectTimeMusicValid,
    kReloadComponent,
    kResultFalse,
    kResultOk,
    kSpeakerL,
    kSpeakerM,
    kSpeakerMono,
    kSpeakerR,
    kSpeakerStereo,
    kSystemTimeValid,
    kTempoValid,
    kTimeSigValid,
    _method,
)
from app.hosting.vst3_objects import ComObject  # noqa: E402


def _s32(code: int) -> int:
    return code - (1 << 32) if code >= 0x80000000 else code


def _cb(restype, argtypes, fn):
    return ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(fn)


class _VtableObj:
    """Minimal ctypes COM object with custom QueryInterface and vtable slots."""

    def __init__(self, methods, qi_fn=None):
        self._qi_fn = qi_fn
        base = [
            _cb(c_int32, (c_void_p, POINTER(c_void_p)), self._qi),
            _cb(c_uint32, (), lambda _t: 1),
            _cb(c_uint32, (), lambda _t: 1),
        ]
        self._cbs = base + methods
        self._vt = (c_void_p * len(self._cbs))(*[ctypes.cast(f, c_void_p) for f in self._cbs])
        self._obj = (c_void_p * 1)(ctypes.addressof(self._vt))
        self.ptr = ctypes.addressof(self._obj)

    def _qi(self, _t, iid, out):
        if self._qi_fn is not None:
            return self._qi_fn(iid, out)
        out[0] = None
        return _s32(kNoInterface)


class FakeMain:
    """Main-thread stub: call() raises AssertionError from non-main threads (detects deadlocks)."""

    def __init__(self):
        self.main_tid = threading.get_ident()
        self.posted = []

    def is_main(self) -> bool:
        return threading.get_ident() == self.main_tid

    def post(self, fn) -> None:
        self.posted.append(fn)

    def call(self, fn, timeout=None):
        if not self.is_main():
            raise AssertionError("render/worker thread must not wait on main.call()")
        return fn()

    def pump(self) -> int:
        ran = 0
        while self.posted:
            fn = self.posted.pop(0)
            fn()
            ran += 1
        return ran


class FakeComPlugin:
    """Configurable fake VST3 COM plugin (Factory + Component + Processor + optional Controller)."""

    CID = b"FakeVst3Plugin01"
    CTL_CID = b"FakeVst3Ctrl0001"

    def __init__(
        self,
        *,
        in_buses=None,
        out_buses=None,
        event_in=0,
        event_out=0,
        has_controller=True,
        separate_controller=False,
        subcats=b"Fx",
        context_needs=0,
        accept_arrangements=None,
        on_reject_arrangements=None,
        sample_size_res=kResultOk,
        setup_res=kResultOk,
        activate_bus_res=kResultOk,
        set_active_res=kResultOk,
        set_processing_res=kResultOk,
        process_fn=None,
        latency=0,
    ):
        self.in_buses = list(in_buses if in_buses is not None else [(2, kMain, kDefaultActive, "Main In")])
        self.out_buses = list(out_buses if out_buses is not None else [(2, kMain, kDefaultActive, "Main Out")])
        self.event_in = event_in
        self.event_out = event_out
        self.has_controller = has_controller
        self.separate_controller = separate_controller
        self.subcats = subcats
        self.context_needs = context_needs
        self.accept_arrangements = accept_arrangements
        self.on_reject_arrangements = on_reject_arrangements
        self.sample_size_res = sample_size_res
        self.setup_res = setup_res
        self.activate_bus_res = activate_bus_res
        self.set_active_res = set_active_res
        self.set_processing_res = set_processing_res
        self.process_fn = process_fn
        self.latency = latency

        self.calls = []
        self.active_buses = {}
        self.in_arrs = [vst3_abi.arrangement_for_channels(b[0]) for b in self.in_buses]
        self.out_arrs = [vst3_abi.arrangement_for_channels(b[0]) for b in self.out_buses]
        self.tried_arrangements = []
        self.set_param_calls = []
        self.handler_ptr = None
        self.last_setup = None
        self.last_pd_snapshot = None
        self.last_ctx = None
        self.last_in_buffers = []
        self.last_out_buffers = []

        self._build_com()

    def _build_com(self):
        self.req_obj = _VtableObj([
            _cb(c_uint32, (), lambda _t: self.context_needs),
        ], qi_fn=self._qi_req)

        self.conn_comp = _VtableObj([
            _cb(c_int32, (c_void_p,), lambda _t, other: self._record("comp.connect", other) or kResultOk),
            _cb(c_int32, (c_void_p,), lambda _t, other: self._record("comp.disconnect", other) or kResultOk),
            _cb(c_int32, (c_void_p,), lambda _t, _m: kResultOk),
        ], qi_fn=self._qi_conn_comp)

        self.conn_ctrl = _VtableObj([
            _cb(c_int32, (c_void_p,), lambda _t, other: self._record("ctrl.connect", other) or kResultOk),
            _cb(c_int32, (c_void_p,), lambda _t, other: self._record("ctrl.disconnect", other) or kResultOk),
            _cb(c_int32, (c_void_p,), lambda _t, _m: kResultOk),
        ], qi_fn=self._qi_conn_ctrl)

        self.processor = _VtableObj([
            _cb(c_int32, (POINTER(c_uint64), c_int32, POINTER(c_uint64), c_int32), self._set_bus_arrangements),
            _cb(c_int32, (c_int32, c_int32, POINTER(c_uint64)), self._get_bus_arrangement),
            _cb(c_int32, (c_int32,), self._can_process_sample_size),
            _cb(c_uint32, (), lambda _t: self.latency),
            _cb(c_int32, (POINTER(ProcessSetup),), self._setup_processing),
            _cb(c_int32, (c_ubyte,), self._set_processing),
            _cb(c_int32, (POINTER(ProcessData),), self._process),
            _cb(c_uint32, (), lambda _t: 0),
        ], qi_fn=self._qi_processor)

        self.controller = _VtableObj([
            _cb(c_int32, (c_void_p,), lambda _t, _h: self._record("ctrl.initialize") or kResultOk),
            _cb(c_int32, (), lambda _t: self._record("ctrl.terminate") or kResultOk),
            _cb(c_int32, (c_void_p,), lambda _t, _s: kResultOk),
            _cb(c_int32, (c_void_p,), self._ctrl_set_state),
            _cb(c_int32, (c_void_p,), self._ctrl_get_state),
            _cb(c_int32, (), lambda _t: 0),
            _cb(c_int32, (c_int32, c_void_p), lambda _t, _i, _p: _s32(kInvalidArgument)),
            _cb(c_int32, (c_uint32, c_double, c_void_p), lambda _t, _id, _v, _s: _s32(kNotImplemented)),
            _cb(c_int32, (c_uint32, c_void_p, c_void_p), lambda _t, _id, _s, _v: _s32(kNotImplemented)),
            _cb(c_double, (c_uint32, c_double), lambda _t, _id, v: v),
            _cb(c_double, (c_uint32, c_double), lambda _t, _id, v: v),
            _cb(c_double, (c_uint32,), lambda _t, _id: 0.0),
            _cb(c_int32, (c_uint32, c_double), self._set_param_normalized),
            _cb(c_int32, (c_void_p,), self._set_component_handler),
            _cb(c_void_p, (c_void_p,), lambda _t, _n: None),
        ], qi_fn=self._qi_controller)

        self.component = _VtableObj([
            _cb(c_int32, (c_void_p,), lambda _t, _h: self._record("comp.initialize") or kResultOk),
            _cb(c_int32, (), lambda _t: self._record("comp.terminate") or kResultOk),
            _cb(c_int32, (c_void_p,), self._get_controller_cid),
            _cb(c_int32, (c_int32,), lambda _t, mode: self._record("comp.setIoMode", mode) or kResultOk),
            _cb(c_int32, (c_int32, c_int32), self._get_bus_count),
            _cb(c_int32, (c_int32, c_int32, c_int32, c_void_p), self._get_bus_info),
            _cb(c_int32, (c_void_p, c_void_p), lambda _t, _a, _b: _s32(kNotImplemented)),
            _cb(c_int32, (c_int32, c_int32, c_int32, c_ubyte), self._activate_bus),
            _cb(c_int32, (c_ubyte,), self._set_active),
            _cb(c_int32, (c_void_p,), lambda _t, _s: kResultOk),
            _cb(c_int32, (c_void_p,), self._comp_get_state),
        ], qi_fn=self._qi_component)

        self.factory = _VtableObj([
            _cb(c_int32, (c_void_p,), lambda _t, _i: _s32(kNotImplemented)),
            _cb(c_int32, (), lambda _t: 1),
            _cb(c_int32, (c_int32, POINTER(PClassInfo)), self._get_class_info),
            _cb(c_int32, (c_void_p, c_void_p, POINTER(c_void_p)), self._create_instance),
            _cb(c_int32, (c_int32, POINTER(PClassInfo2)), self._get_class_info2),
            _cb(c_int32, (c_int32, c_void_p), lambda _t, _i, _u: _s32(kNotImplemented)),
            _cb(c_int32, (c_void_p,), lambda _t, _h: kResultOk),
        ], qi_fn=self._qi_factory)

    def _record(self, name, *args):
        self.calls.append((name, *args))

    def _comp_get_state(self, _t, stream_p):
        fn = getattr(self, "comp_get_state_fn", None)
        return fn(stream_p) if fn is not None else kResultOk

    def _ctrl_get_state(self, _t, stream_p):
        fn = getattr(self, "ctrl_get_state_fn", None)
        return fn(stream_p) if fn is not None else _s32(kNotImplemented)

    def _ctrl_set_state(self, _t, stream_p):
        fn = getattr(self, "ctrl_set_state_fn", None)
        return fn(stream_p) if fn is not None else _s32(kNotImplemented)

    def _qi_match(self, iid, table, out):
        if not iid:
            out[0] = None
            return _s32(kNoInterface)
        key = bytes(ctypes.string_at(iid, 16))
        target = table.get(key)
        if target is not None:
            out[0] = target
            return kResultOk
        out[0] = None
        return _s32(kNoInterface)

    def _qi_factory(self, iid, out):
        return self._qi_match(iid, {
            IID_FUnknown: self.factory.ptr,
            IID_IPluginFactory2: self.factory.ptr,
            IID_IPluginFactory3: self.factory.ptr,
        }, out)

    def _qi_component(self, iid, out):
        table = {
            IID_FUnknown: self.component.ptr,
            IID_IComponent: self.component.ptr,
            IID_IAudioProcessor: self.processor.ptr,
        }
        if self.separate_controller:
            table[IID_IConnectionPoint] = self.conn_comp.ptr
        elif self.has_controller:
            table[IID_IEditController] = self.controller.ptr
        if self.context_needs:
            table[IID_IProcessContextRequirements] = self.req_obj.ptr
        return self._qi_match(iid, table, out)

    def _qi_processor(self, iid, out):
        table = {IID_FUnknown: self.processor.ptr, IID_IAudioProcessor: self.processor.ptr}
        if self.context_needs:
            table[IID_IProcessContextRequirements] = self.req_obj.ptr
        return self._qi_match(iid, table, out)

    def _qi_controller(self, iid, out):
        table = {IID_FUnknown: self.controller.ptr, IID_IEditController: self.controller.ptr}
        if self.separate_controller:
            table[IID_IConnectionPoint] = self.conn_ctrl.ptr
        return self._qi_match(iid, table, out)

    def _qi_conn_comp(self, iid, out):
        return self._qi_match(iid, {IID_FUnknown: self.conn_comp.ptr, IID_IConnectionPoint: self.conn_comp.ptr}, out)

    def _qi_conn_ctrl(self, iid, out):
        return self._qi_match(iid, {IID_FUnknown: self.conn_ctrl.ptr, IID_IConnectionPoint: self.conn_ctrl.ptr}, out)

    def _qi_req(self, iid, out):
        return self._qi_match(iid, {
            IID_FUnknown: self.req_obj.ptr,
            IID_IProcessContextRequirements: self.req_obj.ptr,
        }, out)

    def _get_class_info(self, _t, idx, out):
        if idx != 0:
            return _s32(kInvalidArgument)
        out[0].cid[:] = self.CID
        out[0].category = vst3.AUDIO_CLASS
        out[0].name = b"FakePlugin"
        return kResultOk

    def _get_class_info2(self, _t, idx, out):
        if idx != 0:
            return _s32(kInvalidArgument)
        out[0].cid[:] = self.CID
        out[0].category = vst3.AUDIO_CLASS
        out[0].name = b"FakePlugin"
        out[0].subCategories = self.subcats
        out[0].vendor = b"FakeVendor"
        return kResultOk

    def _create_instance(self, _t, cid_p, iid_p, out):
        cid = bytes(ctypes.string_at(cid_p, 16))
        if cid == self.CID:
            return self._qi_component(iid_p, out)
        if cid == self.CTL_CID and self.separate_controller and self.has_controller:
            return self._qi_controller(iid_p, out)
        out[0] = None
        return _s32(kNoInterface)

    def _get_controller_cid(self, _t, out):
        if self.has_controller and self.separate_controller:
            ctypes.memmove(out, self.CTL_CID, 16)
            return kResultOk
        ctypes.memset(out, 0, 16)
        return _s32(kNotImplemented)

    def _get_bus_count(self, _t, media, direction):
        if media == kAudio:
            return len(self.in_buses) if direction == kInput else len(self.out_buses)
        return self.event_in if direction == kInput else self.event_out

    def _get_bus_info(self, _t, media, direction, idx, info_p):
        if media != kAudio:
            return _s32(kInvalidArgument)
        buses = self.in_buses if direction == kInput else self.out_buses
        if idx < 0 or idx >= len(buses):
            return _s32(kInvalidArgument)
        ch, btype, flags, name = buses[idx]
        info = vst3.BusInfo.from_address(info_p)
        info.mediaType = kAudio
        info.direction = direction
        info.channelCount = ch
        info.busType = btype
        info.flags = flags
        info.name = name
        return kResultOk

    def _set_bus_arrangements(self, _t, ins_p, num_ins, outs_p, num_outs):
        ins = [ins_p[i] for i in range(num_ins)]
        outs = [outs_p[i] for i in range(num_outs)]
        self.tried_arrangements.append((ins, outs))
        self.calls.append(("setBusArrangements", ins, outs))
        if self.accept_arrangements is None or self.accept_arrangements(ins, outs):
            self.in_arrs = list(ins)
            self.out_arrs = list(outs)
            return kResultOk
        if self.on_reject_arrangements is not None:
            self.on_reject_arrangements(self, ins, outs)
        return kResultFalse

    def _get_bus_arrangement(self, _t, direction, idx, out_p):
        arrs = self.in_arrs if direction == kInput else self.out_arrs
        if idx < 0 or idx >= len(arrs):
            return _s32(kInvalidArgument)
        out_p[0] = arrs[idx]
        return kResultOk

    def _can_process_sample_size(self, _t, size):
        self.calls.append(("canProcessSampleSize", size))
        return _s32(self.sample_size_res)

    def _setup_processing(self, _t, setup_p):
        setup = setup_p[0]
        self.last_setup = (setup.processMode, setup.symbolicSampleSize, setup.maxSamplesPerBlock, setup.sampleRate)
        self.calls.append(("setupProcessing", setup.sampleRate, setup.maxSamplesPerBlock))
        return _s32(self.setup_res)

    def _activate_bus(self, _t, media, direction, idx, state):
        self.active_buses[(media, direction, idx)] = bool(state)
        self.calls.append(("activateBus", media, direction, idx, bool(state)))
        return _s32(self.activate_bus_res)

    def _set_active(self, _t, state):
        self.calls.append(("setActive", bool(state)))
        return _s32(self.set_active_res)

    def _set_processing(self, _t, state):
        self.calls.append(("setProcessing", bool(state)))
        return _s32(self.set_processing_res)

    def _set_param_normalized(self, _t, param_id, value):
        self.set_param_calls.append((threading.get_ident(), int(param_id), float(value)))
        return kResultOk

    def _set_component_handler(self, _t, handler_p):
        self.handler_ptr = handler_p
        self.calls.append(("setComponentHandler", bool(handler_p)))
        return kResultOk

    def _process(self, _t, pd_p):
        pd = pd_p[0]
        n = pd.numSamples
        self.last_pd_snapshot = {
            "numSamples": n,
            "numInputs": pd.numInputs,
            "numOutputs": pd.numOutputs,
            "inputs_null": not bool(pd.inputs),
            "outputs_null": not bool(pd.outputs),
            "outputParameterChanges": pd.outputParameterChanges,
            "outputEvents": pd.outputEvents,
        }
        if pd.processContext:
            c = pd.processContext[0]
            self.last_ctx = {
                "state": c.state,
                "sampleRate": c.sampleRate,
                "projectTimeSamples": c.projectTimeSamples,
                "systemTime": c.systemTime,
                "continousTimeSamples": c.continousTimeSamples,
                "projectTimeMusic": c.projectTimeMusic,
                "barPositionMusic": c.barPositionMusic,
                "tempo": c.tempo,
                "timeSigNumerator": c.timeSigNumerator,
                "timeSigDenominator": c.timeSigDenominator,
            }
        self.last_in_buffers = []
        for b in range(pd.numInputs):
            bus = pd.inputs[b]
            ch_arr = [np.ctypeslib.as_array(bus.channelBuffers32[c], shape=(n,)).copy() for c in range(bus.numChannels)]
            self.last_in_buffers.append(ch_arr)
        self.last_out_buffers = []
        for b in range(pd.numOutputs):
            bus = pd.outputs[b]
            ch_arr = [np.ctypeslib.as_array(bus.channelBuffers32[c], shape=(n,)) for c in range(bus.numChannels)]
            self.last_out_buffers.append(ch_arr)
        if self.process_fn is not None:
            return self.process_fn(self, pd, n)
        return kResultOk


def _host_fake(monkeypatch, fake: FakeComPlugin, rate=48000, block=256, main=None):
    vst3_abi._METHODS.clear()
    monkeypatch.setattr(vst3, "open_module", lambda _p: (object(), fake.factory.ptr))
    main = main if main is not None else FakeMain()
    return vst3.Vst3Plugin("fake.vst3", main, rate, block), main


@pytest.fixture(autouse=True)
def _clear_vst3_method_cache():
    """FakeComPlugin allocates heap vtables that may be reused across tests; clear the vtable-address cache."""
    vst3_abi._METHODS.clear()
    yield
    vst3_abi._METHODS.clear()


# ---------- 1 & 2. Audio never lost, no-controller, mono/stereo/surround/sidechain/multi-out ----------

def test_mono_negotiation_and_no_controller_processing(monkeypatch):
    def process_mono(fake, pd, n):
        # Verify mono sum arrived, and output 0.5 * input on the mono output bus.
        fake.last_out_buffers[0][0][:] = fake.last_in_buffers[0][0] * 0.5
        return kResultOk

    fake = FakeComPlugin(
        in_buses=[(1, kMain, kDefaultActive, "Mono In")],
        out_buses=[(1, kMain, kDefaultActive, "Mono Out")],
        has_controller=False,
        accept_arrangements=lambda ins, outs: ins == [kSpeakerMono] and outs == [kSpeakerMono],
        process_fn=process_mono,
    )
    plugin, _ = _host_fake(monkeypatch, fake)
    assert plugin._controller is None and not plugin.has_editor
    assert plugin._handler is not None
    assert fake.tried_arrangements == [([kSpeakerStereo], [kSpeakerStereo]), ([kSpeakerMono], [kSpeakerMono])]
    assert plugin._in_ch == 1 and plugin._out_ch == 1

    audio = np.vstack([np.full(64, 0.2, np.float32), np.full(64, 0.6, np.float32)])
    out = plugin(audio, 48000)
    assert out.shape == (2, 64)
    # Mono sum = 0.4, half = 0.2 duplicated to L and R.
    assert np.allclose(out[0], 0.2, atol=1e-6)
    assert np.allclose(out[1], 0.2, atol=1e-6)


def test_51_surround_downmix_itu_and_speaker_bit_positions(monkeypatch):
    sp51 = vst3_abi.SPEAKER_51
    # 5.1 layout: L(0), R(1), C(2), Lfe(3), Ls(4), Rs(5)
    def process_51(fake, pd, n):
        bus_out = fake.last_out_buffers[0]
        bus_out[0][:] = 0.1   # L
        bus_out[1][:] = 0.2   # R
        bus_out[2][:] = 0.4   # C
        bus_out[3][:] = 99.0  # LFE (must be dropped)
        bus_out[4][:] = 0.6   # Ls
        bus_out[5][:] = 0.8   # Rs
        return kResultOk

    fake = FakeComPlugin(
        in_buses=[(6, kMain, kDefaultActive, "5.1 In")],
        out_buses=[(6, kMain, kDefaultActive, "5.1 Out")],
        accept_arrangements=lambda ins, outs: ins == [sp51] and outs == [sp51],
        process_fn=process_51,
    )
    plugin, _ = _host_fake(monkeypatch, fake)
    audio = np.vstack([np.full(32, 0.3, np.float32), np.full(32, -0.3, np.float32)])
    out = plugin(audio, 48000)

    # Surround input gets L/R in first two channels, rest silent.
    assert np.allclose(fake.last_in_buffers[0][0], 0.3)
    assert np.allclose(fake.last_in_buffers[0][1], -0.3)
    for ch in range(2, 6):
        assert np.allclose(fake.last_in_buffers[0][ch], 0.0)

    coeff = 0.70710678
    assert np.allclose(out[0], 0.1 + coeff * 0.4 + coeff * 0.6, atol=1e-5)
    assert np.allclose(out[1], 0.2 + coeff * 0.4 + coeff * 0.8, atol=1e-5)

    # Quad (L | R | Ls | Rs): Ls is bit 4 at channel index 2, Rs is bit 5 at channel index 3.
    quad = kSpeakerL | kSpeakerR | vst3_abi.kSpeakerLs | vst3_abi.kSpeakerRs

    def process_quad(fake_q, pd, n):
        bus_out = fake_q.last_out_buffers[0]
        bus_out[0][:] = 0.1
        bus_out[1][:] = 0.2
        bus_out[2][:] = 0.5  # Ls
        bus_out[3][:] = 0.7  # Rs
        return kResultOk

    fake_q = FakeComPlugin(
        in_buses=[(2, kMain, kDefaultActive, "In")],
        out_buses=[(4, kMain, kDefaultActive, "Quad")],
        accept_arrangements=lambda ins, outs: False,
        on_reject_arrangements=lambda f, _i, _o: setattr(f, "out_arrs", [quad]) or setattr(f, "in_arrs", [kSpeakerStereo]),
        process_fn=process_quad,
    )
    # Accept on re-submit of quad:
    fake_q.accept_arrangements = lambda ins, outs: outs == [quad]
    plugin_q, _ = _host_fake(monkeypatch, fake_q)
    out_q = plugin_q(audio, 48000)
    assert np.allclose(out_q[0], 0.1 + coeff * 0.5, atol=1e-5)
    assert np.allclose(out_q[1], 0.2 + coeff * 0.7, atol=1e-5)


def test_sidechain_kdefaultactive_vs_inactive_and_names(monkeypatch):
    fake = FakeComPlugin(
        in_buses=[
            (2, kMain, kDefaultActive, "Main"),
            (1, kAux, kDefaultActive, "Sidechain"),
            (2, kAux, 0, "Disabled Aux"),
        ],
        out_buses=[(2, kMain, kDefaultActive, "Out")],
        accept_arrangements=lambda ins, outs: ins == [kSpeakerStereo, kSpeakerMono, kSpeakerStereo],
    )
    plugin, _ = _host_fake(monkeypatch, fake)
    assert plugin.sidechain_inputs == ["Sidechain", "Disabled Aux"]
    assert fake.active_buses[(kAudio, kInput, 0)] is True
    assert fake.active_buses[(kAudio, kInput, 1)] is True
    assert fake.active_buses[(kAudio, kInput, 2)] is False

    audio = np.ones((2, 32), np.float32) * 0.5
    plugin(audio, 48000)
    assert len(fake.last_in_buffers) == 3
    assert len(fake.last_in_buffers[1]) == 1 and np.allclose(fake.last_in_buffers[1][0], 0.0)
    assert len(fake.last_in_buffers[2]) == 2 and np.allclose(fake.last_in_buffers[2][0], 0.0)


def test_instrument_no_audio_in_and_multi_out(monkeypatch):
    def process_inst(fake, pd, n):
        fake.last_out_buffers[0][0][:] = 0.25
        fake.last_out_buffers[0][1][:] = -0.25
        fake.last_out_buffers[1][0][:] = 0.9  # aux out 1 active, not listened to
        return kResultOk

    fake = FakeComPlugin(
        in_buses=[],
        out_buses=[
            (2, kMain, kDefaultActive, "Main Out"),
            (2, kAux, kDefaultActive, "Aux Out 1"),
            (4, kAux, 0, "Aux Out 2"),
        ],
        event_in=1,
        event_out=0,
        subcats=b"Instrument|Synth",
        accept_arrangements=lambda ins, outs: outs == [kSpeakerStereo, kSpeakerStereo, vst3_abi.arrangement_for_channels(4)],
        process_fn=process_inst,
    )
    plugin, _ = _host_fake(monkeypatch, fake)
    assert plugin.is_instrument is True
    assert fake.active_buses[(kAudio, kOutput, 0)] is True
    assert fake.active_buses[(kAudio, kOutput, 1)] is True
    assert fake.active_buses[(kAudio, kOutput, 2)] is False

    out = plugin(np.zeros((2, 32), np.float32), 48000)
    assert fake.last_pd_snapshot["numInputs"] == 0 and fake.last_pd_snapshot["inputs_null"] is True
    assert len(fake.last_out_buffers[0]) == 2
    assert len(fake.last_out_buffers[1]) == 2
    assert len(fake.last_out_buffers[2]) == 4
    assert np.allclose(out[0], 0.25) and np.allclose(out[1], -0.25)


def test_refusal_reads_getBusArrangement_and_resubmits(monkeypatch):
    custom_50 = kSpeakerL | kSpeakerR | vst3_abi.kSpeakerC | vst3_abi.kSpeakerLs | vst3_abi.kSpeakerRs

    def reject(fake, _ins, _outs):
        fake.in_arrs = [kSpeakerStereo]
        fake.out_arrs = [custom_50]

    fake = FakeComPlugin(
        in_buses=[(2, kMain, kDefaultActive, "In")],
        out_buses=[(5, kMain, kDefaultActive, "5.0 Out")],
        accept_arrangements=lambda ins, outs: ins == [kSpeakerStereo] and outs == [custom_50],
        on_reject_arrangements=reject,
    )
    plugin, _ = _host_fake(monkeypatch, fake)
    assert len(fake.tried_arrangements) == 3
    assert fake.tried_arrangements[-1] == ([kSpeakerStereo], [custom_50])
    assert plugin._out_ch == 5


# ---------- 3. Setup errors & reverse shutdown ----------

def test_setup_errors_optional_results_and_reverse_close(monkeypatch):
    # setActive failure raises and leaves inactive; reverse close disconnects before terminate.
    fake_bad_active = FakeComPlugin(separate_controller=True, set_active_res=kInternalError)
    with pytest.raises(Vst3Error, match="setActive"):
        _host_fake(monkeypatch, fake_bad_active)
    names = [c[0] for c in fake_bad_active.calls]
    assert "comp.disconnect" in names and "comp.terminate" in names
    assert names.index("comp.disconnect") < names.index("comp.terminate")
    assert names.index("ctrl.terminate") < names.index("comp.terminate")

    # activateBus hard failure raises; kNotImplemented/kResultFalse are OK.
    fake_bad_bus = FakeComPlugin(activate_bus_res=kInvalidArgument)
    with pytest.raises(Vst3Error, match="activateBus"):
        _host_fake(monkeypatch, fake_bad_bus)

    for ok_code in (kResultFalse, kNotImplemented):
        fake_opt_bus = FakeComPlugin(activate_bus_res=ok_code)
        p_opt, _ = _host_fake(monkeypatch, fake_opt_bus)
        assert p_opt._active is True

    # setProcessing kNotImplemented accepted; kInvalidArgument fails and calls setActive(0).
    fake_notimpl = FakeComPlugin(set_processing_res=kNotImplemented)
    p_ni, _ = _host_fake(monkeypatch, fake_notimpl)
    assert p_ni._active is True

    fake_bad_proc = FakeComPlugin(set_processing_res=kInvalidArgument)
    with pytest.raises(Vst3Error, match="setProcessing"):
        _host_fake(monkeypatch, fake_bad_proc)
    assert ("setActive", False) in fake_bad_proc.calls

    # _close() calls _teardown_view() before terminating controller/component.
    fake_close = FakeComPlugin(separate_controller=True)
    p_close, _ = _host_fake(monkeypatch, fake_close)
    p_close._teardown_view = lambda: fake_close.calls.append(("teardown_view",))
    p_close.close()
    close_names = [c[0] for c in fake_close.calls]
    assert "teardown_view" in close_names
    assert close_names.index("teardown_view") < close_names.index("ctrl.terminate")
    assert close_names.index("teardown_view") < close_names.index("comp.terminate")

    # canProcessSampleSize kResultFalse raises.
    fake_no32 = FakeComPlugin(sample_size_res=kResultFalse)
    with pytest.raises(Vst3Error, match="32-bit"):
        _host_fake(monkeypatch, fake_no32)


# ---------- 4. MIDI output & output ParameterChanges ----------

def test_output_events_and_output_params_sync(monkeypatch):
    state = {"emit": 2, "overflow": False, "param": True}

    def process_events(fake, pd, n):
        if pd.outputEvents:
            add_ev = _method(pd.outputEvents, 5, c_int32, POINTER(Event))
            for i in range(state["emit"]):
                ev = Event()
                ev.sampleOffset = i
                ev.type = kNoteOnEvent if i % 2 == 0 else kNoteOffEvent
                ev.u.noteOn.channel = 1
                ev.u.noteOn.pitch = 60 + (i % 12)
                ev.u.noteOn.velocity = 1.0
                res = add_ev(ctypes.byref(ev)) & 0xFFFFFFFF
                if res == kResultFalse:
                    state["overflow"] = True
        if state["param"] and pd.outputParameterChanges:
            idx_out = c_int32(0)
            pid = c_uint32(77)
            q_ptr = _method(pd.outputParameterChanges, 5, c_void_p, POINTER(c_uint32), POINTER(c_int32))(
                ctypes.byref(pid), ctypes.byref(idx_out)
            )
            if q_ptr:
                pt_idx = c_int32(0)
                _method(q_ptr, 6, c_int32, c_int32, c_double, POINTER(c_int32))(0, 0.75, ctypes.byref(pt_idx))
        return kResultOk

    fake = FakeComPlugin(event_out=1, process_fn=process_events)
    plugin, main = _host_fake(monkeypatch, fake)
    assert plugin.midi_out_capable is True

    # Run block on a worker thread so we verify controller sync NEVER happens on audio thread.
    audio = np.zeros((2, 32), np.float32)
    audio_tid = []

    def run_audio():
        audio_tid.append(threading.get_ident())
        plugin(audio, 48000)

    t = threading.Thread(target=run_audio)
    t.start()
    t.join()

    assert fake.set_param_calls == []  # never called on audio thread
    assert main.pump() >= 1
    assert fake.set_param_calls == [(main.main_tid, 77, 0.75)]
    assert fake.set_param_calls[0][0] != audio_tid[0]

    drained = plugin.take_midi_out()
    assert len(drained) == 2 and drained[0]["type"] == "note_on" and drained[0]["midi"] == bytes([0x91, 60, 127])
    assert drained[1]["type"] == "note_off"
    assert plugin.take_midi_out() == []

    # Overflow single block EventList (capacity 512) -> returns kResultFalse, never crashes.
    state["param"] = False
    state["emit"] = 600
    plugin(audio, 48000)
    assert state["overflow"] is True
    assert len(plugin.take_midi_out()) == 512

    # Cumulative take_midi_out bounded at 4096 (drops oldest).
    state["emit"] = 500
    for _ in range(10):  # 5000 events total
        plugin(audio, 48000)
    bounded = plugin.take_midi_out()
    assert len(bounded) == vst3.MAX_MIDI_OUT == 4096


# ---------- 5. ProcessContext & set_transport ----------

def test_process_context_fields_flags_and_transport_visibility(monkeypatch):
    # Request tempo, timeSig, projectTimeMusic, barPositionMusic, contTime, systemTime, transportState
    needs = (1 << 0) | (1 << 1) | (1 << 2) | (1 << 3) | (1 << 6) | (1 << 7) | (1 << 10)
    fake = FakeComPlugin(context_needs=needs)
    plugin, _ = _host_fake(monkeypatch, fake, rate=48000, block=64)
    assert plugin.context_needs == needs

    # Stopped block: continousTimeSamples advances, projectTimeSamples stays 0, kPlaying off.
    plugin(np.zeros((2, 64), np.float32), 48000)
    c1 = fake.last_ctx
    assert c1["sampleRate"] == 48000.0
    assert (c1["state"] & (kTempoValid | kTimeSigValid | kProjectTimeMusicValid
                           | kBarPositionValid | kContTimeValid | kSystemTimeValid)) != 0
    assert not (c1["state"] & kPlaying)
    assert c1["continousTimeSamples"] == 0 and c1["projectTimeSamples"] == 0 and c1["systemTime"] > 0

    plugin(np.zeros((2, 64), np.float32), 48000)
    c2 = fake.last_ctx
    assert c2["continousTimeSamples"] == 64 and c2["projectTimeSamples"] == 0

    # Update transport from another thread -> visible to next block immediately.
    done = threading.Event()
    threading.Thread(target=lambda: (plugin.set_transport(bpm=120.0, playing=True, position=1.0), done.set())).start()
    done.wait(timeout=2)

    plugin(np.zeros((2, 64), np.float32), 48000)
    c3 = fake.last_ctx
    assert c3["state"] & kPlaying
    assert c3["tempo"] == 120.0
    assert c3["projectTimeSamples"] == 48000
    assert c3["continousTimeSamples"] == 128
    assert c3["projectTimeMusic"] == pytest.approx(2.0)  # 1s at 120 BPM = 2 beats
    assert c3["barPositionMusic"] == pytest.approx(0.0)

    plugin(np.zeros((2, 64), np.float32), 48000)
    c4 = fake.last_ctx
    assert c4["projectTimeSamples"] == 48064
    assert c4["continousTimeSamples"] == 192


# ---------- 6. Non-blocking reconfigure ----------

def test_nonblocking_reconfigure_outputs_silence_and_runs_spec_sequence(monkeypatch):
    def process_tone(fake, pd, n):
        fake.last_out_buffers[0][0][:] = 0.5
        fake.last_out_buffers[0][1][:] = 0.5
        return kResultOk

    fake = FakeComPlugin(process_fn=process_tone)
    main = FakeMain()
    plugin, _ = _host_fake(monkeypatch, fake, rate=48000, block=128, main=main)
    audio = np.zeros((2, 64), np.float32)

    assert np.allclose(plugin(audio, 48000), 0.5)
    fake.calls.clear()

    # Player's pre-start _reconfigure from render-ahead thread must NOT block on main.call().
    err = []

    def render_thread():
        try:
            plugin._reconfigure(44100)
            # While reconfigure is pending, render path returns silence without calling process().
            silent = plugin(audio, 44100)
            assert not silent.any()
        except BaseException as exc:  # noqa: BLE001
            err.append(exc)

    t = threading.Thread(target=render_thread)
    t.start()
    t.join(timeout=2)
    assert not err
    assert plugin._rate_job is True
    assert len(main.posted) == 1

    # Pump on main thread: must run setProcessing(0), setActive(0), negotiate, setupProcessing, setActive(1), setProcessing(1).
    main.pump()
    assert not plugin._rate_job
    assert plugin.sample_rate == 44100
    assert fake.last_setup[3] == 44100.0
    seq = [c for c in fake.calls if c[0] in ("setProcessing", "setActive", "setBusArrangements", "setupProcessing")]
    assert seq == [
        ("setProcessing", False),
        ("setActive", False),
        ("setBusArrangements", [kSpeakerStereo], [kSpeakerStereo]),
        ("setupProcessing", 44100.0, 128),
        ("setActive", True),
        ("setProcessing", True),
    ]

    # Now audible output resumes at the new sample rate.
    assert np.allclose(plugin(audio, 44100), 0.5)


# ---------- 7. restartComponent flags ----------

def test_restart_component_latency_io_and_params(monkeypatch):
    fake = FakeComPlugin(latency=64)
    main = FakeMain()
    plugin, _ = _host_fake(monkeypatch, fake, main=main)
    assert plugin.latency_samples == 64

    # Trigger restartComponent via the plugin's IComponentHandler pointer.
    restart = _method(plugin._handler.ptr, 6, c_int32, c_int32)
    fake.latency = 256
    assert restart(kLatencyChanged) == kResultOk
    assert plugin.latency_revision == 1
    assert plugin.latency_samples == 256

    assert restart(kParamValuesChanged | kParamTitlesChanged) == kResultOk
    assert plugin.params_revision == 1

    fake.calls.clear()
    assert restart(kIoChanged) == kResultOk
    assert fake.calls == []  # never restarted inside the callback
    assert len(main.posted) == 1
    main.pump()
    seq = [c[0] for c in fake.calls if c[0] in ("setProcessing", "setActive", "setBusArrangements", "setupProcessing")]
    assert seq == ["setProcessing", "setActive", "setBusArrangements", "setupProcessing", "setActive", "setProcessing"]


# ---------- 8. Controller-only state & pure-MIDI plugins ----------

def test_controller_only_state_roundtrip(monkeypatch):
    stored = {"blob": b"overtone-ctrl-state", "restored": None}
    fake = FakeComPlugin(separate_controller=True)

    def comp_get(_stream_p):
        return _s32(kNotImplemented)

    def ctrl_get(stream_p):
        buf = ctypes.create_string_buffer(stored["blob"], len(stored["blob"]))
        written = c_int32(0)
        _method(stream_p, 4, c_int32, c_void_p, c_int32, POINTER(c_int32))(
            ctypes.addressof(buf), len(stored["blob"]), ctypes.byref(written)
        )
        return kResultOk

    def ctrl_set(stream_p):
        buf = ctypes.create_string_buffer(64)
        nread = c_int32(0)
        _method(stream_p, 3, c_int32, c_void_p, c_int32, POINTER(c_int32))(
            ctypes.addressof(buf), 64, ctypes.byref(nread)
        )
        stored["restored"] = buf.raw[: nread.value]
        return kResultOk

    fake.comp_get_state_fn = comp_get
    fake.ctrl_get_state_fn = ctrl_get
    fake.ctrl_set_state_fn = ctrl_set
    plugin, _ = _host_fake(monkeypatch, fake)

    state = plugin.graph_get_state()
    assert "component" not in state and "controller" in state and state["complete"] is True
    assert plugin.graph_set_state(state) == {"complete": True}
    assert stored["restored"] == stored["blob"]


def test_pure_midi_plugin_zero_audio_buses(monkeypatch):
    def process_arp(fake, pd, n):
        if pd.outputEvents:
            ev = Event()
            ev.sampleOffset = 0
            ev.type = kNoteOnEvent
            ev.u.noteOn.channel = 0
            ev.u.noteOn.pitch = 64
            ev.u.noteOn.velocity = 1.0
            _method(pd.outputEvents, 5, c_int32, POINTER(Event))(ctypes.byref(ev))
        return kResultOk

    fake = FakeComPlugin(
        in_buses=[],
        out_buses=[],
        event_in=1,
        event_out=1,
        subcats=b"Fx|MIDI",
        process_fn=process_arp,
    )
    plugin, _ = _host_fake(monkeypatch, fake)
    assert plugin.no_output is True
    assert plugin.accepts_midi is True
    assert plugin.midi_out_capable is True
    assert plugin.is_instrument is False
    assert not any(c[0] == "setBusArrangements" for c in fake.calls)

    audio = np.ones((2, 32), np.float32) * 0.25
    out = plugin(audio, 48000, midi=[(0, b"\x90\x3c\x64")])
    assert fake.last_pd_snapshot["numInputs"] == 0 and fake.last_pd_snapshot["inputs_null"] is True
    assert fake.last_pd_snapshot["numOutputs"] == 0 and fake.last_pd_snapshot["outputs_null"] is True
    assert np.allclose(out, 0.25)  # no_output passes input through
    midi_out = plugin.take_midi_out()
    assert len(midi_out) == 1 and midi_out[0]["midi"] == b"\x90\x40\x7f"


# ---------- 9. Real-plugin regression tests (skipped when not installed) ----------

VST3_DIR = Path(os.environ.get("CommonProgramFiles", r"C:\Program Files\Common Files")) / "VST3"


def _run_vst3_subprocess(tmp_path: Path, path: Path, code: str) -> dict:
    script = tmp_path / "check.py"
    script.write_text(code, encoding="utf-8")
    out, err = tmp_path / "out.txt", tmp_path / "err.txt"
    with open(out, "w", encoding="utf-8") as o, open(err, "w", encoding="utf-8") as e:
        run = subprocess.run([sys.executable, str(script), str(ROOT), str(path)], stdout=o, stderr=e, timeout=120)
    assert run.returncode == 0, err.read_text(encoding="utf-8", errors="replace")[-600:]
    lines = [ln for ln in out.read_text(encoding="utf-8", errors="replace").splitlines() if ln.lstrip().startswith("{")]
    assert lines, out.read_text(encoding="utf-8", errors="replace")[-600:]
    return json.loads(lines[-1])


def test_overtone_controller_only_state_roundtrip_real(tmp_path):
    path = VST3_DIR / "SoundSpot/Overtone.vst3"
    if not path.exists():
        pytest.skip("SoundSpot/Overtone.vst3 is not installed")
    code = r'''
import json, os, sys
import numpy as np
sys.path.insert(0, sys.argv[1])
from app.hosting import deps, win_editor
from app.hosting.vst3 import Vst3Plugin
main = win_editor.MainThread()
plugin = Vst3Plugin(deps.vst3_binary(sys.argv[2]), main, 48000, 512)
t = np.arange(4800) / 48000.0
tone = np.stack([np.sin(2 * np.pi * 440 * t)] * 2).astype(np.float32) * 0.5
out = plugin(tone, 48000)
state = plugin.graph_get_state()
restored = plugin.graph_set_state(state)
print(json.dumps({
    "peak": float(np.abs(out).max()),
    "finite": bool(np.isfinite(out).all()),
    "has_component": "component" in state,
    "has_controller": "controller" in state,
    "restored": restored["complete"],
}), flush=True)
os._exit(0)
'''
    res = _run_vst3_subprocess(tmp_path, path, code)
    assert res["finite"] and res["peak"] > 0.0
    assert not res["has_component"] and res["has_controller"] and res["restored"]


def test_k1v_plugin_bug_documented_and_audio_processes_real(tmp_path):
    path = VST3_DIR / "Nils Schneider/K1v_x64.vst3"
    if not path.exists():
        pytest.skip("Nils Schneider/K1v_x64.vst3 is not installed")
    code = r'''
import json, os, sys
import numpy as np
sys.path.insert(0, sys.argv[1])
from app.hosting import deps, win_editor
from app.hosting.vst3 import Vst3Plugin
main = win_editor.MainThread()
plugin = Vst3Plugin(deps.vst3_binary(sys.argv[2]), main, 48000, 512)
t = np.arange(4800) / 48000.0
tone = np.stack([np.sin(2 * np.pi * 440 * t)] * 2).astype(np.float32) * 0.5
out = plugin(tone, 48000, midi=[(0, b"\x90\x3c\x64")])
state = plugin.graph_get_state()
set_error = None
try:
    plugin.graph_set_state(state)
except RuntimeError as exc:
    set_error = str(exc)
print(json.dumps({
    "shape": list(out.shape),
    "finite": bool(np.isfinite(out).all()),
    "has_component": "component" in state,
    "set_error": set_error,
}), flush=True)
os._exit(0)
'''
    res = _run_vst3_subprocess(tmp_path, path, code)
    assert res["shape"] == [2, 4800] and res["finite"] and res["has_component"]
    # K1v_x64.vst3 writes uint64 counts in getState and reads uint32 counts in setState, returning kResultFalse.
    assert res["set_error"] == "VST3 component refused its state"


def test_jetmix_unlicensed_silence_vs_bypass_real(tmp_path):
    path = VST3_DIR / "Acustica Audio/JETMIX.vst3"
    if not path.exists():
        pytest.skip("Acustica Audio/JETMIX.vst3 is not installed")
    code = r'''
import json, os, sys
import numpy as np
sys.path.insert(0, sys.argv[1])
from app.hosting import deps, win_editor
from app.hosting.vst3 import Vst3Plugin
main = win_editor.MainThread()
plugin = Vst3Plugin(deps.vst3_binary(sys.argv[2]), main, 48000, 512)
t = np.arange(48000 * 3) / 48000.0
tone = np.stack([np.sin(2 * np.pi * 440 * t)] * 2).astype(np.float32) * 0.5
out = plugin(tone, 48000)
state = plugin.graph_get_state()
plugin.graph_set_state(state)
plugin._handler._perform_edit(0, 10, 1.0)  # Bypass=1 proves routing/buffers/process() work
out_bypass = plugin(tone[:, :4800], 48000)
print(json.dumps({
    "peak_3s": float(np.abs(out).max()),
    "peak_bypass": float(np.abs(out_bypass).max()),
    "finite": bool(np.isfinite(out).all()),
    "latency": plugin.latency_samples,
    "state": state["complete"],
}), flush=True)
os._exit(0)
'''
    res = _run_vst3_subprocess(tmp_path, path, code)
    assert res["finite"] and res["state"] and res["latency"] == 2455
    assert res["peak_3s"] < 1e-15 and res["peak_bypass"] >= 0.49

