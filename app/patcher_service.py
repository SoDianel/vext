"""Patcher document service. Live processing is exposed only when connected."""
from __future__ import annotations
import copy
import contextlib
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import uuid

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from app.config import PROJECT_ROOT
from app import patcher_graph, db, plugin_host
from app.config import DB_PATH
from app.hosting import tempo_hint

WORKING_GRAPH_NAME = 'working.json'
SETTINGS_NAME = 'settings.json'

_EPHEMERAL_NODE_KEYS = (
    'instance_id', 'status', 'error', 'hwnd', 'pid',
    'editor_hwnd', 'editor_width', 'editor_height', 'editor_hidden', 'plugin_state',
)


router = APIRouter(prefix='/api/playground/patcher')
_lock = threading.RLock()
_root = Path(PROJECT_ROOT) / 'data' / 'patcher'
_graph = None
_mode = 'single'
_revision = 0
_engine = None


def _read_tempo():
    """The saved master tempo (data/patcher/settings.json); the default when there is none or it is unreadable."""
    try:
        saved = json.loads((_root / SETTINGS_NAME).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        saved = None
    value = tempo_hint.clamp_bpm(saved.get('tempo_bpm')) if isinstance(saved, dict) else None
    return value if value is not None else tempo_hint.DEFAULT_BPM


_tempo_bpm = _read_tempo()  # the Patcher's master tempo: applied to every graph instance


def _remove_stale_working_graph():
    with contextlib.suppress(OSError):
        (_root / WORKING_GRAPH_NAME).unlink(missing_ok=True)


_remove_stale_working_graph()


def _atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.patcher-', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _load():
    global _graph
    if _graph is None:
        _remove_stale_working_graph()
        _graph = patcher_graph.default_graph()


def _snapshot():
    _load()
    graph = copy.deepcopy(_graph)
    status = _engine.status() if _engine else {'processing_available': False, 'playing': False, 'source': None,
                                               'error': None}
    runtime_errors = _engine.adapter.runtime.errors if _engine else {}
    for node in graph['nodes']:
        _snapshot_node(node, runtime_errors)
    return {'mode': _mode, 'revision': _revision, 'graph': graph, 'status': status, 'single': None,
            'tempo_bpm': _tempo_bpm}


def _snapshot_node(node, runtime_errors):
    key = node['id']
    node['bypass'] = bool(node.get('bypass', False))
    if node.get('kind') == 'plugin':
        _snapshot_plugin_node(node, key, runtime_errors)
    else:
        node['error'] = runtime_errors.get(key)
        node['status'] = 'error' if node['error'] else 'open'
        _snapshot_midi_node(node)


def _snapshot_proxy_fields(node, key):
    proxy = _engine.proxies.get(key) or _engine.loading.get(key)
    if not proxy:
        return
    snap = proxy.snapshot()
    for field in ('editor_hwnd', 'editor_width', 'editor_height', 'editor_hidden'):
        node[field] = snap.get(field)


def _snapshot_plugin_node(node, key, runtime_errors):
    if _engine is None:
        if node.get('status') not in ('missing', 'unavailable', 'error'):
            node['status'], node['error'] = 'open', None
        else:
            node.setdefault('error', None)
        return
    if node.get('status') in ('missing', 'unavailable'):
        node.setdefault('error', None)
        return
    if key in _engine.instances:
        node['instance_id'] = _engine.instances[key]
        node['status'] = 'loading' if key in _engine.loading else 'open'
        node['error'] = None
        _snapshot_proxy_fields(node, key)
    else:
        node['status'], node['error'] = 'loading', None
    error = _engine.errors.get(key) or runtime_errors.get(key)
    if error:
        node['status'], node['error'] = 'error', error


def _snapshot_midi_node(node):
    if _engine and node.get('kind') == 'midi' and node.get('device'):
        device = node['device']
        failure = next((f.get('error') for f in _engine.midi_status.get('failed', []) if f.get('id') == device), None)
        if device in _engine.midi_status.get('missing', []):
            failure = 'MIDI device disconnected'
        if failure:
            node['status'], node['error'] = 'error', failure


def _validate_plugin_identity(node):
    with db.connect(DB_PATH) as conn:
        row = db.get_plugin(conn, node.get('plugin_id'))
        saved_identity = node.get('identity')
        def matches(candidate):
            return (candidate is not None and saved_identity and
                    os.path.normcase(candidate['host_path']) == os.path.normcase(saved_identity.get('path', '')) and
                    candidate['format'] == saved_identity.get('format') and
                    (candidate['name'] == saved_identity.get('name') if candidate['format'] == 'WAVES' else True))
        if saved_identity and not matches(row):
            row = next((candidate for candidate in db.catalog_plugins(conn) if matches(candidate)), None)
    if row is None:
        node['status'], node['error'] = 'missing', 'Plugin is missing from the catalog'
    else:
        node['plugin_id'] = row['id']
        identity = {'path': row['host_path'], 'format': row['format'], 'name': row['name']}
        if node.get('identity') and not matches(row):
            node['status'], node['error'] = 'missing', 'Catalog identity changed; saved plugin was not substituted'
        else:
            node['identity'] = identity
            node['instrument'] = row['plugin_type'] == 'synth'
            if row['format'] not in plugin_host.HOSTABLE_FORMATS:
                node['status'], node['error'] = 'unavailable', plugin_host._format_reason(row['format'])


def _validated(graph):
    try:
        graph = copy.deepcopy(graph)
        for node in graph.get('nodes', []):
            for runtime_key in _EPHEMERAL_NODE_KEYS:
                node.pop(runtime_key, None)
        reserved = {str(x).casefold() for x in plugin_host._midi_settings().get('reserved', [])}
        if any(n.get('kind') == 'midi' and n.get('device') for n in graph.get('nodes', [])):
            from app.hosting.midi import list_inputs
            reserved.update(d['id'].casefold() for d in list_inputs() if d['name'].casefold() in reserved)
        for node in graph.get('nodes', []):
            if node.get('kind') == 'midi' and str(node.get('device') or '').casefold() in reserved:
                raise ValueError('Reserved control MIDI ports cannot be used')
            if node.get('kind') == 'plugin':
                _validate_plugin_identity(node)
        patcher_graph.validate(graph)
    except (ValueError, TypeError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return graph


def _commit(graph):
    global _graph, _revision
    graph = _validated(graph)
    if _engine:
        try:
            _engine.update(copy.deepcopy(graph))
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(409, str(exc) or type(exc).__name__) from exc
    _graph = copy.deepcopy(graph)
    _revision += 1
    from app import analysis_tap
    analysis_tap.set_patcher_presence(_graph)
    return _snapshot()


def active_engine():
    return _engine if _mode == 'patcher' else None


def _transport_audio_source(body):
    from app import playground_audio
    which = body.get('which', 'source')
    if which == 'source':
        path, envelope, _duration = playground_audio.source_for_play()
        mix = None
        if body.get('with_recording'):
            mix = {'path': playground_audio.recording_for_play(),
                   'source': 0 if body.get('mute_source') else 1,
                   'recording': 0 if body.get('mute_recording') else 1}
    else:
        path, envelope, mix = playground_audio.recording_for_play(), None, None
    return path, envelope, mix


def _transport_play(engine, player, body) -> None:
    from app.web import _playback_settings
    source = body.get('source')
    if engine.required_loading():
        raise RuntimeError('Wait for patch plugins to load')
    engine.source = source
    engine.adapter.set_transport(position=body.get('start_s', 0) if source == 'audio' else 0)
    if source == 'browser':
        from app import browser_audio
        audio = _playback_settings()
        live_rate = browser_audio.active_rate() or int(audio.get('samplerate') or 48000)
        player.live(audio, live_rate)
        browser_audio._router.notify()
    elif source == 'audio':
        path, envelope, mix = _transport_audio_source(body)
        player.play(path, body.get('start_s', 0), _playback_settings(), envelope=envelope,
                    loop=body.get('loop'), until=body.get('until'), mix=mix)
    else:
        raise ValueError('Unknown source')


def _transport_record(engine, player, body) -> None:
    from app import playground_audio
    if body.get('on'):
        _path, _edits, duration = playground_audio.source_for_play()
        engine._record_frame = 0
        player.record_on(playground_audio.recording_path(), duration)
        playground_audio.on_record({'on': True, 'path': playground_audio.recording_path()})
    else:
        engine.record_off()


@router.post('/transport')
def transport(body: dict):
    with _lock:
        engine = active_engine()
        if engine is None:
            raise HTTPException(409, 'Patcher is not active')
        from app import playground_audio
        from app.web import _playback_settings
        action = body.get('action')
        source = body.get('source')
        player = engine.player
        try:
            _dispatch_transport(action, engine, player, body)
        except (OSError, RuntimeError, ValueError) as exc:
            if source == 'browser':
                from app import browser_audio
                browser_audio._router.notify()
            raise HTTPException(409, str(exc)) from exc
        engine.broadcast_transport()  # the graph instances get the play state now, not on the next block
        return _snapshot()


class PatcherTempoBody(BaseModel):
    bpm: float  # the Patcher's master tempo (BPM), clamped to 20..300


tempo_router = APIRouter(prefix='/api/patcher')


def _set_tempo(value):
    """Saves the master tempo, then applies it to the active engine (every graph instance, now and later)."""
    global _tempo_bpm
    with _lock:
        if value != _tempo_bpm:
            try:
                _atomic(_root / SETTINGS_NAME, {'tempo_bpm': value})
            except OSError as exc:
                raise HTTPException(409, str(exc)) from exc
            _tempo_bpm = value
        if _engine:
            _engine.set_tempo(value)
    return value


@tempo_router.post('/tempo')
def master_tempo(body: PatcherTempoBody):
    value = tempo_hint.clamp_bpm(body.bpm)
    if value is None:
        raise HTTPException(422, 'bpm must be a finite number')
    return {'ok': True, 'bpm': _set_tempo(value)}


def _node(graph, node_id):
    node = next((n for n in graph['nodes'] if n['id'] == node_id), None)
    if node is None:
        raise HTTPException(404, 'Node not found')
    return node


@router.get('')
def get_graph():
    with _lock:
        return _snapshot()


@router.put('/graph')
def put_graph(body: dict):
    with _lock:
        if 'graph' in body and body.get('revision') is not None and body['revision'] != _revision:
            raise HTTPException(409, 'Graph changed; refresh before applying this edit')
        return _commit(body.get('graph', body))


def shutdown():
    """Release the active device and workers at shutdown."""
    global _engine, _mode
    with _lock:
        if _engine:
            _engine.stop()
            _engine.close()
            _engine = None
        _mode = 'single'
        from app import analysis_tap
        analysis_tap.set_patcher_active(False)


def _stop_single_sessions():
    for key in list(plugin_host._sessions):
        try:
            plugin_host.stop(key)
            session = plugin_host._session(key)
            if session:
                session.command('midi_inputs', timeout=10, inputs=[], channel=0, reserved=[])
        except plugin_host.HostError:
            pass


@router.post('/mode')
def set_mode(body: dict):
    global _mode, _engine
    with _lock:
        mode = body.get('mode')
        if mode not in ('single', 'patcher'):
            raise HTTPException(400, 'Mode must be single or patcher')
        if mode != _mode:
            if mode == 'patcher':
                from app import browser_direct, signal_live, analysis_tap
                from app.patcher_engine import Engine
                browser_direct.stop_stream()
                signal_live.close()
                _stop_single_sessions()
                _load()
                _commit(_graph)
                try:
                    from app.web import _playback_settings
                    _engine = Engine(_graph, _playback_settings, tempo_bpm=_tempo_bpm)
                except Exception as exc:
                    raise HTTPException(409, str(exc)) from exc
                analysis_tap.set_patcher_active(True)
            else:
                from app import analysis_tap
                if _engine:
                    _engine.stop()
                    _engine.close()
                    _engine = None
                analysis_tap.set_patcher_active(False)
                plugin_host.apply_midi_settings()
            _mode = mode
            from app import browser_audio
            browser_audio._router.notify()
        return _snapshot()


def _prepare_new_node(payload):
    node = copy.deepcopy(payload)
    node.setdefault('id', uuid.uuid4().hex)
    node.setdefault('position', {'x': 0, 'y': 0})
    if node.get('kind') not in ('plugin', 'midi', 'router'):
        raise HTTPException(400, 'Only plugin, MIDI, and router nodes can be added')
    if node['kind'] == 'plugin':
        node.pop('instance_id', None)
    return node


@router.post('/nodes')
def add_node(body: dict):
    with _lock:
        _load()
        graph = copy.deepcopy(_graph)
        node = _prepare_new_node(body.get('node', body))
        graph['nodes'].append(node)
        return _commit(graph)


@router.post('/splice')
def splice_node(body: dict):
    with _lock:
        _load()
        edge_id = body.get('edge_id') if isinstance(body, dict) else None
        node_payload = body.get('node') if isinstance(body, dict) else None
        if not isinstance(edge_id, str) or not edge_id or not isinstance(node_payload, dict):
            raise HTTPException(422, 'edge_id and node are required')
        graph = copy.deepcopy(_graph)
        edge = next((e for e in graph['edges'] if e['id'] == edge_id), None)
        if edge is None:
            raise HTTPException(409, 'Edge not found')
        if edge.get('type') != 'audio':
            raise HTTPException(409, 'Only audio cables can be spliced')
        try:
            node = _prepare_new_node(node_payload)
        except HTTPException as exc:
            raise HTTPException(422, exc.detail) from exc
        idx = graph['edges'].index(edge)
        graph['edges'][idx:idx + 1] = [
            {'id': uuid.uuid4().hex, 'from': edge['from'], 'to': node['id'], 'type': 'audio'},
            {'id': uuid.uuid4().hex, 'from': node['id'], 'to': edge['to'], 'type': 'audio'},
        ]
        graph['nodes'].append(node)
        try:
            snapshot = _commit(graph)
        except HTTPException as exc:
            if exc.status_code == 400:
                raise HTTPException(422, exc.detail) from exc
            raise
        return {**snapshot, 'node_id': node['id']}


@router.delete('/nodes/{node_id}')
def delete_node(node_id: str, bridge: bool = True):
    with _lock:
        _load()
        graph = copy.deepcopy(_graph)
        node = _node(graph, node_id)
        if node['kind'] in patcher_graph.BUILTINS:
            raise HTTPException(400, 'Built-in nodes cannot be removed')
        if bridge:
            old_ids = {e['id'] for e in graph['edges']}
            graph = patcher_graph.bridge_edges(graph, node_id)
            bridged = [e['id'] for e in graph['edges'] if e['id'] not in old_ids]
        else:
            graph['nodes'].remove(node)
            graph['edges'] = [e for e in graph['edges'] if node_id not in (e['from'], e['to'])]
            bridged = []
        return {**_commit(graph), 'bridged': bridged}


@router.patch('/nodes/{node_id}/controls')
def update_node(node_id: str, body: dict):
    with _lock:
        _load()
        graph = copy.deepcopy(_graph)
        node = _node(graph, node_id)
        for name in ('position', 'gain', 'bypass', 'device', 'channel'):
            if name in body:
                node[name] = 'all' if name == 'channel' and body[name] is None else body[name]
        return _commit(graph)


@router.post('/nodes/{node_id}/editor')
def editor(node_id: str):
    with _lock:
        _load()
        _node(_graph, node_id)
        proxy = _engine.proxies.get(node_id) if _engine else None
        if not proxy:
            raise HTTPException(409, 'Plugin instance is not ready')
        if not proxy.snapshot().get('editor_hwnd'):
            raise HTTPException(409, 'Plugin editor is not ready')
        return _snapshot()


def _instance(instance_id):
    if not _engine:
        raise HTTPException(404, 'Patcher is not active')
    node_id = next((key for key, value in _engine.instances.items() if value == instance_id), None)
    proxy = _engine.proxies.get(node_id) if node_id else None
    if not proxy:
        raise HTTPException(404, 'Instance is not ready')
    return node_id, proxy


def _instance_state(node_id, proxy):
    node = _node(_graph, node_id)
    state = proxy.snapshot()
    to_db = lambda gain: max(-60.0, 20 * math.log10(max(0.001, float(gain))))
    state['gain'] = {'in_db': to_db(node.get('input_gain', 1)), 'out_db': to_db(node.get('gain', 1)),
                     'auto_balance': False, 'balance_db': 0, 'reduction_db': 0}
    state['bypass'] = bool(node.get('bypass'))
    return state


@router.get('/instances/{instance_id}/host')
def instance_host(instance_id: int):
    with _lock:
        node_id, proxy = _instance(instance_id)
        return _instance_state(node_id, proxy)


@router.post('/instances/{instance_id}/host/gain')
def instance_gain(instance_id: int, body: dict):
    with _lock:
        node_id, proxy = _instance(instance_id)
        if body.get('auto_balance'):
            raise HTTPException(409, 'Auto-balance is not supported in Patcher')
        graph = copy.deepcopy(_graph)
        node = _node(graph, node_id)
        for field, key in (('in_db', 'input_gain'), ('out_db', 'gain')):
            if body.get(field) is not None:
                value = float(body[field])
                if not math.isfinite(value):
                    raise HTTPException(400, 'Gain must be finite')
                node[key] = 10 ** (max(-60, min(12, value)) / 20) if value > -60 else 0
        _commit(graph)
        return _instance_state(node_id, proxy)


@router.post('/instances/{instance_id}/host/bypass')
def instance_bypass(instance_id: int, body: dict):
    with _lock:
        node_id, proxy = _instance(instance_id)
        graph = copy.deepcopy(_graph)
        _node(graph, node_id)['bypass'] = bool(body.get('on'))
        _commit(graph)
        return _instance_state(node_id, proxy)


@router.post('/instances/{instance_id}/host/capture')
def instance_capture(instance_id: int, body: dict | None = None):
    with _lock:
        node_id, proxy = _instance(instance_id)
        node = _node(_graph, node_id)
        target = (body or {}).get('target', 'picture')
        if target not in plugin_host.CAPTURE_TARGETS:
            raise HTTPException(400, 'Invalid capture target')
        try:
            if target != 'picture':
                with _engine.render_lock:
                    path = proxy.capture(target)
                return {'ok': True, 'path': path, 'catalogPluginId': node['plugin_id']}
            from app import pictures
            folder = Path(PROJECT_ROOT) / 'cache' / 'pictures' / 'capture-tmp'
            folder.mkdir(parents=True, exist_ok=True)
            tmp = folder / (uuid.uuid4().hex + '.png')
            try:
                with _engine.render_lock:
                    proxy.capture(target, str(tmp))
                with db.connect(DB_PATH) as conn:
                    pictures.set_picture(conn, node['identity']['path'], str(tmp), source='capture',
                                         owner_set=1, reason='capture')
            finally:
                tmp.unlink(missing_ok=True)
            return {'ok': True, 'path': plugin_host.image_path(node['identity']['path']),
                    'catalogPluginId': node['plugin_id']}
        except (RuntimeError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc


@router.post('/edges')
def add_edge(body: dict):
    with _lock:
        _load()
        graph = copy.deepcopy(_graph)
        edge = copy.deepcopy(body.get('edge', body))
        edge.setdefault('id', uuid.uuid4().hex)
        graph['edges'].append(edge)
        return _commit(graph)


@router.delete('/edges/{edge_id}')
def delete_edge(edge_id: str):
    with _lock:
        _load()
        graph = copy.deepcopy(_graph)
        old = len(graph['edges'])
        graph['edges'] = [e for e in graph['edges'] if e['id'] != edge_id]
        if len(graph['edges']) == old:
            raise HTTPException(404, 'Edge not found')
        return _commit(graph)


def _preset_path(name):
    if not name or name in ('.', '..') or any(c in name for c in '/\\:*?"<>|'):
        raise HTTPException(400, 'Invalid preset name')
    return _root / 'presets' / (name + '.json')


@router.get('/presets')
def presets():
    with _lock:
        folder = _root / 'presets'
        return {'presets': sorted(p.stem for p in folder.glob('*.json')) if folder.exists() else []}


@router.post('/presets/{name}')
def save_preset(name: str):
    with _lock:
        _load()
        graph = copy.deepcopy(_graph)
        for node in graph['nodes']:
            for key in _EPHEMERAL_NODE_KEYS:
                node.pop(key, None)
        try:
            _atomic(_preset_path(name), graph)
        except OSError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {'name': name, 'complete': True}


@router.post('/presets/{name}/load')
def load_preset(name: str):
    with _lock:
        try:
            graph = json.loads(_preset_path(name).read_text(encoding='utf-8'))
        except FileNotFoundError as exc:
            raise HTTPException(404, 'Preset not found') from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        graph = _validated(graph)
        if _engine:
            _engine.stop()
            _engine.reset_instances()
        return _commit(graph)


def _transport_stop(engine):
    engine.stop()
    if engine.settings:
        threading.Thread(target=engine._start_monitor, daemon=True).start()
    from app import browser_audio
    browser_audio._router.notify()




def _dispatch_transport(action, engine, player, body):
    if action == 'play':
        _transport_play(engine, player, body)
    elif action == 'stop':
        _transport_stop(engine)
    elif action == 'pause':
        player.pause()
    elif action == 'resume':
        player.resume()
    elif action == 'seek':
        player.seek(float(body.get('seconds', 0)))
    elif action == 'loop':
        player.set_loop(body.get('loop'))
    elif action == 'mix':
        player.set_mix(0 if body.get('mute_source') else 1, 0 if body.get('mute_recording') else 1)
    elif action == 'record':
        _transport_record(engine, player, body)
    else:
        raise ValueError('Unknown transport action')
