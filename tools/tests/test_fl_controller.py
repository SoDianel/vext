"""Exercise the actual controller with simulated FL APIs and no installed plugins."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-controller-tests-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from app import db, fl_launch, midi_protocol
from app.hosting import midi_output


@pytest.fixture(autouse=True)
def _no_real_fl_registry(monkeypatch):
    # Connection tests must never depend on this PC's FL MIDI registry rows.
    monkeypatch.setattr(fl_launch, 'fl_midi_binding', lambda device_name='VEXT': {'ok': False, 'state': 'unknown', 'fl_version': None, 'input': None, 'output': None, 'steps': []})


@pytest.fixture
def controller(tmp_path, monkeypatch):
    for name in ('channels', 'midi', 'mixer', 'plugins', 'ui'):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    source = fl_launch.SCRIPT
    spec = importlib.util.spec_from_file_location('fixture_controller', source)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.CONTROLLER_CONFIG = {'directory': str(tmp_path), 'secret': 'fixture'}
    mod.OnInit()
    return mod


def event(message):
    return types.SimpleNamespace(sysex=message, handled=False)


def request(command='ping'):
    return {'id': '1' * 32, 'secret': 'fixture', 'expires': time.time() + 10,
            'command': command, 'revision': fl_launch.CONTROLLER_REVISION, 'preset': {'name': 'Fixture'}}


def events(controller):
    return [json.loads(line) for line in (Path(controller.CONTROLLER_CONFIG['directory']) / 'script.log').read_text().splitlines()]


def test_wave5_collect_logs_filters_context_and_caps(monkeypatch):
    now = time.time()
    monkeypatch.setattr(fl_launch, '_read_json', lambda path: {'secret': 'fixture'})
    monkeypatch.setattr(fl_launch, '_log_started', now - 10)
    good = {'kind': 'diagnostic', 'id': 'ok', 'time': now, 'level': 'warning',
            'stage': 's' * 120, 'message': 'm' * 4500, 'plugin': 'p' * 600,
            'build': 'b' * 120, 'request_id': 'r' * 140, 'traceback': 't' * 17000}
    monkeypatch.setattr(fl_launch, '_controller_events', lambda: [good, {**good, 'id': ''},
        {**good, 'id': 'x' * 129}, {**good, 'time': 'bad'}, {**good, 'time': now - 20},
        {**good, 'time': now + 30}, {**good, 'level': 'debug'}, {**good, 'kind': 'reply'}])
    seen = []
    monkeypatch.setattr(fl_launch, '_log_once', lambda *args: seen.append(args))
    fl_launch.collect_logs()
    assert seen == [(('diagnostic', 'ok'), 's' * 100 + ': ' + 'm' * 4000 + ' | Plugin: ' + 'p' * 500
                     + ' | Build: ' + 'b' * 100 + ' | Request: ' + 'r' * 128 + '\n' + 't' * 16000, 'warning')]


@pytest.mark.parametrize('changed, connected, fragment', [
    ({}, True, 'Connected'), ({'running': False}, False, 'closed'),
    ({'installed': False}, False, 'Install'), ({'update_available': True}, False, 'Update'),
    ({'revision': 0}, False, 'older'), ({'age': 20}, False, 'no heartbeat'),
    ({'ack_session': 'foreign'}, False, 'checking'), ({'secret': ''}, False, 'do not match'),
])
def test_wave5_connection_requires_matching_fresh_proof(monkeypatch, changed, connected, fragment):
    now = time.time()
    monkeypatch.setattr(fl_launch.time, 'time', lambda: now)
    monkeypatch.setattr(fl_launch, '_log_started', now - 30)
    monkeypatch.setattr(fl_launch, 'setup_info', lambda conn: {'installed': changed.get('installed', True), 'update_available': changed.get('update_available', False)})
    monkeypatch.setattr(fl_launch, 'fl_running', lambda: changed.get('running', True))
    monkeypatch.setattr(fl_launch, '_read_json', lambda path: {'secret': changed.get('secret', 'fixture')})
    monkeypatch.setattr(fl_launch, '_controller_events', lambda: [
        {'kind': 'heartbeat', 'time': now - changed.get('age', 1), 'session': 'same', 'alive': True,
         'revision': changed.get('revision', fl_launch.CONTROLLER_REVISION)},
        {'kind': 'reply', 'state': 'ready', 'time': now - 1, 'session': changed.get('ack_session', 'same'),
         'revision': fl_launch.CONTROLLER_REVISION, 'transport': 'local'}])
    result = fl_launch.connection(None)
    assert result['connected'] is connected and fragment in result['message']
    assert result['transport'] == (None if changed.get('ack_session') else 'local')


@pytest.mark.parametrize('key, reason', [('', 'Invalid'), ('../a.fst', 'Invalid'),
    ('Installed/Effects/VST/a.png', 'Invalid'), ('Effects/a.fst', 'Installed'),
    ('Installed/Effects/Unknown/a.fst', 'format folders'),
    ('Installed/Effects/VST/missing.fst', 'missing'), ('Installed/Effects/VST/New/a.fst', 'not New')])
def test_wave5_preset_by_key_rejects_bad_routes(tmp_path, monkeypatch, key, reason):
    root = tmp_path.resolve()
    new = root / 'Installed/Effects/VST/New/a.fst'; new.parent.mkdir(parents=True); new.write_bytes(b'fst')
    monkeypatch.setattr(fl_launch, 'roots', lambda conn: (root / 'Installed', root))
    with pytest.raises(ValueError, match=reason): fl_launch.preset_by_key(None, key)


def test_wave5_preset_by_key_unknown_identity_and_blocked_binary(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    fst = root / 'Installed/Generators/CLAP/Fixture.fst'; fst.parent.mkdir(parents=True); fst.write_bytes(b'fst')
    monkeypatch.setattr(fl_launch, 'roots', lambda conn: (root / 'Installed', root))
    monkeypatch.setattr(fl_launch, '_prefer_indexed', lambda root, value: value)
    monkeypatch.setattr(fl_launch, '_preset_row', lambda conn, fst: None)
    result = fl_launch.preset_by_key(None, 'Installed\\Generators\\CLAP\\Fixture.fst')
    assert result['plugin_id'] is None and result['format'] == 'CLAP' and result['kind'] == 'Generators'
    binary = root / 'binary.clap'; binary.write_bytes(b'fixture')
    monkeypatch.setattr(fl_launch, '_preset_row', lambda conn, fst: {'id': 1, 'host_path': str(binary), 'format': 'CLAP', 'status': 'ok'})
    monkeypatch.setattr(db, 'quarantined_host_paths', lambda conn: {str(binary).upper()})
    with pytest.raises(ValueError, match='quarantined'): fl_launch.preset_by_key(None, result['key'])
    binary.unlink()
    with pytest.raises(ValueError, match='binary is missing'): fl_launch.preset_by_key(None, result['key'])


def test_wave5_filed_pictures_ambiguity_containment_and_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(fl_launch, '_filed_cache', {})
    for relative in ('Effects/A/Same.fst', 'Effects/B/Same.fst', 'Effects/A/Own.fst', 'Generators/A/Same.fst'):
        fst = tmp_path / relative; fst.parent.mkdir(parents=True, exist_ok=True); fst.write_bytes(b'fst')
        fst.with_suffix('.png').write_bytes(b'png')
    outside = tmp_path / 'outside.png'; outside.write_bytes(b'png')
    bad = tmp_path / 'Effects/A/Bad.fst'; bad.write_bytes(b'fst')
    bad.with_suffix('.nfo').write_text('Bitmap=' + str(outside))
    found = fl_launch._filed_pictures(tmp_path)
    assert set(found) == {('Effects', 'own'), ('Generators', 'same')}
    (tmp_path / 'Effects/A/Own.png').unlink()
    assert fl_launch._filed_pictures(tmp_path) is found


def test_wave5_build_listing_dedup_identity_and_blocked_rows(tmp_path, monkeypatch):
    files = []
    for section, name, data in [('Effects', 'Same', b'one'), ('Effects', 'same', b'one'), ('Generators', 'Same', b'one'), ('Effects', 'Blocked', b'two')]:
        fst = tmp_path / 'Installed' / section / ('VST3' if name == 'Same' else 'CLAP') / (name + '.fst')
        fst.parent.mkdir(parents=True, exist_ok=True); fst.write_bytes(data); files.append(fst)
    row = {'id': 2, 'vendor': 'Acme', 'host_path': 'blocked', 'status': 'ok', 'format': 'CLAP'}
    monkeypatch.setattr(fl_launch, '_preset_row', lambda conn, fst, rows, links: row if fst.stem == 'Blocked' else None)
    result = fl_launch._build_listing(None, tmp_path, files, [], {}, {'blocked'}, {}, {}, {('Effects', 'same'): 'pic'})
    assert len(result) == 2 and [r['plugin_type'] for r in result] == ['Effect', 'Instrument']
    assert result[0]['has_filed_image'] and result[0]['vendor'] == 'Unassigned'


def test_wave5_presets_filters_records_by_catalog_identity_and_safe_installed_path(tmp_path, monkeypatch):
    from app import dedup
    root = tmp_path.resolve()
    binary = root / 'plugin.clap'; binary.write_bytes(b'fixture')
    rows = [{'id': 1, 'format': 'CLAP', 'status': 'ok', 'host_path': str(binary)},
            {'id': 2, 'format': 'CLAP', 'status': 'corrupted', 'host_path': str(binary)}]
    monkeypatch.setattr(db, 'all_plugins', lambda conn: rows)
    monkeypatch.setattr(db, 'quarantined_host_paths', lambda conn: set())
    monkeypatch.setattr(dedup, 'unify_groups', lambda rows: {1: 'same', 2: 'same'})
    monkeypatch.setattr(fl_launch, 'roots', lambda conn: (root / 'Installed', root))
    monkeypatch.setattr(fl_launch, '_prefer_indexed', lambda root, preset: preset)
    records = []
    for relative, pid in [('Installed/Effects/CLAP/Zed.fst', 1), ('Installed/Effects/CLAP/Alpha.fst', 1),
                          ('Installed/Effects/CLAP/Bad.fst', 2), ('Effects/CLAP/Filed.fst', 1),
                          ('Installed/Effects/New/New.fst', 1), ('Installed/Effects/CLAP/Gone.fst', 1)]:
        fst = root / relative
        if fst.stem != 'Gone': fst.parent.mkdir(parents=True, exist_ok=True); fst.write_bytes(b'fst')
        records.append({'fst': fst, 'name': fst.stem, 'section': 'Effects', 'pid': pid})
    records.append(records[0])
    monkeypatch.setattr(fl_launch.fl_records, 'context', lambda conn: {'records': records})
    monkeypatch.setattr(fl_launch.fl_records, 'match', lambda conn, record, index: rows[record['pid'] - 1])
    assert [p['name'] for p in fl_launch.presets(None, 1)] == ['Alpha', 'Zed']
    with pytest.raises(ValueError, match='not found'): fl_launch.presets(None, 99)
    rows[0]['format'] = 'AAX'
    with pytest.raises(ValueError, match='cannot be loaded'): fl_launch.presets(None, 1)
    rows[0]['format'] = 'CLAP'; binary.unlink()
    with pytest.raises(ValueError, match='missing, corrupted'): fl_launch.presets(None, 1)


def _wave5_no_wait(*args, **kwargs):
    if False: yield


@pytest.mark.parametrize('captions, kinds, expected', [
    (['Target'], [-1], None), (['Other'], [-1], 'left the expected'),
    (['Allowed'], [-1], 'was not found'), (['file', 'Target'], [4, -1], None),
])
def test_wave5_folder_child_boundary_and_stall(controller, captions, kinds, expected):
    state = {'i': 0}
    controller._tick = lambda: None
    controller._caption = lambda: captions[state['i']]
    controller.ui.getFocusedNodeFileType = lambda: kinds[state['i']]
    controller._settle = _wave5_no_wait
    def nav(key):
        state['i'] = min(state['i'] + 1, len(captions) - 1)
        if False: yield
        return captions[state['i']]
    controller.midi.FPT_Down = 1
    controller._nav = nav
    if expected:
        with pytest.raises(RuntimeError, match=expected): list(controller._folder_child('Target', ['Allowed']))
    else:
        assert list(controller._folder_child('Target', ['Allowed'])) == []


@pytest.mark.parametrize('kind, caption, reason', [(4, 'Target', None), (3, 'Target', 'not an FL preset'), (-1, 'Folder', 'another folder'), (4, 'Other', 'not found')])
def test_wave5_installed_descent_checks_exact_leaf(controller, kind, caption, reason):
    route = ['Plugin database', 'VEXT', 'Effects', '01 Group', 'Target']
    state = {'root': True}
    controller._request = {'preset': {'index_groups': ['01 Group', '02 Group']}}
    controller._sibling = controller._settle = controller._folder_child = _wave5_no_wait
    controller._tick = lambda: None
    controller.ui.getFocusedNodeFileType = lambda: -1 if state['root'] else kind
    controller.ui.toggleBrowserNode = lambda value: state.update(root=False)
    controller._caption = lambda: caption
    def nav(key):
        if False: yield
        return caption
    controller.midi.FPT_Down = 1; controller._nav = nav
    if reason:
        with pytest.raises(RuntimeError, match=reason): list(controller._installed_descent(route))
    else: assert list(controller._installed_descent(route)) == []


def test_wave5_verify_ancestry_rejects_changed_parent_and_accepts_correct_chain(controller):
    controller.midi.widBrowser = 1
    controller.ui.showWindow = controller.ui.setFocused = lambda wid: None
    controller.ui.getFocused = lambda wid: True
    controller._settle = _wave5_no_wait; controller._tick = lambda: None
    controller._request = {'expires': time.time() - 1}  # no real waiting on mismatch
    state = {'caption': 'Leaf'}
    controller._caption = lambda: state['caption']
    controller.ui.left = lambda: state.update(caption='Wrong')
    with pytest.raises(RuntimeError, match='expected Parent, selected Wrong'):
        list(controller._verify_ancestry(['Root', 'Parent', 'Leaf']))
    state['caption'] = 'Leaf'; chain = iter(['Parent', 'Root'])
    controller.ui.left = lambda: state.update(caption=next(chain))
    assert list(controller._verify_ancestry(['Root', 'Parent', 'Leaf'])) == []


def test_ping_uses_only_log_and_never_logs_secret(controller):
    value = request()
    message = event(midi_protocol.command(value['id'], value))
    controller.OnSysEx(message)
    assert message.handled
    rows = events(controller)
    assert [r['state'] for r in rows if r['kind'] == 'reply'] == ['accepted', 'ready']
    assert all('secret' not in r and r['signature'] for r in rows)
    assert [p.name for p in Path(controller.CONTROLLER_CONFIG['directory']).iterdir()] == ['script.log']
    controller.OnSysEx(message)
    assert len(events(controller)) == len(rows)


def test_ticks_advance_load_without_idle_and_guard_reentrancy(controller):
    ran = []
    def load(value):
        for n in range(3):
            controller._pump()  # a nested FL callback must not execute the generator again
            ran.append(n)
            yield controller._FRAME
        controller._reply(value, 'sent', 'Fixture loaded')
    controller._load = load
    value = request('load')
    controller.OnSysEx(event(midi_protocol.command(value['id'], value)))
    for _ in range(4):
        controller._last_pump = 0
        controller.OnSysEx(event(midi_protocol.tick(value['id'])))
    assert ran == [0, 1, 2]
    assert events(controller)[-1]['state'] == 'sent'
    assert controller._job is None


def test_invalid_expired_and_foreign_commands_do_not_start_jobs(controller):
    for changes in ({'secret': 'wrong'}, {'expires': 0}, {'revision': 0}):
        value = request('load'); value.update(changes)
        controller.OnSysEx(event(midi_protocol.command(value['id'], value)))
    assert controller._job is None
    assert not any(r.get('state') == 'accepted' for r in events(controller))


def test_wire_is_seven_bit_safe():
    value = request(); value['preset']['name'] = 'Synth \u00e9 \U0001f3b9'
    wire = midi_protocol.command(value['id'], value)
    assert all(b < 128 for b in wire[1:-1])
    assert json.loads(wire[39:-1]) == value
    assert midi_protocol.request_id(wire) == value['id']
    assert midi_protocol.request_id(midi_protocol.tick(value['id'])) == value['id']


def test_backend_controller_roundtrip_and_connection_proof(controller, monkeypatch, tmp_path):
    bridge = tmp_path / 'backend'; bridge.mkdir()
    (bridge / 'config.json').write_text(json.dumps(controller.CONTROLLER_CONFIG))
    monkeypatch.setattr(fl_launch, 'BRIDGE_DIR', bridge)
    monkeypatch.setattr(fl_launch, '_result', {'state': 'idle'})
    monkeypatch.setattr(fl_launch, 'setup_info', lambda _: {'installed': True, 'update_available': False, 'port': 'Fixture'})
    monkeypatch.setattr(fl_launch, 'fl_running', lambda: True)
    def stream(port, messages, before_send=None, keep_open=False):
        for message in messages:
            if before_send: before_send(message)
            controller.OnSysEx(event(message))
    monkeypatch.setattr(midi_output, 'stream_sysex', stream)
    assert not fl_launch.connection(None)['connected']  # heartbeat alone is insufficient
    assert fl_launch.connection(None)['needs_probe']
    assert fl_launch.send(None)['state'] == 'ready'
    assert fl_launch.connection(None)['connected']
    def load(value):
        for _ in range(3): yield controller._FRAME
        controller._reply(value, 'sent', 'Loaded fixture')
    controller._load = load
    assert fl_launch.send(None, request()['preset'])['state'] in ('accepted', 'sent')
    deadline = time.monotonic() + 3
    while fl_launch.status()['state'] in ('pending', 'accepted') and time.monotonic() < deadline:
        time.sleep(.02)
    assert fl_launch.status()['state'] == 'sent'
    # Corrupt and incomplete lines cannot create trusted acknowledgements.
    with (tmp_path / 'script.log').open('a') as f: f.write('\n{"kind":"reply","state":"error"}\n{"partial":')
    assert fl_launch.status()['state'] == 'sent'


def test_install_archives_legacy_files_outside_hardware(tmp_path, monkeypatch):
    bridge = tmp_path / 'backend'
    monkeypatch.setattr(fl_launch, 'BRIDGE_DIR', bridge)
    catalog = tmp_path / 'test.db'; db.init_db(catalog)
    with db.connect(catalog) as conn:
        installed = tmp_path / 'User data' / 'Presets' / 'Plugin database' / 'Installed'
        db.set_setting(conn, 'fl_plugin_db_root', str(installed))
        target = Path(fl_launch.setup_info(conn)['script_path']); target.parent.mkdir(parents=True)
        for name in ('device_VEXT.py', 'device_VEXT.py.bak', 'heartbeat.json', 'request.json', 'vext_config.json'):
            (target.parent / name).write_text('old fixture')
        result = fl_launch.install(conn, str(target))
        assert result['installed'] and not result['update_available']
        assert sorted(p.name for p in target.parent.iterdir()) == ['device_VEXT.py']
        assert len(list((bridge / 'controller-backups').rglob('*.*'))) == 5
        source = target.read_text(encoding="utf-8")
        assert 'CONTROLLER_CONFIG = None' not in source
        compile(source, str(target), 'exec')


def test_effect_targets_selected_insert_and_restores_channel_route(controller, tmp_path):
    mod = controller
    preset = tmp_path / 'Fixture.fst'; preset.write_bytes(b'fixture')
    value = request('load')
    value['preset'] = {'name': 'Fixture', 'path': str(preset), 'kind': 'Effects',
                       'route': ['Plugin database', 'Installed', 'Effects', 'VST3', 'Fixture']}
    mod._request = value
    state = {'route': 2, 'loaded': False}
    mod.midi.widBrowser = 4
    mod.mixer.trackNumber = lambda: 5
    mod.mixer.getActiveEffectIndex = lambda: None
    mod.channels.selectedChannel = lambda: 0
    mod.channels.channelCount = lambda: 1
    mod.channels.getTargetFxTrack = lambda c: state['route']
    mod.channels.setTargetFxTrack = lambda c,t: state.update(route=t)
    mod.plugins.isValid = lambda t,s: state['loaded'] and (t,s) == (5,0)
    mod.ui.isInPopupMenu = lambda: False
    mod.ui.getFocused = lambda wid: True
    mod.ui.getFocusedNodeFileType = lambda: 4
    mod._caption = lambda: 'Fixture'
    def locate(route):
        if False: yield
    mod._locate = locate
    def enter():
        assert state['route'] == 5
        state['loaded'] = True
    mod.ui.enter = enter
    list(mod._load(value))
    assert state['route'] == 2
    assert mod._last_landing == (5,0)
    assert events(mod)[-1]['state'] == 'sent'
    state['loaded'] = False
    mod._last_landing = None
    def fail(): raise RuntimeError('FL fixture failed to open')
    mod.ui.enter = fail
    with pytest.raises(RuntimeError, match='fixture failed'):
        list(mod._load(value))
    assert state['route'] == 2


def test_local_queue_succeeds_when_native_midi_is_unavailable(controller, monkeypatch, tmp_path):
    bridge = tmp_path / 'bridge'; bridge.mkdir()
    (bridge / 'config.json').write_text(json.dumps(controller.CONTROLLER_CONFIG))
    monkeypatch.setattr(fl_launch, 'BRIDGE_DIR', bridge)
    monkeypatch.setattr(fl_launch, '_result', {'state': 'idle'})
    monkeypatch.setattr(fl_launch, 'setup_info', lambda _: {'installed': True, 'update_available': False, 'port': 'Fixture'})
    monkeypatch.setattr(fl_launch, 'fl_running', lambda: True)
    def fail(*args, **kwargs): raise OSError('Native MIDI fixture unavailable')
    monkeypatch.setattr(midi_output, 'stream_sysex', fail)
    assert fl_launch.send(None)['state'] == 'pending'
    controller.OnIdle()
    assert fl_launch.status()['state'] == 'ready'
    assert fl_launch.connection(None)['connected']
    assert fl_launch.connection(None)['transport'] == 'local'
    assert all('secret' not in e for e in events(controller))
    assert sorted(p.name for p in tmp_path.iterdir()) == ['bridge', 'script.log']


def test_local_queue_ignores_unsigned_and_expired_commands(controller):
    value = request(); value.pop('secret'); value.update(kind='request', signature='bad')
    with (Path(controller.CONTROLLER_CONFIG['directory']) / 'script.log').open('a') as f:
        f.write(json.dumps(value) + '\n')
    controller.OnIdle()
    assert not any(r.get('state') == 'accepted' for r in events(controller))


def test_controller_works_with_fl_sequential_text_io_only(controller, monkeypatch, tmp_path):
    import builtins
    original_open = builtins.open
    class SequentialFile:
        def __init__(self, handle): self.handle = handle
        def __enter__(self): return self
        def __exit__(self, *args): self.handle.close()
        def read(self): return self.handle.read()
        def write(self, value): return self.handle.write(value)
        def seek(self, *args): raise SystemError('error return without exception set')
        def fileno(self): raise SystemError('error return without exception set')
    def fl_open(path, mode='r', **kwargs):
        assert mode in ('r','a','w'), 'FL controller must use ordinary text file modes'
        return SequentialFile(original_open(path, mode, **kwargs))
    monkeypatch.setattr(controller, 'open', fl_open, raising=False)
    bridge=tmp_path/'backend'; bridge.mkdir()
    (bridge/'config.json').write_text(json.dumps(controller.CONTROLLER_CONFIG))
    monkeypatch.setattr(fl_launch, 'BRIDGE_DIR', bridge)
    value=request();fl_launch._enqueue_controller_request(value)
    controller.OnIdle()
    reply = [e for e in events(controller) if e.get('kind') == 'reply'][-1]
    assert reply['state'] == 'ready'
    assert reply['transport'] == 'local'


def test_controller_error_messages_are_deduplicated_by_stage(controller, capsys):
    for _ in range(3):
        controller._report_error('Local request', SystemError('sandbox failure'))
        controller._report_error('Controller heartbeat', SystemError('sandbox failure'))
    output=capsys.readouterr().out
    assert output.count('VEXT: Local request:') == 1
    assert output.count('VEXT: Controller heartbeat:') == 1


def test_controller_rejects_replay_from_before_restart(controller):
    value=request('load');value['created_at']=controller._controller_started-1
    controller.OnSysEx(event(midi_protocol.command(value['id'],value)))
    assert controller._job is None
    assert not any(r.get('state')=='accepted' for r in events(controller))


def test_locate_selects_indexed_route_without_loading_a_plugin(controller):
    route=['Plugin database','VEXT','Effects','08 ERA-Fru','Fruity Balance']
    value=request('locate');value['preset'].update(route=route,index_groups=['08 ERA-Fru'])
    visited=[]
    def locate(parts):
        visited.append(parts)
        yield controller._FRAME
    controller._locate=locate
    controller._caption=lambda:route[-1]
    controller.ui.getFocusedNodeFileType=lambda:4
    controller.ui.enter=lambda:pytest.fail('Locate must never open a plugin')
    controller.OnSysEx(event(midi_protocol.command(value['id'],value)))
    controller._last_pump=0
    controller._pump()
    result=[e for e in events(controller) if e.get('kind')=='reply'][-1]
    assert result['state']=='located' and result['route']==route
    assert visited==[route] and controller._indexed_route(route)
