"""Native hosting boundary tests using ctypes buffers, never plugin DLLs or devices."""
from collections import deque
import ctypes
from ctypes import wintypes
import threading
from types import SimpleNamespace

import pytest

from app.hosting import clap, virtual_midi as vm, vst2, vst3


@pytest.mark.parametrize('capture,separate', [(False, False), (False, True), (True, True)])
def test_vst3_native_creation_connection_and_state_order(monkeypatch, capture, separate):
    calls = []
    chosen = {'title': 'Fixture', 'vendor': b'Vendor', 'subs': b'', 'cid': b'a' * 16}
    monkeypatch.setattr(vst3.Vst3Plugin, '_load_factory', lambda self, module: 10)
    monkeypatch.setattr(vst3.Vst3Plugin, '_audio_classes', lambda self, module: [chosen])
    monkeypatch.setattr(vst3.Vst3Plugin, '_setup_buses', lambda self: calls.append('buses'))
    monkeypatch.setattr(vst3.Vst3Plugin, '_activate', lambda self, rate, block: calls.append(('activate', rate, block)))
    monkeypatch.setattr(vst3, '_release', lambda ptr: calls.append(('release', ptr)))

    def query(ptr, iid):
        if iid == vst3.IID_IPluginFactory3:
            return 11
        if iid == vst3.IID_IAudioProcessor:
            return None if capture else 21
        if iid == vst3.IID_IEditController:
            return None if separate else 20
        if iid == vst3.IID_IConnectionPoint:
            return 40 if ptr == 20 else 50
        if iid == vst3.IID_IMidiMapping:
            return 60
        if iid == vst3.IID_IProcessContextRequirements:
            return None
        raise AssertionError((ptr, iid))

    def method(ptr, slot, *types):
        def invoke(*args):
            calls.append((ptr, slot))
            if (ptr, slot) == (10, 6):
                value = 20 if ctypes.string_at(args[0], 16) == b'a' * 16 else 30
                ctypes.cast(args[2], ctypes.POINTER(ctypes.c_void_p)).contents.value = value
            if (ptr, slot) == (20, 5):
                ctypes.memmove(args[0], b'c' * 16, 16)
            return 0
        return invoke

    monkeypatch.setattr(vst3, '_query', query)
    monkeypatch.setattr(vst3, '_method', method)
    p = vst3.Vst3Plugin('fixture.vst3', object(), 48000, 256, hint='Fixture',
                        capture_module=object() if capture else None)
    expected = [] if capture else [(11, 9), ('release', 11)]
    expected += [(10, 6), (20, 6), (20, 3)]  # createInstance, setIoMode (before initialize), initialize
    if separate:
        expected += [(20, 5), (10, 6), (30, 3)]  # getControllerClassId, create the controller, initialize it
    expected += [(30 if separate else 20, 16)]  # setComponentHandler comes before connect and sync
    if separate:
        expected += [(40, 3), (50, 3), (20, 13), (30, 5)]  # connect both ways, getState, setComponentState
    if not capture:
        expected += ['buses', ('activate', 48000, 256)]
    expected += [(30 if separate else 20, 8)]  # getParameterCount: the parameter names for the tempo hint (T-040)
    assert calls == expected
    assert p.has_editor and p._separate == separate and p._midi_map == 60
    assert p._connections == ((40, 50) if separate else (None, None))


@pytest.mark.parametrize('failure,message', [('create', 'create its component'),
                                          ('initialize', "component didn't initialize"),
                                          ('processor', 'no audio processor')])
def test_vst3_initialization_failure_closes_partial_component(monkeypatch, failure, message):
    closed = []
    chosen = {'title': 'Fixture', 'vendor': b'', 'subs': b'', 'cid': b'a' * 16}
    monkeypatch.setattr(vst3.Vst3Plugin, '_load_factory', lambda *args: 10)
    monkeypatch.setattr(vst3.Vst3Plugin, '_audio_classes', lambda *args: [chosen])
    monkeypatch.setattr(vst3.Vst3Plugin, '_set_host_context', lambda self: None)
    monkeypatch.setattr(vst3.Vst3Plugin, 'close', lambda self: closed.append(self._component))
    monkeypatch.setattr(vst3, '_query', lambda *args: None)

    def method(ptr, slot, *types):
        def invoke(*args):
            if ptr == 10:
                if failure == 'create':
                    return 1
                ctypes.cast(args[2], ctypes.POINTER(ctypes.c_void_p)).contents.value = 20
            return 1 if ptr == 20 and failure == 'initialize' else 0
        return invoke

    monkeypatch.setattr(vst3, '_method', method)
    with pytest.raises(vst3.Vst3Error, match=message):
        vst3.Vst3Plugin('fixture.vst3', object(), 48000, 256)
    assert closed == [None if failure == 'create' else 20]


@pytest.mark.parametrize('optional_init,factory', [(False, 42), (True, 42), (False, None)])
def test_vst3_factory_load_flags_and_optional_export(monkeypatch, optional_init, factory):
    monkeypatch.setattr(vst3, '_MODULES', {})
    calls = []
    class Getter:
        def __call__(self):
            calls.append('factory')
            return factory
    getter = Getter()
    dll = SimpleNamespace(GetPluginFactory=getter)
    if optional_init:
        dll.InitDll = lambda: calls.append('init')
    monkeypatch.setattr(vst3.ctypes, 'WinDLL', lambda path, **kwargs: calls.append((path, kwargs)) or dll)
    p = object.__new__(vst3.Vst3Plugin)
    p.path = 'fixture.vst3'
    if factory:
        assert p._load_factory(None) == factory
    else:
        with pytest.raises(vst3.Vst3Error, match=vst3.NO_FACTORY_REASON):
            p._load_factory(None)
    assert calls == [('fixture.vst3', {'winmode': 8})] + (['init'] if optional_init else []) + ['factory']
    assert getter.restype is ctypes.c_void_p and (not factory or p._dll is dll)


@pytest.mark.parametrize('restype,expected', [(ctypes.c_int, 0), (None, None)])
def test_clap_callback_retention_and_exception_containment(restype, expected):
    p = object.__new__(clap.ClapPlugin)
    p._keep = []
    def fail():
        raise RuntimeError('fixture')
    callback = p._host_callback(ctypes.CFUNCTYPE(restype), fail)
    assert p._keep == [callback]
    assert callback() == expected


def test_vst2_host_information_and_exception_containment(monkeypatch):
    p = object.__new__(vst2.Vst2Plugin)
    p._dir = ctypes.create_string_buffer(b'C:/plugins')
    for opcode, text in [(vst2.amGetVendorString, b'VEXT'),
                         (vst2.amGetProductString, b'VEXT Plugin Host')]:
        buffer = ctypes.create_string_buffer(64)
        assert p._host(None, opcode, 0, 0, ctypes.addressof(buffer), 0) == 1
        assert buffer.value == text
    for opcode, result in [(vst2.amGetVendorVersion, 1000), (vst2.amGetLanguage, 1),
                           (vst2.amGetDirectory, ctypes.addressof(p._dir)),
                           (vst2.amGetAutomationState, 1), (vst2.amAutomate, 1), (-1, 0)]:
        assert p._host(None, opcode, 0, 0, None, 0) == result
    monkeypatch.setattr(p, '_host_info', lambda *args: (_ for _ in ()).throw(RuntimeError('fixture')))
    assert p._host(None, -1, 0, 0, None, 0) == 0


def cable_fixture(monkeypatch, steps):
    p = object.__new__(vm.Cable)
    p.stopping, p.lock = threading.Event(), threading.Lock()
    p.handle = 42
    p.events, p.byte_count = deque(), 0
    p.received = p.sent = p.ignored = p.failures = p.overflows = 0
    p.muted, p.problem = False, ''
    p.message_limit, p.byte_limit = 2, 100
    p._consume = lambda message: message != b'ignored'
    faults, sent = [], []
    p.on_fault = faults.append
    incoming = iter(steps)
    def receive(handle, buffer, size):
        assert handle == 42
        result, length, data = next(incoming)
        if result == 'stop':
            p.stopping.set()
            return 0
        ctypes.cast(size, ctypes.POINTER(wintypes.DWORD)).contents.value = length
        ctypes.memmove(buffer, data, len(data))
        return result
    def send(handle, buffer, length):
        assert p.lock.locked() and handle == 42
        sent.append(bytes(buffer[:length]))
        return True
    p.dll = SimpleNamespace(virtualMIDIGetData=receive, virtualMIDISendData=send)
    monkeypatch.setattr(vm, 'error', lambda operation: operation + ' failed')
    monkeypatch.setattr(vm.time, 'monotonic', lambda: 10)
    return p, sent, faults


@pytest.mark.parametrize('result,length,counts', [(False, vm.MAX_MESSAGE + 1, (0, 1, 1)),
                                               (True, 0, (1, 0, 1)),
                                               (True, vm.MAX_MESSAGE + 1, (1, 0, 1))])
def test_virtual_midi_receive_failure_and_size_boundaries(monkeypatch, result, length, counts):
    p, sent, faults = cable_fixture(monkeypatch, [(result, length, b'')])
    p._read()
    assert (p.received, p.failures, p.overflows) == counts
    assert p.muted and faults == [p.problem] and sent == []


def test_virtual_midi_ignored_messages_and_expired_rate_window(monkeypatch):
    p, sent, faults = cable_fixture(monkeypatch, [(True, 7, b'ignored'),
                                                (True, 3, b'one'), ('stop', 0, b'')])
    p.events = deque([(9, 90)])
    p.byte_count = 90
    p._read()
    assert sent == [b'one'] and faults == []
    assert (p.received, p.sent, p.ignored, p.byte_count) == (2, 1, 1, 3)
    assert p.events == deque([(10, 3)]) and not p.muted


@pytest.mark.parametrize('fault', ['messages', 'bytes', 'send', 'exception'])
def test_virtual_midi_relay_fault_stops_and_notifies_once(monkeypatch, fault):
    p, sent, faults = cable_fixture(monkeypatch, [(True, 3, b'one'), (True, 3, b'two')])
    if fault == 'messages':
        p.message_limit = 1
    elif fault == 'bytes':
        p.byte_limit = 4
    elif fault == 'send':
        p.dll.virtualMIDISendData = lambda *args: False
    else:
        p.dll.virtualMIDISendData = lambda *args: (_ for _ in ()).throw(RuntimeError('fixture'))
    p._read()
    assert p.muted and faults == [p.problem]
    assert p.overflows == (1 if fault in ('messages', 'bytes') else 0)
    assert p.failures == (1 if fault in ('send', 'exception') else 0)
    assert p.sent == (1 if fault in ('messages', 'bytes') else 0)
