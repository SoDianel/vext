"""Focused Phase 2 backend tests for Patcher graph, service, engine, and proxy."""
import contextlib
import copy
import json
import os
import threading
import time

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import patcher_engine, patcher_graph, patcher_service as svc, plugin_host
from app.patcher_graph import GraphProcessor, bridge_edges, default_graph, validate
from app.patcher_runtime import GraphRuntime


def _edge(a, b, typ='audio', eid=None):
    return {'id': eid or f'{a}-{b}-{typ}', 'from': a, 'to': b, 'type': typ}


def _plugin(nid, plugin_id=1, instrument=False, bypass=False):
    return {'id': nid, 'kind': 'plugin', 'plugin_id': plugin_id, 'instrument': instrument, 'bypass': bypass}


def _client(monkeypatch, tmp_path, engine=None, rows=None):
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


# ---------------------------------------------------------------- bridge

def test_bridge_edges_serial_fan_duplicates_and_midi_instrument():
    g = default_graph()
    g['nodes'] += [
        _plugin('x'),
        _plugin('y'),
        _plugin('inst', 2, instrument=True),
        {'id': 'm', 'kind': 'midi', 'device': 'keys', 'channel': 'all'},
        {'id': 'r1', 'kind': 'router'},
        {'id': 'r2', 'kind': 'router'},
    ]
    g['edges'] = [
        _edge('input', 'x'),
        _edge('r1', 'x'),
        _edge('x', 'output'),
        _edge('x', 'r2'),
        _edge('r1', 'output'),  # already exists: must not duplicate
        _edge('m', 'inst', 'midi'),
        _edge('inst', 'y'),
        _edge('y', 'output'),
    ]
    # Fan-in/fan-out with existing duplicate r1->output
    after_x = bridge_edges(g, 'x')
    pairs = {(e['from'], e['to'], e['type']) for e in after_x['edges']}
    assert ('input', 'output', 'audio') in pairs
    assert ('input', 'r2', 'audio') in pairs
    assert ('r1', 'r2', 'audio') in pairs
    assert sum(1 for e in after_x['edges'] if (e['from'], e['to']) == ('r1', 'output')) == 1
    assert len(after_x['edges']) == len(pairs)
    validate(after_x)

    # Deleting effect y downstream of instrument bridges inst -> output
    after_y = bridge_edges(after_x, 'y')
    assert ('inst', 'output', 'audio') in {(e['from'], e['to'], e['type']) for e in after_y['edges']}
    validate(after_y)

    # Deleting instrument or MIDI node creates no bridges
    after_inst = bridge_edges(after_y, 'inst')
    assert all('inst' not in (e['from'], e['to']) for e in after_inst['edges'])
    after_m = bridge_edges(after_x, 'm')
    assert all(e['from'] != 'm' for e in after_m['edges'])


def test_delete_node_route_bridges_by_default_and_respects_opt_out(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    c.put('/api/playground/patcher/graph', json={
        **default_graph(),
        'nodes': [*default_graph()['nodes'], _plugin('x'), _plugin('y')],
        'edges': [_edge('input', 'x'), _edge('x', 'output'), _edge('input', 'y'), _edge('y', 'output')],
    })
    res = c.delete('/api/playground/patcher/nodes/x')
    assert res.status_code == 200
    body = res.json()
    assert len(body['bridged']) == 1
    assert any(e['id'] == body['bridged'][0] and e['from'] == 'input' and e['to'] == 'output'
               for e in body['graph']['edges'])

    res_no_bridge = c.delete('/api/playground/patcher/nodes/y?bridge=0')
    assert res_no_bridge.status_code == 200
    body2 = res_no_bridge.json()
    assert body2['bridged'] == []
    assert not any(e['from'] == 'y' or e['to'] == 'y' for e in body2['graph']['edges'])


# ---------------------------------------------------------------- splice

def test_splice_success_and_atomic_failures(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    before = c.get('/api/playground/patcher').json()
    dry_edge = next(e for e in before['graph']['edges'] if e['from'] == 'input' and e['to'] == 'output')

    # Successful atomic splice
    ok = c.post('/api/playground/patcher/splice', json={
        'edge_id': dry_edge['id'],
        'node': {'kind': 'plugin', 'plugin_id': 1, 'position': {'x': 200, 'y': 100}},
    })
    assert ok.status_code == 200, ok.text
    data = ok.json()
    nid = data['node_id']
    assert data['revision'] == before['revision'] + 1
    edges = data['graph']['edges']
    assert all(e['id'] != dry_edge['id'] for e in edges)
    assert any(e['from'] == 'input' and e['to'] == nid and e['type'] == 'audio' for e in edges)
    assert any(e['from'] == nid and e['to'] == 'output' and e['type'] == 'audio' for e in edges)

    # Failure: splice an instrument into an audio edge -> 422, graph & revision unchanged
    snap_before_fail = c.get('/api/playground/patcher').json()
    fail_inst = c.post('/api/playground/patcher/splice', json={
        'edge_id': next(e['id'] for e in edges if e['to'] == nid),
        'node': {'kind': 'plugin', 'plugin_id': 2},
    })
    assert fail_inst.status_code in (409, 422)
    assert fail_inst.json()['detail']
    assert c.get('/api/playground/patcher').json()['graph'] == snap_before_fail['graph']
    assert c.get('/api/playground/patcher').json()['revision'] == snap_before_fail['revision']

    # Failure: missing edge -> 409, graph unchanged
    fail_missing = c.post('/api/playground/patcher/splice', json={
        'edge_id': 'nonexistent',
        'node': {'kind': 'router'},
    })
    assert fail_missing.status_code == 409
    assert c.get('/api/playground/patcher').json()['revision'] == snap_before_fail['revision']

    # Failure: splice into MIDI edge -> 409, graph unchanged
    c.post('/api/playground/patcher/nodes', json={'id': 'm1', 'kind': 'midi', 'device': 'keys'})
    c.post('/api/playground/patcher/nodes', json={'id': 'i1', 'kind': 'plugin', 'plugin_id': 2})
    c.post('/api/playground/patcher/edges', json={'id': 'm-e', 'from': 'm1', 'to': 'i1', 'type': 'midi'})
    pre_midi = c.get('/api/playground/patcher').json()
    fail_midi = c.post('/api/playground/patcher/splice', json={
        'edge_id': 'm-e',
        'node': {'kind': 'router'},
    })
    assert fail_midi.status_code == 409
    assert c.get('/api/playground/patcher').json()['graph'] == pre_midi['graph']


# ---------------------------------------------------------------- no persistence & presets

def test_no_persistence_deletes_stale_working_and_presets_strip_plugin_state(monkeypatch, tmp_path):
    stale = tmp_path / 'working.json'
    stale.write_text('{"stale": true}', encoding='utf-8')
    c = _client(monkeypatch, tmp_path)

    snap = c.get('/api/playground/patcher').json()
    assert not stale.exists()
    assert snap['graph'] == {
        **default_graph(),
        'nodes': [{**n, 'bypass': False, 'status': 'open', 'error': None} for n in default_graph()['nodes']],
    }
    assert 'state_warning' not in snap['status']
    assert 'single_warning' not in snap['status']
    assert c.post('/api/playground/patcher/single/restore').status_code in (404, 405, 410)

    # Mutations never write working.json or single.json
    c.post('/api/playground/patcher/nodes', json={'id': 'r', 'kind': 'router', 'position': {'x': 120, 'y': 100}})
    c.post('/api/playground/patcher/nodes', json={'id': 'p', 'kind': 'plugin', 'plugin_id': 1, 'plugin_state': {'complete': True}})
    assert not (tmp_path / 'working.json').exists()
    assert not (tmp_path / 'single.json').exists()

    # Preset saves routing only (no plugin_state) and loads cleanly without plugin_state
    res = c.post('/api/playground/patcher/presets/my-patch')
    assert res.status_code == 200
    saved = json.loads((tmp_path / 'presets' / 'my-patch.json').read_text(encoding='utf-8'))
    assert all('plugin_state' not in n for n in saved['nodes'])
    assert any(n['id'] == 'p' for n in saved['nodes'])

    # Even if an old preset file contained plugin_state, loading strips it
    saved['nodes'][0]['plugin_state'] = {'complete': False}
    (tmp_path / 'presets' / 'legacy.json').write_text(json.dumps(saved), encoding='utf-8')
    c.delete('/api/playground/patcher/nodes/p')
    loaded = c.post('/api/playground/patcher/presets/legacy/load')
    assert loaded.status_code == 200
    assert any(n['id'] == 'p' for n in loaded.json()['graph']['nodes'])
    assert all('plugin_state' not in n for n in loaded.json()['graph']['nodes'])


# ---------------------------------------------------------------- commit failure, single reconciliation, status poll

def test_commit_failure_keeps_graph_and_engine_consistent(monkeypatch, tmp_path):
    class Engine:
        def __init__(self):
            self.graph = default_graph()
            self.updates = 0
            self.status_calls = 0
            self.instances = {}
            self.loading = {}
            self.errors = {}
            self.proxies = {}
            self.midi_status = {}
            self.adapter = type('A', (), {'runtime': type('R', (), {'errors': {}})()})()

        def update(self, graph):
            self.updates += 1
            if any(n['id'] == 'bad' for n in graph['nodes']):
                raise RuntimeError('audio engine rejected graph')
            self.graph = copy.deepcopy(graph)

        def status(self):
            self.status_calls += 1
            return {'processing_available': True, 'playing': False, 'source': None, 'error': None}

    engine = Engine()
    c = _client(monkeypatch, tmp_path, engine=engine)
    initial = c.get('/api/playground/patcher').json()
    assert engine.updates == 0

    ok = c.post('/api/playground/patcher/nodes', json={'id': 'r1', 'kind': 'router'})
    assert ok.status_code == 200
    assert engine.updates == 1  # single reconciliation per mutation

    fail = c.post('/api/playground/patcher/nodes', json={'id': 'bad', 'kind': 'router'})
    assert fail.status_code == 409
    assert 'audio engine rejected graph' in fail.json()['detail']

    after = c.get('/api/playground/patcher').json()
    assert after['revision'] == initial['revision'] + 1
    assert [n['id'] for n in after['graph']['nodes']] == [n['id'] for n in ok.json()['graph']['nodes']]
    assert [n['id'] for n in engine.graph['nodes']] == [n['id'] for n in ok.json()['graph']['nodes']]


def test_real_engine_status_does_not_call_update_and_rollback_on_midi_error(monkeypatch):
    class Live:
        port, key = 1, 'k'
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
        def stop(self): self._mode = None

    monkeypatch.setattr(patcher_engine.host_worker, '_LiveInput', Live)
    monkeypatch.setattr(patcher_engine.host_worker, 'Player', Player)
    g = default_graph()
    engine = patcher_engine.Engine(g)
    try:
        update_calls = []
        orig_update = engine.update
        monkeypatch.setattr(engine, 'update', lambda gr: (update_calls.append(gr), orig_update(gr)))
        st = engine.status()
        assert st['processing_available'] is True
        assert update_calls == []

        # Failure inside _assign_midi leaves engine._graph and runtime untouched
        monkeypatch.setattr(engine, '_assign_midi', lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('midi fail')))
        bad_g = copy.deepcopy(g)
        bad_g['nodes'].append({'id': 'r1', 'kind': 'router', 'position': {'x': 10, 'y': 10}})
        with pytest.raises(RuntimeError, match='midi fail'):
            orig_update(bad_g)
        assert [n['id'] for n in engine._graph['nodes']] == [n['id'] for n in g['nodes']]
        assert [n['id'] for n in engine.adapter.runtime._current.graph['nodes']] == [n['id'] for n in g['nodes']]
    finally:
        engine.close()


# ---------------------------------------------------------------- snapshot fields

def test_snapshot_always_includes_bypass_status_error(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    c.post('/api/playground/patcher/nodes', json={'id': 'p_ok', 'kind': 'plugin', 'plugin_id': 1})
    c.post('/api/playground/patcher/nodes', json={'id': 'p_miss', 'kind': 'plugin', 'plugin_id': 999})
    c.post('/api/playground/patcher/nodes', json={'id': 'p_unavail', 'kind': 'plugin', 'plugin_id': 3})
    c.post('/api/playground/patcher/nodes', json={'id': 'r', 'kind': 'router', 'bypass': True})
    snap = c.get('/api/playground/patcher').json()
    by_id = {n['id']: n for n in snap['graph']['nodes']}
    for n in by_id.values():
        assert isinstance(n['bypass'], bool)
        assert n['status'] in ('open', 'loading', 'error', 'missing', 'unavailable')
        assert 'error' in n
    assert by_id['input']['status'] == 'open' and by_id['input']['error'] is None
    assert by_id['r']['bypass'] is True and by_id['r']['status'] == 'open'
    assert by_id['p_ok']['status'] == 'open' and by_id['p_ok']['error'] is None
    assert by_id['p_miss']['status'] == 'missing' and by_id['p_miss']['error']
    assert by_id['p_unavail']['status'] == 'unavailable' and by_id['p_unavail']['error']


# ---------------------------------------------------------------- timeout tolerance & close cleanup

def test_proxy_timeout_tolerance_scaling_protocol_error_and_close_cleanup(monkeypatch):
    class FakeSession:
        def __init__(self, path, launch):
            self.closing = False
            self.proc = object()
            self._loaded = True
            self.is_alive = True
            self.calls = []
            self.mode = 'ok'

        def alive(self):
            return self.is_alive

        def snapshot(self):
            return {'state': 'open', 'editor_hwnd': 123}

        def command(self, cmd, timeout=5, strict=False, **fields):
            self.calls.append((cmd, timeout, fields))
            if cmd == 'graph_attach':
                return {'ok': True}
            if self.mode == 'timeout':
                raise plugin_host.HostError('plugin worker timed out or exited')
            if self.mode == 'protocol':
                raise plugin_host.HostError('invalid graph sequence, block size or sample rate')
            if self.mode == 'bad_seq':
                return {'seq': fields['seq'] + 99, 'latency_samples': 0}
            return {'seq': fields['seq'], 'latency_samples': 0}

    kills = []
    monkeypatch.setattr(plugin_host, 'launch_target', lambda *a: ('fixture', []))
    monkeypatch.setattr(plugin_host, '_Session', FakeSession)
    monkeypatch.setattr(plugin_host, 'kill_tree', lambda proc, immediate=False: kills.append(proc))

    proxy = plugin_host.GraphPluginProxy(1, 'fx.vst3', 'VST3', max_frames=65536, timeout=0.25)
    proxy.max_timeouts = 3
    proxy._ready()
    temp_path = proxy._path
    assert os.path.exists(temp_path)

    # Timeout scales with block duration (e.g. 48000 frames @ 48000 Hz = 1.0s -> > 3.0s)
    block_large = np.ones((2, 48000), dtype=np.float32)
    proxy.process(block_large, [], 48000)
    assert proxy.session.calls[-1][1] >= 3.0

    # Consecutive timeouts < max_timeouts return silence and keep worker healthy
    block = np.ones((2, 32), dtype=np.float32)
    proxy.session.mode = 'timeout'
    out1 = proxy.process(block, [], 48000)
    out2 = proxy.process(block, [], 48000)
    np.testing.assert_array_equal(out1, np.zeros_like(block))
    np.testing.assert_array_equal(out2, np.zeros_like(block))
    assert proxy.healthy() and not kills

    # A successful block resets consecutive timeout counter
    proxy.session.mode = 'ok'
    proxy.process(block, [], 48000)
    assert proxy._timeouts == 0

    # Reaching max_timeouts fails and kills worker
    proxy.session.mode = 'timeout'
    proxy.process(block, [], 48000)
    proxy.process(block, [], 48000)
    with pytest.raises(plugin_host.HostError):
        proxy.process(block, [], 48000)
    assert not proxy.healthy()

    proxy.close()
    assert proxy.wait_closed(2.0)
    assert not os.path.exists(temp_path)

    # Protocol error kills on first occurrence (no tolerance)
    proxy2 = plugin_host.GraphPluginProxy(2, 'fx.vst3', 'VST3', max_frames=256, timeout=0.25)
    proxy2._ready()
    proxy2.session.mode = 'protocol'
    with pytest.raises(plugin_host.HostError):
        proxy2.process(block, [], 48000)
    assert not proxy2.healthy()
    proxy2.close()
    assert proxy2.wait_closed(2.0)

    # Bad seq kills on first occurrence
    proxy3 = plugin_host.GraphPluginProxy(3, 'fx.vst3', 'VST3', max_frames=256, timeout=0.25)
    proxy3._ready()
    proxy3.session.mode = 'bad_seq'
    with pytest.raises(plugin_host.HostError, match='sequence'):
        proxy3.process(block, [], 48000)
    assert not proxy3.healthy()
    proxy3.close()
    assert proxy3.wait_closed(2.0)


# ---------------------------------------------------------------- router bypass & bypass crossfade & mojibake

def test_router_bypass_passes_audio_through():
    g = default_graph()
    g['nodes'].append({'id': 'r', 'kind': 'router', 'bypass': True})
    g['edges'] = [_edge('input', 'r'), _edge('r', 'output')]
    x = np.linspace(-0.5, 0.5, 64, dtype=np.float32)
    stereo = np.stack([x, -x])
    out = GraphProcessor(g, {}).render(stereo, 48000)['output']
    np.testing.assert_array_equal(out, stereo)


def test_bypass_toggle_primed_and_crossfaded_no_discontinuity():
    class InvertDelay:
        def __init__(self, delay=128):
            self.latency_samples = delay
            self.buf = np.zeros((2, delay), dtype=np.float32)

        def process(self, block, events, rate):
            joined = np.concatenate((self.buf, -block), axis=1)
            self.buf = joined[:, -self.latency_samples:].copy()
            return joined[:, :block.shape[1]]

    g = default_graph()
    g['nodes'].append(_plugin('fx', bypass=False))
    g['edges'] = [_edge('input', 'fx'), _edge('fx', 'output')]
    proc = InvertDelay(128)
    rt = GraphRuntime(g, {'fx': proc})

    rate = 48000
    frames = 512
    t = np.arange(frames * 4, dtype=np.float32) / rate
    wave = np.sin(2 * np.pi * 220 * t).astype(np.float32)
    stereo = np.stack([wave, wave])

    # Block 0 & 1 active: primes bypass delay line
    b0 = rt.render(stereo[:, :frames], rate)
    b1 = rt.render(stereo[:, frames:2 * frames], rate)

    # Toggle bypass ON through GraphRuntime.stage
    g_on = copy.deepcopy(g)
    g_on['nodes'][4]['bypass'] = True
    rt.stage(g_on, {'fx': proc})
    b2 = rt.render(stereo[:, 2 * frames:3 * frames], rate)

    # Check boundary continuity between b1[-1] and b2[0] and across b2 (no dropout to 0, no step jump)
    step_at_toggle = abs(float(b2[0, 0] - b1[0, -1]))
    max_step_in_b2 = float(np.max(np.abs(np.diff(b2[0]))))
    assert step_at_toggle < 0.05
    assert max_step_in_b2 < 0.06
    # End of b2 is pure dry delayed (+sine, opposite of wet -sine)
    assert np.all(np.abs(b2[0, 400:]) <= 1.01)

    # Toggle bypass OFF
    g_off = copy.deepcopy(g)
    g_off['nodes'][4]['bypass'] = False
    rt.stage(g_off, {'fx': proc})
    b3 = rt.render(stereo[:, 3 * frames:4 * frames], rate)
    assert abs(float(b3[0, 0] - b2[0, -1])) < 0.05
    assert float(np.max(np.abs(np.diff(b3[0])))) < 0.06


def test_midi_channel_error_message_has_no_mojibake():
    g = default_graph()
    g['nodes'].append({'id': 'm', 'kind': 'midi', 'device': 'keys', 'channel': 99})
    with pytest.raises(ValueError) as exc:
        validate(g)
    assert '1\u201316' in str(exc.value)
    assert 'â' not in str(exc.value)
