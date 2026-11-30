import tempfile
from pathlib import Path
import numpy as np
import pytest
from app.graph_rpc import GraphBuffer

class FakePlayer:
    class Plugin:
        def set_transport(self, **kwargs):
            self.transport = kwargs
            self.transport_calls = getattr(self, 'transport_calls', []) + [kwargs]
    plugin = Plugin()
    def _process(self, audio, rate, events):
        self.events = events
        return audio * 2
    def _plugin_delay(self): return 17

def test_graph_buffer_sequences_and_stereo():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'shared'
        path.write_bytes(bytes(16 * 8))
        shared = GraphBuffer.attach(str(path), 8)
        input_array = np.ndarray((2, 8), np.float32, buffer=shared.mapping)
        input_array[:, :3] = [[1, 2, 3], [4, 5, 6]]
        del input_array
        player = FakePlayer()
        result = shared.render(player, {'seq': 1, 'frames': 3, 'rate': 48000,
                                        'events': [{'offset': 2, 'data': [144, 60, 127]}]})
        output = np.ndarray((2, 8), np.float32, buffer=shared.mapping, offset=64)
        np.testing.assert_array_equal(output[:, :3], [[2, 4, 6], [8, 10, 12]])
        assert player.events == [(2, b'\x90\x3c\x7f')]
        assert result == {'seq': 1, 'latency_samples': 17}
        del output
        shared.render(player, {'seq': 2, 'frames': 3, 'rate': 48000,
                               'transport': {'bpm': 120, 'playing': True, 'position': 1}})
        shared.render(player, {'seq': 3, 'frames': 3, 'rate': 48000,
                               'transport': {'bpm': 120, 'playing': True, 'position': 2}})
        assert player.plugin.transport_calls == [
            {'bpm': 120, 'playing': True, 'position': 1}, {'position': 2}]
        with pytest.raises(ValueError):
            shared.render(player, {'seq': 1, 'frames': 3, 'rate': 48000})
        shared.close()

def test_state_operation_dispatches_and_keeps_incomplete_flag():
    import threading
    from app.graph_rpc import state_operation
    class Host:
        def graph_get_state(self):
            return {'version': 1, 'kind': 'parameters', 'complete': False}
        def graph_set_state(self, state):
            self.restored = state
            return {'complete': state['complete']}
    class Dispatcher:
        def call(self, fn):
            self.called = True
            return fn()
    class Player:
        _plugin_lock = threading.Lock()
    host, dispatcher = Host(), Dispatcher()
    state = state_operation(host, Player(), dispatcher, 'graph_get_state', None)
    assert dispatcher.called and state['complete'] is False
    assert state_operation(host, Player(), dispatcher, 'graph_set_state', state) == {'complete': False}
    assert host.restored == state

def test_plugin_without_state_support_is_refused():
    import threading
    import pytest
    from app.graph_rpc import state_operation
    class Dispatcher:
        def call(self, fn):
            return fn()
    class Player:
        _plugin_lock = threading.Lock()
    with pytest.raises(RuntimeError, match='unavailable'):
        state_operation(object(), Player(), Dispatcher(), 'graph_get_state', None)

def test_after_load_opens_at_defaults_without_state_restore(monkeypatch):
    import threading
    from app import plugin_host
    assert not hasattr(plugin_host._Session, '_apply_initial_restore')
    class FakeSession:
        _after_load = plugin_host._Session._after_load
        _send_initial_gain = plugin_host._Session._send_initial_gain
        host_path = 'fixture'
        lock = threading.Lock()
        closing = False
        def __init__(self):
            self.calls = []
            self.state = {'is_instrument': False}
        def snapshot(self): return {'format': 'VST3', 'editor_only': False}
        def send(self, name, **kwargs): self.calls.append((name, kwargs))
        def command(self, name, **kwargs):
            self.calls.append((name, kwargs))
        def _send_tap(self): self.calls.append(('tap', {}))
    monkeypatch.setattr(plugin_host, '_midi_settings', lambda: {'inputs': [], 'channel': 0})
    monkeypatch.setattr(plugin_host, '_release_midi', lambda: None)
    monkeypatch.setattr(plugin_host, '_auto_balance_on', lambda: False)
    session = FakeSession()
    session._after_load()
    names = [name for name, _ in session.calls]
    assert 'graph_set_state' not in names
    assert 'bypass' not in names
    assert 'restore_warning' not in session.state
    assert names == ['tap', 'gain', 'midi_inputs']
    assert session.calls[1][1] == {'timeout': 5, **plugin_host._GAIN_DEFAULT, 'auto_balance': False}


def test_graph_proxy_launches_official_fl_studio_vsti_as_vst2(monkeypatch):
    from app import plugin_host
    class Session:
        def __init__(self, path, launch):
            self.path, self.launch = path, launch
        def alive(self): return True
    seen = {}
    def launch_target(host_path, fmt, name=None):
        seen['args'] = (host_path, fmt, name)
        return 'fixture', ['--format', fmt]
    monkeypatch.setattr(plugin_host, 'launch_target', launch_target)
    monkeypatch.setattr(plugin_host, '_Session', Session)
    proxy = plugin_host.GraphPluginProxy(1, 'FL Studio VSTi.dll', 'VST2')
    assert seen['args'] == ('FL Studio VSTi.dll', 'VST2', None)
    assert proxy.session.launch[1][-2:] == ['--hidden', '--graph']


def test_stalled_graph_load_closes_without_waiting_for_load_timeout(monkeypatch):
    import threading
    import time
    from app import plugin_host
    class Session:
        def __init__(self, path, launch):
            self._loaded = False
            self.closing = False
            self.proc = object()
            self.dead = threading.Event()
        def alive(self): return not self.dead.is_set()
        def send(self, command): pass
    monkeypatch.setattr(plugin_host, 'launch_target', lambda *args: ('fixture', []))
    monkeypatch.setattr(plugin_host, '_Session', Session)
    proxy = plugin_host.GraphPluginProxy(1, 'fixture', 'VST3')
    monkeypatch.setattr(plugin_host, 'kill_tree', lambda proc, immediate=False: proxy.session.dead.set())
    failures = []
    def prepare():
        try:
            proxy.prepare()
        except plugin_host.HostError as exc:
            failures.append(str(exc))
    thread = threading.Thread(target=prepare)
    thread.start()
    time.sleep(.05)
    start = time.monotonic()
    proxy.close()
    assert time.monotonic() - start < .5
    thread.join(1)
    assert not thread.is_alive() and failures
    assert proxy.session.dead.wait(1)
    deadline = time.monotonic() + 1
    while not proxy._closed and time.monotonic() < deadline:
        time.sleep(.01)
    assert proxy._closed and not __import__('os').path.exists(proxy._path)
    proxy.close()
