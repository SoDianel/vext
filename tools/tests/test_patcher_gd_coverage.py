"""Focused coverage tests for Patcher backend modules (engine, service, graph, proxy, signal_live)."""
import contextlib
import copy
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import (
    analysis_tap,
    browser_audio,
    patcher_engine,
    patcher_graph,
    patcher_service as svc,
    playground_audio,
    plugin_host,
    web,
)
from app.patcher_graph import GraphProcessor, bridge_edges, default_graph


def _edge(a, b, typ='audio', eid=None):
    return {'id': eid or f'{a}-{b}-{typ}', 'from': a, 'to': b, 'type': typ}


def _plugin(nid, plugin_id=1, instrument=False, bypass=False):
    return {'id': nid, 'kind': 'plugin', 'plugin_id': plugin_id, 'instrument': instrument, 'bypass': bypass}


def _service_client(monkeypatch, tmp_path, engine=None, rows=None):
    rows = rows or {
        1: {'id': 1, 'host_path': 'fx.vst3', 'format': 'VST3', 'name': 'FX', 'plugin_type': 'effect'},
        2: {'id': 2, 'host_path': 'synth.vst3', 'format': 'VST3', 'name': 'Synth', 'plugin_type': 'synth'},
        3: {'id': 3, 'host_path': 'native.fst', 'format': 'FL-NATIVE', 'name': 'Native', 'plugin_type': 'effect'},
    }
    monkeypatch.setattr(svc, '_root', tmp_path)
    monkeypatch.setattr(svc, '_graph', None)
    monkeypatch.setattr(svc, '_revision', 0)
    monkeypatch.setattr(svc, '_mode', 'patcher' if engine is not None else 'single')
    monkeypatch.setattr(svc, '_engine', engine)
    monkeypatch.setattr(svc.db, 'connect', lambda *_: contextlib.nullcontext(object()))
    monkeypatch.setattr(svc.db, 'get_plugin', lambda conn, pid: rows.get(pid))
    monkeypatch.setattr(svc.db, 'catalog_plugins', lambda conn: list(rows.values()))
    monkeypatch.setattr(plugin_host, '_midi_settings', lambda: {'reserved': []})
    app = FastAPI()
    app.include_router(svc.router)
    return TestClient(app)


# ---------------------------------------------------------------- patcher_graph edge/bypass branches

def test_graph_bridge_edge_guards_and_unavailable_and_steady_bypass():
    g = default_graph()
    g['nodes'].append(_plugin('fx'))
    g['edges'] = [_edge('input', 'fx'), _edge('fx', 'input'), _edge('fx', 'ghost')]
    out = bridge_edges(g, 'fx')
    assert out['edges'] == []

    # Invalid latency_samples, unavailable effect/instrument (active & bypassed), steady-state bypass
    class BadLatency:
        latency_samples = 'not-an-int'
        calls = 0

        def process(self, block, events, rate):
            self.calls += 1
            return block

    g2 = default_graph()
    g2['nodes'] += [
        _plugin('bad_lat', bypass=False),
        _plugin('miss_fx', bypass=False),
        _plugin('miss_fx_byp', bypass=True),
        _plugin('miss_inst', instrument=True, bypass=False),
        _plugin('miss_inst_byp', instrument=True, bypass=True),
        _plugin('steady_byp', bypass=True),
    ]
    g2['edges'] = [_edge('input', 'bad_lat'), _edge('bad_lat', 'output')]
    steady = BadLatency()
    gp = GraphProcessor(g2, {'bad_lat': BadLatency(), 'steady_byp': steady})
    x = np.ones((2, 16), dtype=np.float32)
    res = gp.render(x, 48000)
    np.testing.assert_array_equal(res['output'], x)
    assert 'miss_fx' in gp.errors and 'miss_inst' in gp.errors
    assert 'miss_fx_byp' not in gp.errors and 'miss_inst_byp' not in gp.errors
    gp.render(x, 48000)
    assert steady.calls == 0


# ---------------------------------------------------------------- patcher_engine lifecycle & adapter

def _fake_engine_env(monkeypatch):
    calls = []

    class Live:
        port, key = 1234, 'k'

        def close(self):
            calls.append('live.close')

    class Midi:
        def shutdown(self):
            calls.append('player.midi.shutdown')

    class Recorder:
        def __init__(self):
            self.want = True
            self.writes = []

        def ensure(self, rate):
            return {'on': True, 'rate': rate}

        def write(self, pos, output):
            self.writes.append((pos, output.shape[1]))

        def take_dirty(self):
            return [[0, 1]]

    class Player:
        def __init__(self, plugin, live):
            self.plugin, self.live_input, self.midi = plugin, live, Midi()
            self._lock, self._mode, self._paused = threading.Lock(), None, False
            self.position, self.recorder, self.stream_info = 0, Recorder(), {'rate': 48000}

        def stop(self):
            self._mode = None

        def record_off(self):
            self.recorder.want = False
            calls.append('record_off')

        def instrument(self, settings):
            if settings.get('fail_monitor'):
                raise RuntimeError('monitor failed')
            self._mode = 'instrument'

        def reconfigure(self, settings):
            if settings.get('fail_reconf'):
                raise RuntimeError('reconf failed')
            calls.append(('reconfigure', settings))

    monkeypatch.setattr(patcher_engine.host_worker, '_LiveInput', Live)
    monkeypatch.setattr(patcher_engine.host_worker, 'Player', Player)
    monkeypatch.setattr(browser_audio._router, 'notify', lambda: calls.append('notify'))
    monkeypatch.setattr(playground_audio, 'on_record', lambda payload: calls.append(('on_record', payload)))
    return calls


def test_engine_adapter_consume_monitor_reconfigure_midi_and_close(monkeypatch):
    calls = _fake_engine_env(monkeypatch)
    settings_box = {'val': {'rate': 48000}}
    g = default_graph()
    inst_node = {**_plugin('inst', 2, instrument=True),
                 'identity': {'path': 'synth.vst3', 'format': 'VST3', 'name': 'Synth'}}
    g['nodes'] += [inst_node, {'id': 'm1', 'kind': 'midi', 'device': 'dev1', 'channel': 'all'}]
    g['edges'] += [_edge('m1', 'inst', 'midi'), _edge('inst', 'output')]

    class FakeMidiInputs:
        def __init__(self, cb):
            self.cb = cb
            self.open_ids = []

        def open(self, wanted, reserved):
            self.open_ids = list(wanted)
            return {'open': list(wanted), 'failed': [], 'available': list(wanted)}

        def shutdown(self):
            calls.append('midi.shutdown')

    class FakeProxy:
        def __init__(self, is_inst=True, healthy=True):
            self.is_inst = is_inst
            self._healthy = healthy
            self.closed = 0
            self.waited = 0
            self.latency_samples = 0

        def prepare(self):
            return self.snapshot()

        def snapshot(self):
            return {'state': 'open', 'is_instrument': self.is_inst}

        def process(self, block, events, rate, transport=None):
            if self.is_inst and getattr(self, 'fail_panic', False):
                raise RuntimeError('panic fail')
            return block

        def healthy(self):
            return self._healthy

        def close(self):
            self.closed += 1

        def wait_closed(self, timeout=2.0):
            self.waited += 1
            return True

    created = []
    monkeypatch.setattr('app.hosting.midi.MidiInputs', FakeMidiInputs)
    monkeypatch.setattr('app.hosting.midi.list_inputs', lambda: [{'id': 'dev1', 'name': 'Keys'}])
    monkeypatch.setattr(plugin_host, '_midi_settings', lambda: {'reserved': [], 'block_pitchbend': False})
    monkeypatch.setattr(plugin_host, '_release_midi', lambda: None)
    monkeypatch.setattr(plugin_host, 'open_graph_instance', lambda *a, **kw: created.append(FakeProxy()) or created[-1])

    engine = patcher_engine.Engine(g, settings=lambda: settings_box['val'])
    try:
        for _ in range(100):
            if 'inst' in engine.proxies:
                break
            time.sleep(0.005)
        assert 'inst' in engine.proxies

        # MIDI drain + monitor consume + file recording consume + record_off
        engine._on_midi(b'\x90\x3c\x7f', time.perf_counter(), 'dev1')
        drained = engine.drain_midi(48000, 16)
        assert 'dev1' in drained

        analysis_tap.set_patcher_active(True)
        out = np.ones((2, 16), dtype=np.float32) * 0.25
        engine._record_report_at = 0.0
        engine.adapter.graph_consume((out, None), out, 48000, 0.5)
        engine.adapter.graph_consume_monitor((out, None), out, 48000)
        assert engine.player.recorder.writes == [(24000, 16)]
        assert engine.adapter.graph_flush_frames >= 0
        engine.adapter.graph_consume_tail((out, None), 48000)
        engine.record_off()

        # Adapter events
        engine.adapter.graph_event('error', {'message': 'device lost'})
        assert engine.errors['playback'] == 'device lost'
        engine.adapter.graph_event('record', {'on': False})
        engine.source = 'audio'
        engine.adapter.graph_event('file_ended', {'finished': True})
        assert engine.source is None

        # Reconfigure success and failure, _start_monitor failure
        engine.reconfigure_audio()
        settings_box['val'] = {'fail_reconf': True, 'fail_monitor': True}
        engine.reconfigure_audio()
        assert engine.errors['playback'] == 'reconf failed'
        engine.player._mode = None
        engine._start_monitor()
        assert engine.errors['monitor'] == 'monitor failed'

        # stop(restart=True)
        settings_box['val'] = {'rate': 48000}
        engine.stop(restart=True)

        # status() MIDI poll success and error
        engine._midi_checked = 0.0
        st = engine.status()
        assert st['midi']['missing'] == []
        monkeypatch.setattr('app.hosting.midi.list_inputs', lambda: (_ for _ in ()).throw(OSError('midi err')))
        engine._midi_checked = 0.0
        assert engine.status()['midi']['error'] == 'midi err'

        # Unhealthy proxy -> _reconcile_workers removes it and sets cooldown; cooldown blocks immediate reopen
        created[0]._healthy = False
        engine._reconcile_workers()
        assert 'inst' not in engine.proxies
        assert 'inst' in engine._crash_cooldown
        engine._start_instances({'inst': g['nodes'][4]})
        assert 'inst' not in engine.loading

        # _panic error capture
        p_err = FakeProxy()
        p_err.fail_panic = True
        engine.proxies['inst'] = p_err
        engine._panic()
        assert engine.errors['inst'] == 'panic fail'

        # _prepare error paths: mismatch & stale proxy
        stale_proxy = FakeProxy(is_inst=False)
        engine.loading['inst'] = stale_proxy
        engine._prepare('inst', stale_proxy)
        assert 'does not match' in engine.errors['inst']

        orphan_proxy = FakeProxy()
        engine.loading['inst'] = FakeProxy()
        engine._prepare('inst', orphan_proxy)
        assert orphan_proxy.closed == 1

        # _cancel_loading & _start_instances exception
        engine.loading['other'] = FakeProxy()
        g_no_midi = default_graph()
        engine.update(g_no_midi)
        assert 'other' not in engine.loading

        monkeypatch.setattr(plugin_host, 'open_graph_instance', lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('spawn fail')))
        engine._start_instances({'bad_spawn': {'id': 'bad_spawn', 'kind': 'plugin', 'identity': {'path': 'a', 'format': 'VST3'}}})
        assert engine.errors['bad_spawn'] == 'spawn fail'
        engine.loading['live'] = created[0]
    finally:
        engine.close()
        analysis_tap.set_patcher_active(False)

    # After close: update and _reconcile_workers are no-ops, wait_closed was called
    engine.update(default_graph())
    engine._reconcile_workers()
    assert any(p.waited >= 1 for p in created)


# ---------------------------------------------------------------- patcher_service endpoints & snapshot branches

def test_service_snapshot_validation_editor_instances_presets_and_mode(monkeypatch, tmp_path):
    class Proxy:
        def __init__(self):
            self.hwnd = 777
            self.fail_capture = False

        def snapshot(self):
            return {'editor_hwnd': self.hwnd, 'editor_width': 400, 'editor_height': 300, 'editor_hidden': False}

        def capture(self, target, dest=None):
            if self.fail_capture:
                raise RuntimeError('capture failed')
            if dest:
                with open(dest, 'wb') as f:
                    f.write(b'PNG')
                return dest
            return 'C:/layout.json'

    class Engine:
        def __init__(self):
            self.instances = {'p_open': 101}
            self.loading = {}
            self.errors = {'p_err': 'worker died'}
            self.proxies = {'p_open': Proxy()}
            self.midi_status = {'failed': [{'id': 'bad_dev', 'error': 'busy'}], 'missing': ['gone_dev']}
            self.render_lock = threading.RLock()
            self.adapter = SimpleNamespace(runtime=SimpleNamespace(errors={'p_rt': 'rt boom'}))
            self.stopped = False
            self.closed = False

        def update(self, graph):
            self._graph = graph

        def status(self):
            return {'processing_available': True, 'playing': False, 'source': None, 'error': None}

        def stop(self):
            self.stopped = True

        def close(self):
            self.closed = True

        def reset_instances(self):
            pass

    engine = Engine()
    rows = {
        1: {'id': 1, 'host_path': 'fx.vst3', 'format': 'VST3', 'name': 'FX', 'plugin_type': 'effect'},
        2: {'id': 2, 'host_path': 'fx_moved.vst3', 'format': 'VST3', 'name': 'FX Moved', 'plugin_type': 'effect'},
        3: {'id': 3, 'host_path': 'native.fst', 'format': 'FL-NATIVE', 'name': 'Native', 'plugin_type': 'effect'},
    }
    c = _service_client(monkeypatch, tmp_path, engine=engine, rows=rows)
    monkeypatch.setattr(plugin_host, '_midi_settings', lambda: {'reserved': ['VEXT Control']})
    monkeypatch.setattr('app.hosting.midi.list_inputs', lambda: [{'id': 'ctrl-id', 'name': 'VEXT Control'}])

    # Snapshot node branches (open, loading/cooldown, engine error, runtime error, missing, unavailable, midi failed/missing)
    g = default_graph()
    g['nodes'] += [
        _plugin('p_open', 1),
        _plugin('p_cool', 1),
        _plugin('p_err', 1),
        _plugin('p_rt', 1),
        _plugin('p_miss', 999),
        _plugin('p_unavail', 3),
        {'id': 'm_fail', 'kind': 'midi', 'device': 'bad_dev', 'channel': 'all'},
        {'id': 'm_miss', 'kind': 'midi', 'device': 'gone_dev', 'channel': 'all'},
    ]
    assert c.put('/api/playground/patcher/graph', json=g).status_code == 200
    by_id = {n['id']: n for n in c.get('/api/playground/patcher').json()['graph']['nodes']}
    assert by_id['p_open']['status'] == 'open' and by_id['p_open']['editor_hwnd'] == 777
    assert by_id['p_cool']['status'] == 'loading'
    assert by_id['p_err']['status'] == 'error' and by_id['p_err']['error'] == 'worker died'
    assert by_id['p_rt']['status'] == 'error' and by_id['p_rt']['error'] == 'rt boom'
    assert by_id['p_miss']['status'] == 'missing'
    assert by_id['p_unavail']['status'] == 'unavailable'
    assert by_id['m_fail']['status'] == 'error' and by_id['m_fail']['error'] == 'busy'
    assert by_id['m_miss']['status'] == 'error' and 'disconnected' in by_id['m_miss']['error']

    # Reserved MIDI port rejected
    assert c.post('/api/playground/patcher/nodes', json={'id': 'm_res', 'kind': 'midi', 'device': 'ctrl-id'}).status_code == 400

    # Identity fallback by catalog scan and identity mismatch error
    fallback_g = copy.deepcopy(default_graph())
    fallback_g['nodes'].append({'id': 'p_fb', 'kind': 'plugin', 'plugin_id': 999,
                                'identity': {'path': 'fx_moved.vst3', 'format': 'VST3', 'name': 'FX Moved'}})
    res_fb = c.put('/api/playground/patcher/graph', json=fallback_g)
    assert res_fb.json()['graph']['nodes'][-1]['plugin_id'] == 2

    mismatch_g = copy.deepcopy(default_graph())
    mismatch_g['nodes'].append({'id': 'p_mm', 'kind': 'plugin', 'plugin_id': 1,
                                'identity': {'path': 'other.vst3', 'format': 'VST3', 'name': 'Other'}})
    res_mm = c.put('/api/playground/patcher/graph', json=mismatch_g)
    assert res_mm.json()['graph']['nodes'][-1]['status'] == 'missing'

    # Restore p_open for editor & instance endpoints
    c.put('/api/playground/patcher/graph', json={**default_graph(), 'nodes': [*default_graph()['nodes'], _plugin('p_open', 1)]})
    assert c.post('/api/playground/patcher/nodes/p_open/editor').status_code == 200
    engine.proxies['p_open'].hwnd = None
    assert c.post('/api/playground/patcher/nodes/p_open/editor').status_code == 409
    assert c.post('/api/playground/patcher/nodes/input/editor').status_code == 409

    assert c.get('/api/playground/patcher/instances/101/host').status_code == 200
    assert c.get('/api/playground/patcher/instances/999/host').status_code == 404
    assert c.post('/api/playground/patcher/instances/101/host/gain', json={'in_db': -6, 'out_db': -60}).status_code == 200
    assert c.post('/api/playground/patcher/instances/101/host/gain', json={'auto_balance': True}).status_code == 409
    assert c.post('/api/playground/patcher/instances/101/host/gain', json={'in_db': 'nan'}).status_code == 400
    assert c.post('/api/playground/patcher/instances/101/host/bypass', json={'on': True}).json()['bypass'] is True

    monkeypatch.setattr('app.pictures.set_picture', lambda *a, **kw: None)
    monkeypatch.setattr(plugin_host, 'image_path', lambda p: '/img/fx.png')
    assert c.post('/api/playground/patcher/instances/101/host/capture', json={'target': 'picture'}).status_code == 200
    assert c.post('/api/playground/patcher/instances/101/host/capture', json={'target': 'file'}).status_code == 200
    assert c.post('/api/playground/patcher/instances/101/host/capture', json={'target': 'bad'}).status_code == 400
    engine.proxies['p_open'].fail_capture = True
    assert c.post('/api/playground/patcher/instances/101/host/capture', json={'target': 'picture'}).status_code == 409

    # Add/splice/delete/edge error branches
    assert c.post('/api/playground/patcher/nodes', json={'kind': 'bad'}).status_code == 400
    assert c.post('/api/playground/patcher/splice', json={'edge_id': '', 'node': {}}).status_code == 422
    assert c.post('/api/playground/patcher/splice', json={'edge_id': 'dry-output', 'node': {'kind': 'bad'}}).status_code == 422
    assert c.delete('/api/playground/patcher/nodes/input').status_code == 400
    assert c.delete('/api/playground/patcher/edges/dry-output').status_code == 200
    assert c.delete('/api/playground/patcher/edges/dry-output').status_code == 404

    # Presets list/errors
    assert c.get('/api/playground/patcher/presets').json() == {'presets': []}
    assert c.post('/api/playground/patcher/presets/bad:name').status_code == 400
    assert c.post('/api/playground/patcher/presets/missing/load').status_code == 404
    (tmp_path / 'presets').mkdir(parents=True, exist_ok=True)
    (tmp_path / 'presets' / 'corrupt.json').write_text('{not json', encoding='utf-8')
    assert c.post('/api/playground/patcher/presets/corrupt/load').status_code == 400
    monkeypatch.setattr(svc, '_atomic', lambda *a: (_ for _ in ()).throw(OSError('disk full')))
    assert c.post('/api/playground/patcher/presets/ok').status_code == 400

    # Shutdown with active engine + mode switch error
    svc.shutdown()
    assert engine.stopped and engine.closed

    assert c.post('/api/playground/patcher/mode', json={'mode': 'invalid'}).status_code == 400
    monkeypatch.setattr(plugin_host, '_sessions', {1: object()})
    monkeypatch.setattr(plugin_host, 'stop', lambda key: None)
    monkeypatch.setattr(plugin_host, '_session', lambda key: SimpleNamespace(command=lambda *a, **kw: (_ for _ in ()).throw(plugin_host.HostError('x'))))
    monkeypatch.setattr('app.signal_live.close', lambda: None)
    monkeypatch.setattr('app.patcher_engine.Engine', lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('engine init fail')))
    assert c.post('/api/playground/patcher/mode', json={'mode': 'patcher'}).status_code == 409


# ---------------------------------------------------------------- web._patcher_signal_live without patcher_service arg

def test_web_patcher_signal_live_no_unused_param(monkeypatch):
    calls = []

    class Thread:
        def __init__(self, target, daemon):
            calls.append(('thread', target, daemon))

        def start(self):
            calls.append('start')

    engine = SimpleNamespace(
        settings={'rate': 48000},
        source='signal',
        stop=lambda: calls.append('stop'),
        _start_monitor=lambda: None,
        required_loading=lambda: False,
        broadcast_transport=lambda: None,
        player=SimpleNamespace(_mode=None, stream_info={'rate': 48000}, signal=lambda p, s: calls.append(('signal', p))),
        adapter=SimpleNamespace(set_transport=lambda **kw: calls.append(('transport', kw))),
        status=lambda: {'playing': True, 'source': 'signal', 'position_s': 0.0, 'error': None},
    )
    monkeypatch.setattr(svc, 'active_engine', lambda: engine)
    monkeypatch.setattr(web, '_playback_settings', lambda: {'rate': 48000})
    monkeypatch.setattr(web.threading, 'Thread', Thread)

    res_on = web.pg_signal_live(web.SignalLiveBody(on=True, patch={'wave': 'sine'}))
    assert res_on['through'] == 'Patcher' and ('signal', {'wave': 'sine'}) in calls

    res_off = web.pg_signal_live(web.SignalLiveBody(on=False))
    assert 'stop' in calls and 'start' in calls and res_off['through'] == 'Patcher'

    engine.required_loading = lambda: True
    with pytest.raises(HTTPException) as exc:
        web.pg_signal_live(web.SignalLiveBody(on=True, patch={}))
    assert exc.value.status_code == 409 and exc.value.detail == 'Wait for patch plugins to load'
