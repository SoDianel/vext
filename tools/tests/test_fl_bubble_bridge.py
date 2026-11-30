"""Isolated FL bubble bridge tests; no real controller, MIDI, or plugin is touched."""
import os, sys, tempfile
from pathlib import Path
from unittest.mock import patch
os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-bubble-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from fastapi.testclient import TestClient
from app import db, web, fl_launch, fl_launch_api, security
from app.config import DB_PATH

@pytest.fixture
def fixture(tmp_path):
    db.init_db(DB_PATH)
    root=tmp_path/'Plugin database'; binary=tmp_path/'actual.vst3'; binary.write_bytes(b'fixture')
    with db.connect(DB_PATH) as conn:
        db.set_setting(conn,'fl_plugin_db_root',str(root/'Installed'))
        pid=conn.execute("INSERT INTO plugins(name,normalized_name,vendor,format,host_path,status,scanned_at,bitness) VALUES(?,?,?,?,?,'ok','today',64)",('Real','real','Acme','VST3',str(binary))).lastrowid
        for name in ('Alias','Second'):
            nfo=root/'Installed'/'Effects'/'VST3'/'nested'/f'{name}.nfo'; nfo.parent.mkdir(parents=True,exist_ok=True)
            nfo.write_text(f'ps_name={name}\nps_file_filename_0={binary}\n',encoding='utf-8'); nfo.with_suffix('.fst').write_bytes(b'fixture')
        conn.commit()
        yield conn,root,binary,pid

def test_exact_identity_ambiguity_and_traversal(fixture):
    conn,root,binary,pid=fixture
    choices=fl_launch.presets(conn,pid)
    assert len(choices)==2 and all(p['plugin_id']==pid for p in choices)
    with pytest.raises(ValueError,match='Choose'): fl_launch.select_preset(conn,pid,'')
    assert fl_launch.select_preset(conn,pid,choices[0]['key'])['path']==choices[0]['path']
    for key in ('../outside.fst','Installed/Effects/VST3/../../../../outside.fst','Effects/VST3/a.fst'):
        with pytest.raises(ValueError): fl_launch.preset_by_key(conn,key)
    binary.unlink()
    with pytest.raises(ValueError): fl_launch.select_preset(conn,pid,choices[0]['key'])


def test_library_lists_physical_presets_and_resolves_unmatched(fixture, tmp_path):
    conn, root, binary, pid = fixture
    installed = root / 'Installed'
    unknown = installed / 'Generators' / 'CLAP' / 'Unknown' / 'mystery.fst'
    unknown.parent.mkdir(parents=True)
    unknown.write_bytes(b'unknown')
    unknown.with_suffix('.nfo').write_text('ps_name=Mystery Synth\nps_vendor=No Catalog\n', encoding='utf-8')
    no_nfo = installed / 'Effects' / 'Fruity' / 'No Nfo.fst'
    no_nfo.parent.mkdir(parents=True)
    no_nfo.write_bytes(b'nfo-less')
    # Symlinks and FL's New staging tree are not user library entries.
    new = installed / 'Effects' / 'VST' / 'New' / 'staging.fst'
    new.parent.mkdir(parents=True)
    new.write_bytes(b'staging')
    outside = tmp_path / 'outside.fst'
    outside.write_bytes(b'outside')
    link = installed / 'Effects' / 'VST' / 'linked.fst'
    try:
        link.symlink_to(outside)
    except OSError:
        pass

    result = fl_launch.library_plugins(conn)
    by_key = {p['key']: p for p in result}
    matched_key = 'Installed/Effects/VST3/nested/Alias.fst'
    unknown_key = 'Installed/Generators/CLAP/Unknown/mystery.fst'
    no_nfo_key = 'Installed/Effects/Fruity/No Nfo.fst'
    assert by_key[matched_key]['id'] == pid
    assert by_key[unknown_key]['id'] is None
    assert by_key[unknown_key]['name'] == 'Mystery Synth'
    assert by_key[unknown_key]['vendor'] == 'No Catalog'
    assert by_key[unknown_key]['plugin_type'] == 'synth'
    assert by_key[unknown_key]['format'] == 'CLAP'
    assert by_key[no_nfo_key]['id'] is None and by_key[no_nfo_key]['name'] == 'No Nfo'
    assert not any('/New/' in p['key'] or p['key'].endswith('linked.fst') for p in result)
    selected = fl_launch.select_preset(conn, None, unknown_key)
    assert selected['plugin_id'] is None and selected['path'] == str(unknown.resolve())
    for key in ('../outside.fst', 'Installed/Effects/VST3/../../../../outside.fst',
                'Installed/Effects/VST/New/staging.fst'):
        with pytest.raises(ValueError):
            fl_launch.preset_by_key(conn, key)
    if link.is_symlink():
        with pytest.raises(ValueError):
            fl_launch.preset_by_key(conn, 'Installed/Effects/VST/linked.fst')


def test_library_route_shape_and_matched_revalidation(fixture):
    conn, root, binary, pid = fixture
    client = TestClient(web.app, base_url='http://127.0.0.1')
    payload = client.get('/api/fl-launch/library').json()
    assert set(payload) == {'plugins'}
    assert all({'key', 'id', 'name', 'vendor', 'plugin_type', 'format', 'categories',
                'has_image', 'has_preset_image'} <= set(p) for p in payload['plugins'])
    matched = next(p for p in payload['plugins'] if p['id'] == pid)
    assert matched['plugin_type'] == 'effect'
    picked = fl_launch.preset_by_key(conn, matched['key'])
    assert picked['plugin_id'] == pid and picked['route'][-1] == picked['name']
    with patch.object(db, 'quarantined_host_paths', return_value={str(binary).casefold()}):
        with pytest.raises(ValueError, match='quarantined'):
            fl_launch.select_preset(conn, pid, matched['key'])

def test_targeted_revalidation(fixture, tmp_path):
    conn, root, binary, pid = fixture
    choices = fl_launch.presets(conn, pid)
    chosen = choices[0]
    with patch.object(fl_launch.fl_records, 'installed', side_effect=AssertionError('full scan during drag')):
        selected = fl_launch.select_preset(conn, pid, chosen['key'])
    assert selected['path'] == chosen['path'] and selected['path'].lower().endswith('.fst')
    other = tmp_path / 'different.vst3'
    other.write_bytes(b'fixture')
    conn.execute("INSERT INTO plugins(name,normalized_name,vendor,format,host_path,status,scanned_at) VALUES('Other','other','Other','VST3',?,'ok','today')", (str(other),))
    conn.commit()
    Path(chosen['path']).with_suffix('.nfo').write_text(f'ps_name=Other\nps_file_filename_0={other}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='no longer matches'):
        fl_launch.select_preset(conn, pid, chosen['key'])
    Path(chosen['path']).unlink()
    with pytest.raises(ValueError, match='missing'):
        fl_launch.select_preset(conn, pid, chosen['key'])


def test_authenticated_actions_read_only_gets_and_reservation(fixture):
    conn,root,binary,pid=fixture
    client=TestClient(web.app,base_url='http://127.0.0.1'); token={security.TOKEN_HEADER:security.TOKEN}
    fl_launch_api._reservation_active=False
    with patch.object(fl_launch_api.midi_loopback,'inspect',return_value={'outputs':['Fixture']}), patch.object(fl_launch_api.virtual_midi_service,'status',return_value={'owned':False}), patch('app.hosting.midi_output.list_outputs',return_value=['Fixture']), patch.object(web.midi_watch,'release') as release, patch.object(web.midi_watch,'poke') as poke, patch.object(web.plugin_host,'apply_midi_settings') as apply:
        assert client.get('/api/fl-launch/setup').status_code==200
        assert not fl_launch_api.reservation_active() and not release.called
        assert client.put('/api/fl-launch/port',json={'port':'Fixture'}).status_code==403
        assert client.put('/api/fl-launch/port',json={'port':'Fixture'},headers=token).status_code==200
        assert fl_launch_api.reservation_active() and release.called and poke.called and apply.called
        assert 'Fixture' in web._midi_settings()['reserved']
        assert client.post('/api/fl-launch/install',json={'path':'bad','confirmed':False},headers=token).status_code==400
        choices=fl_launch.presets(conn,pid)
        response=client.post('/api/fl-launch/drag-resolve',json={'plugin_id':pid,'key':choices[0]['key']},headers=token)
        assert response.status_code==200 and response.json()['key']==choices[0]['key']
        assert client.post('/api/fl-launch/load',json={'plugin_id':pid,'key':choices[0]['key']}).status_code==403
    fl_launch_api._reservation_active=False


def test_load_ping_protocol_and_errors(fixture, tmp_path, monkeypatch):
    import json
    conn,root,binary,pid=fixture
    bridge=tmp_path/'bridge'; bridge.mkdir(); (bridge/'config.json').write_text(json.dumps({'secret':'fixture-secret','directory':str(bridge)}))
    monkeypatch.setattr(fl_launch,'BRIDGE_DIR',bridge)
    monkeypatch.setattr(fl_launch,'_result',{'state':'idle'})
    monkeypatch.setattr(fl_launch,'setup_info',lambda conn: {'installed':True,'update_available':False,'port':'Fixture'})
    monkeypatch.setattr(fl_launch,'connection',lambda conn: {'connected':True})
    monkeypatch.setattr(fl_launch_api,'_reservation_changed',lambda:None)
    client=TestClient(web.app,base_url='http://127.0.0.1'); headers={security.TOKEN_HEADER:security.TOKEN}
    choice=fl_launch.presets(conn,pid)[0]
    payloads = []
    def capture(_port, messages, before_send=None, keep_open=False):
        payloads.append(next(iter(messages)))
    with patch('app.hosting.midi_output.stream_sysex', side_effect=capture) as sysex:
        response=client.post('/api/fl-launch/load',json={'plugin_id':pid,'key':choice['key']},headers=headers)
        assert response.status_code==200 and response.json()['state']=='pending'
        request=json.loads(payloads[-1][39:-1]); assert request['command']=='load' and request['preset']['key']==choice['key'] and request['preset']['plugin_id']==pid
        assert sysex.call_count==1
        assert client.post('/api/fl-launch/ping',headers=headers).status_code==409
        monkeypatch.setattr(fl_launch, '_controller_events', lambda: [{'kind':'reply','id':request['id'],'revision':fl_launch.CONTROLLER_REVISION,'state':'ok'}])
        assert client.get('/api/fl-launch/status').json()['state']=='ok'
        assert client.post('/api/fl-launch/ping',headers=headers).json()['state']=='pending'
        assert json.loads(payloads[-1][39:-1])['command']=='ping'
        fl_launch._result={'state':'idle'}
        sysex.side_effect=OSError('fixture send error')
        assert client.post('/api/fl-launch/ping',headers=headers).status_code==200
        assert client.get('/api/fl-launch/status').json()['state']=='pending'
        assert any(json.loads(line).get('kind') == 'request' for line in (bridge/'script.log').read_text().splitlines())
