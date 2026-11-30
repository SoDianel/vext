import copy
import numpy as np
import pytest
from app.patcher_graph import GraphProcessor, default_graph, validate


def edge(a, b):
    return {'id': a + '-' + b, 'from': a, 'to': b, 'type': 'audio'}


def plugin(name, instrument=False):
    return {'id': name, 'kind': 'plugin', 'plugin_id': 1, 'instrument': instrument}


class Multiply:
    latency_samples = 0
    def __init__(self, factor):
        self.factor, self.calls, self.events = factor, 0, []
    def process(self, data, events, rate):
        self.calls += 1
        self.events = events
        return data * self.factor


def test_serial_parallel_and_independent_sinks():
    g = default_graph()
    g['nodes'] += [plugin('a'), plugin('b')]
    g['edges'] = [edge('input', 'a'), edge('a', 'b'), edge('b', 'output'),
                  edge('a', 'output'), edge('b', 'analyzer_a')]
    a, b = Multiply(2), Multiply(3)
    x = np.ones((2, 8), np.float32)
    sinks = GraphProcessor(g, {'a': a, 'b': b}).render(x, 48000)
    np.testing.assert_array_equal(sinks['output'], x * 8)
    np.testing.assert_array_equal(sinks['analyzer_a'], x * 6)
    assert sinks['analyzer_b'] is None
    assert a.calls == b.calls == 1


def test_analyzer_only_and_disconnected_output():
    g = default_graph()
    g['nodes'].append(plugin('a'))
    g['edges'] = [edge('input', 'a'), edge('a', 'analyzer_a')]
    a = Multiply(2)
    x = np.ones((2, 4), np.float32)
    sinks = GraphProcessor(g, {'a': a}).render(x, 48000)
    assert not sinks['output'].any()
    np.testing.assert_array_equal(sinks['analyzer_a'], x * 2)
    assert a.calls == 1


def test_parallel_latency_alignment_and_dynamic_change():
    class Delay:
        def __init__(self):
            self.latency_samples = 2
            self.old = np.zeros((2, 2), np.float32)
        def process(self, block, events, rate):
            if self.old.shape[1] != self.latency_samples:
                self.old = np.zeros((2, self.latency_samples), np.float32)
            both = np.concatenate((self.old, block), axis=1)
            self.old = both[:, -self.latency_samples:].copy()
            return both[:, :block.shape[1]]
    g = default_graph()
    g['nodes'].append(plugin('delay'))
    g['edges'] = [edge('input', 'delay'), edge('delay', 'output'), edge('input', 'output')]
    processor = Delay()
    render = GraphProcessor(g, {'delay': processor})
    x = np.ones((2, 4), np.float32)
    np.testing.assert_array_equal(render.render(x, 48000)['output'][0], [0, 0, 2, 2])
    processor.latency_samples = 3
    np.testing.assert_array_equal(render.render(x, 48000)['output'][0], [0, 0, 0, 2])


def test_analyzer_paths_align_without_delaying_output():
    class Delay:
        latency_samples = 2
        def process(self, block, events, rate):
            return np.concatenate((np.zeros((2, 2), np.float32), block[:, :-2]), axis=1)
    g = default_graph()
    g['nodes'].append(plugin('delay'))
    g['edges'] = [edge('input', 'output'), edge('input', 'analyzer_a'),
                  edge('input', 'delay'), edge('delay', 'analyzer_b')]
    impulse = np.zeros((2, 8), np.float32)
    impulse[:, 0] = 1
    sinks = GraphProcessor(g, {'delay': Delay()}).render(impulse, 48000)
    np.testing.assert_array_equal(sinks['output'], impulse)
    np.testing.assert_array_equal(sinks['analyzer_a'], sinks['analyzer_b'])
    assert sinks['analyzer_a'][0, 2] == 1


def test_midi_fanout_filter_and_validation():
    g = default_graph()
    g['nodes'] += [plugin('i1', True), plugin('i2', True), {'id': 'm', 'kind': 'midi', 'device': 'keys', 'channel': 2}]
    g['edges'] += [{'id': 'm1', 'from': 'm', 'to': 'i1', 'type': 'midi'}, {'id': 'm2', 'from': 'm', 'to': 'i2', 'type': 'midi'}]
    a, b = Multiply(1), Multiply(1)
    events = [{'offset': 3, 'data': [0x91, 60, 100]}, {'offset': 1, 'data': [0x90, 60, 100]}]
    GraphProcessor(g, {'i1': a, 'i2': b}).render(np.zeros((2, 8), np.float32), 48000, {'keys': events})
    assert a.events == b.events == [events[0]]
    duplicate = copy.deepcopy(g)
    duplicate['nodes'].append({'id': 'other', 'kind': 'midi', 'device': 'KEYS'})
    with pytest.raises(ValueError, match='only one'):
        validate(duplicate)
    g['edges'].append(edge('input', 'i1'))
    with pytest.raises(ValueError, match='Instruments'):
        validate(g)


def test_coordinator_swaps_on_block_boundary_and_records_output():
    from app.patcher_runtime import GraphRuntime
    g = default_graph()
    recorded, taps = [], []
    rt = GraphRuntime(g, {}, lambda a, b, rate, epoch: taps.append((a, b, epoch)),
                      lambda out, rate, epoch: recorded.append(out.copy()))
    x = np.ones((2, 4), np.float32)
    np.testing.assert_array_equal(rt.render(x, 48000), x)
    g['edges'] = [edge('input', 'analyzer_a')]
    rt.stage(g, {})
    np.testing.assert_array_equal(rt.render(x, 48000), np.zeros_like(x))
    assert taps[-1][1] is None
    np.testing.assert_array_equal(recorded[-1], np.zeros_like(x))
    assert taps[-1][2] == 2


def test_engine_uses_single_adapter_clock_and_publishes_consumed_blocks(monkeypatch):
    from app import patcher_engine, analysis_tap
    class Live:
        port, key = 1234, 'test'
        def close(self): pass
    class Midi:
        def shutdown(self): pass
    class Recorder:
        want = None
    class Player:
        def __init__(self, plugin, live):
            import threading
            self.plugin, self.live_input, self.midi = plugin, live, Midi()
            self._lock, self._mode, self._paused = threading.Lock(), None, False
            self.position, self.recorder = 0, Recorder()
        def stop(self): self._mode = None
    monkeypatch.setattr(patcher_engine.host_worker, '_LiveInput', Live)
    monkeypatch.setattr(patcher_engine.host_worker, 'Player', Player)
    g = default_graph()
    engine = patcher_engine.Engine(g)
    engine.source = 'signal'
    x = np.ones((2, 16), np.float32) * .5
    out = engine.adapter(x, 48000)
    analysis_tap.set_patcher_active(True)
    try:
        engine.errors.update(playback='old failure', monitor='old failure', node='plugin failure')
        engine.adapter.graph_consume(engine.adapter.graph_taps, out, 48000, None)
        assert engine.errors == {'node': 'plugin failure'}
        header = analysis_tap.patcher.header()
        assert header['flags'] & 13 == 13
        h = analysis_tap.patcher_output.header()
        _, _, _, _, _, _, recorded = analysis_tap.patcher_output.read(h['gen'], 0, 16)
        np.testing.assert_array_equal(recorded, x.T)
    finally:
        engine.close()
        analysis_tap.set_patcher_active(False)


def test_panic_delivers_releases_before_midi_reassignment():
    import threading
    from app.patcher_engine import Engine
    class Proxy:
        def __init__(self): self.calls = []
        def process(self, block, events, rate):
            self.calls.append((events, rate))
            return block
    class Player:
        stream_info = {'rate': 96000}
    engine = Engine.__new__(Engine)
    engine.player = Player()
    engine.proxies = {'synth': Proxy()}
    engine._graph = {'nodes': [plugin('synth', True)]}
    engine._midi_lock = threading.Lock()
    engine.render_lock = threading.RLock()
    engine._events = [('old', b'\x90\x3c\x7f', 0)]
    engine.errors = {}
    engine._panic()
    events, rate = engine.proxies['synth'].calls[0]
    assert rate == 96000
    assert {(x['data'][0] & 15, x['data'][1]) for x in events} == {(ch, cc) for ch in range(16) for cc in (64, 120, 123)}
    assert not engine._events


def test_service_mode_graph_preset_and_output_recording(monkeypatch, tmp_path):
    import threading
    import time
    from app import patcher_service as svc, patcher_engine, plugin_host, signal_live, browser_audio, web, playground_audio
    class Live:
        port, key = 1000, 'fake'
        def close(self): pass
    class Midi:
        def shutdown(self): pass
    class Recorder:
        want = None
    class Player:
        def __init__(self, plugin, live):
            self.plugin, self.live_input, self.midi = plugin, live, Midi()
            self._lock, self._mode, self._paused = threading.Lock(), None, False
            self.position, self.recorder, self.stream_info = 0, Recorder(), None
        def play(self, *args, **kwargs): self._mode = 'file'
        def live(self, audio, rate): self._mode, self._live_rate = 'live', rate
        def signal(self, patch, audio): self._mode = 'signal'
        def stop(self): self._mode = None
    class Proxy:
        def __init__(self): self.value, self.latency_samples = 2, 0
        def prepare(self): return self.snapshot()
        def snapshot(self): return {'state': 'open', 'is_instrument': False}
        def process(self, data, events, rate, transport=None): return data * self.value
        def get_state(self): return {'version': 1, 'kind': 'test', 'complete': True, 'value': self.value}
        def set_state(self, state): self.value = state['value']; return {'complete': True}
        def healthy(self): return True
        def close(self): pass
    class Conn:
        def __enter__(self): return self
        def __exit__(self, *args): pass
    row = {'id': 7, 'host_path': 'fake.vst3', 'format': 'VST3', 'name': 'Fake', 'plugin_type': 'effect'}
    monkeypatch.setattr(svc, '_root', tmp_path)
    monkeypatch.setattr(svc, '_graph', None)
    monkeypatch.setattr(svc, '_mode', 'single')
    monkeypatch.setattr(svc, '_engine', None)
    monkeypatch.setattr(svc, '_revision', 0)
    monkeypatch.setattr(svc.db, 'connect', lambda *args: Conn())
    monkeypatch.setattr(svc.db, 'get_plugin', lambda conn, pid: row if pid == 7 else None)
    monkeypatch.setattr(svc.db, 'catalog_plugins', lambda conn: [row])
    monkeypatch.setattr(plugin_host, '_midi_settings', lambda: {'reserved': []})
    monkeypatch.setattr(plugin_host, '_sessions', {})
    monkeypatch.setattr(plugin_host, 'active_plugin_identity', lambda: None)
    monkeypatch.setattr(plugin_host, 'open_graph_instance', lambda *a, **kw: Proxy())
    monkeypatch.setattr(signal_live, 'close', lambda: None)
    monkeypatch.setattr(browser_audio._router, 'notify', lambda: None)
    monkeypatch.setattr(patcher_engine.host_worker, '_LiveInput', Live)
    monkeypatch.setattr(patcher_engine.host_worker, 'Player', Player)
    monkeypatch.setattr(web, '_playback_settings', lambda: {})
    monkeypatch.setattr(playground_audio, 'source_for_play', lambda: ('fake.wav', [], 1))
    try:
        svc.set_mode({'mode': 'patcher'})
        svc.add_node({'id': 'p', 'kind': 'plugin', 'plugin_id': 7})
        for _ in range(100):
            if 'p' in svc._engine.proxies: break
            time.sleep(.005)
        assert 'p' in svc._engine.proxies
        graph = svc.get_graph()['graph']
        graph['edges'] = [edge('input', 'p'), edge('p', 'output'), edge('input', 'analyzer_a')]
        svc.put_graph(graph)
        svc.transport({'action': 'play', 'source': 'audio'})
        x = np.ones((2, 16), np.float32)
        out = svc._engine.adapter(x, 48000)
        np.testing.assert_array_equal(out, x * 2)
        a, b = svc._engine.adapter.graph_taps
        np.testing.assert_array_equal(a, x)
        assert b is None
        assert svc.save_preset('test')['complete']
        svc._engine.proxies['p'].value = 9
        svc.load_preset('test')
        for _ in range(100):
            if 'p' in svc._engine.proxies and not svc._engine.loading: break
            time.sleep(.005)
        np.testing.assert_array_equal(svc._engine.adapter(x, 48000), x * 2)
        svc._engine.proxies['p'].value = 11
        svc.load_preset('test')
        for _ in range(100):
            if 'p' in svc._engine.proxies and not svc._engine.loading: break
            time.sleep(.005)
        np.testing.assert_array_equal(svc._engine.adapter(x, 48000), x * 2)
        one_engine = svc._engine
        svc.transport({'action': 'play', 'source': 'browser'})
        assert svc._engine is one_engine and svc._engine.player._mode == 'live'
        web.pg_signal_live(web.SignalLiveBody(on=True, patch={}))
        assert svc._engine is one_engine and svc._engine.player._mode == 'signal'
        assert svc.set_mode({'mode': 'single'})['mode'] == 'single'
    finally:
        if svc._engine:
            svc._engine.close()
        svc._engine, svc._mode = None, 'single'


def test_state_capture_serializes_against_graph_render():
    import threading
    from app.patcher_engine import _Adapter
    class Engine:
        def __init__(self):
            from types import SimpleNamespace
            self.render_lock = threading.RLock()
            self.player = SimpleNamespace(_paused=False)
        def drain_midi(self, rate, frames): return {}
    engine = Engine()
    g = default_graph()
    g['nodes'].append(plugin('p'))
    g['edges'] = [edge('input', 'p'), edge('p', 'output')]
    proc = Multiply(2)
    adapter = _Adapter(engine, g)
    adapter.runtime.stage(g, {'p': proc})
    started, finished = threading.Event(), threading.Event()
    def render():
        started.set()
        result = adapter(np.ones((2, 8), np.float32), 48000)
        np.testing.assert_array_equal(result, np.ones((2, 8), np.float32) * 2)
        finished.set()
    with engine.render_lock:
        thread = threading.Thread(target=render)
        thread.start()
        assert started.wait(1)
        assert not finished.wait(.05)
    thread.join(1)
    assert finished.is_set()
    assert not adapter.runtime.errors


def test_patcher_idle_presence_tracks_connections(monkeypatch, tmp_path):
    from app import patcher_service as svc, analysis_tap, plugin_host
    monkeypatch.setattr(svc, '_root', tmp_path)
    monkeypatch.setattr(svc, '_graph', None)
    monkeypatch.setattr(svc, '_engine', None)
    monkeypatch.setattr(plugin_host, '_midi_settings', lambda: {'reserved': []})
    g = default_graph()
    g['edges'] = [edge('input', 'analyzer_a')]
    analysis_tap.set_patcher_active(True)
    try:
        svc.put_graph(g)
        status = analysis_tap.status((None, None))
        assert status['has_before'] and not status['has_after']
    finally:
        analysis_tap.set_patcher_active(False)


def test_patcher_marks_native_and_aax_unavailable_and_preserves_official_vsti(monkeypatch, tmp_path):
    from app import patcher_service as svc, plugin_host
    class Conn:
        def __enter__(self): return self
        def __exit__(self, *args): pass
    rows = {7: {'id': 7, 'host_path': 'Fruity/Native.dll', 'format': 'FL-NATIVE',
                'name': 'Native', 'plugin_type': 'synth'},
            8: {'id': 8, 'host_path': 'FL Studio VSTi.dll', 'format': 'VST2',
                'name': 'FL Studio VSTi', 'plugin_type': 'synth'},
            9: {'id': 9, 'host_path': 'Plugin.aaxplugin', 'format': 'AAX',
                'name': 'AAX plugin', 'plugin_type': 'effect'}}
    monkeypatch.setattr(svc, '_root', tmp_path)
    monkeypatch.setattr(svc, '_graph', None)
    monkeypatch.setattr(svc, '_engine', None)
    monkeypatch.setattr(svc.db, 'connect', lambda *args: Conn())
    monkeypatch.setattr(svc.db, 'get_plugin', lambda conn, pid: rows.get(pid))
    monkeypatch.setattr(plugin_host, '_midi_settings', lambda: {'reserved': []})
    for pid in (7, 8, 9):
        result = svc.add_node({'id': f'p{pid}', 'kind': 'plugin', 'plugin_id': pid})
        node = next(n for n in result['graph']['nodes'] if n['id'] == f'p{pid}')
        if pid == 8:
            assert node.get('status') != 'unavailable'
            assert node['identity']['format'] == 'VST2'
        else:
            assert node['status'] == 'unavailable' and node['error']


def test_graph_revision_prevents_stale_replacement(monkeypatch, tmp_path):
    from fastapi import HTTPException
    from app import patcher_service as svc, plugin_host
    monkeypatch.setattr(svc, '_root', tmp_path)
    monkeypatch.setattr(svc, '_graph', None)
    monkeypatch.setattr(svc, '_engine', None)
    monkeypatch.setattr(svc, '_revision', 0)
    monkeypatch.setattr(plugin_host, '_midi_settings', lambda: {'reserved': []})
    old = svc.get_graph()
    svc.update_node('input', {'position': {'x': 123, 'y': 0}})
    with pytest.raises(HTTPException) as error:
        svc.put_graph({'graph': old['graph'], 'revision': old['revision']})
    assert error.value.status_code == 409
    assert svc.get_graph()['graph']['nodes'][0]['position']['x'] == 123


def test_graph_workers_receive_same_block_transport_and_reported_latency():
    class Worker:
        graph_transport = True
        latency_samples = 0
        def __init__(self): self.transports = []
        def process(self, data, events, rate, transport=None):
            self.transports.append(dict(transport))
            self.latency_samples = 2
            return np.concatenate((np.zeros((2, 2), np.float32), data[:, :-2]), axis=1)
    g = default_graph()
    g['nodes'] += [plugin('a'), plugin('b')]
    g['edges'] = [edge('input', 'a'), edge('input', 'b'), edge('a', 'output'), edge('input', 'output'), edge('b', 'analyzer_a')]
    a, b = Worker(), Worker()
    transport = {'bpm': 120, 'playing': True, 'position': 3.0}
    out = GraphProcessor(g, {'a': a, 'b': b}).render(np.ones((2, 8), np.float32), 48000, transport=transport)
    assert a.transports == b.transports == [transport]
    np.testing.assert_array_equal(out['output'][0], [0, 0, 2, 2, 2, 2, 2, 2])


@pytest.mark.parametrize('field,value', [('input_gain', True), ('gain', float('nan')), ('bypass', 1),
                                        ('position', {'x': float('inf'), 'y': 0})])
def test_invalid_node_values_are_rejected(field, value):
    g = default_graph()
    g['nodes'][0][field] = value
    with pytest.raises(ValueError): validate(g)


def test_browser_remains_muted_when_graph_device_fails(monkeypatch):
    from types import SimpleNamespace
    from app import browser_audio, patcher_service
    engine = SimpleNamespace(source='browser', live=SimpleNamespace(port=1, key='key'),
                             player=SimpleNamespace(_mode=None))
    monkeypatch.setattr(patcher_service, 'active_engine', lambda: engine)
    router = browser_audio._Router()
    router.refresh()
    assert router.route and router.target is None
    conn = SimpleNamespace(rate=48000)
    assert router.message(conn)['route'] is True
    engine.source = None
    router.refresh()
    assert not router.route


def test_invalid_preset_does_not_stop_current_engine(monkeypatch, tmp_path):
    import json
    from fastapi import HTTPException
    from app import patcher_service as svc, plugin_host
    class Engine:
        def stop(self): raise AssertionError('invalid preset stopped playback')
        def reset_instances(self): raise AssertionError('invalid preset unloaded workers')
    monkeypatch.setattr(svc, '_root', tmp_path)
    monkeypatch.setattr(svc, '_graph', default_graph())
    monkeypatch.setattr(svc, '_engine', Engine())
    monkeypatch.setattr(plugin_host, '_midi_settings', lambda: {'reserved': []})
    folder = tmp_path / 'presets'
    folder.mkdir()
    bad = default_graph()
    bad['edges'].append(edge('input', 'output'))
    (folder / 'bad.json').write_text(json.dumps(bad), encoding='utf-8')
    before = copy.deepcopy(svc._graph)
    with pytest.raises(HTTPException): svc.load_preset('bad')
    assert svc._graph == before
