"""Virtual MIDI starts with the backend; FL control remains an explicit action."""
import os
import asyncio
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-no-bridge-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fastapi.testclient import TestClient
from app import db, web, security, scan_service, virtual_midi_service
from app.config import DB_PATH
from app.hosting import midi


@pytest.fixture
def isolated_virtual_midi(monkeypatch):
    """Keep lifecycle tests away from a machine's MIDI driver and real port."""
    previous = (virtual_midi_service._cable, virtual_midi_service._attempted,
                virtual_midi_service._state, virtual_midi_service._message)
    monkeypatch.setattr(virtual_midi_service, '_cable', None)
    monkeypatch.setattr(virtual_midi_service, '_attempted', False)
    monkeypatch.setattr(virtual_midi_service, '_state', 'stopped')
    monkeypatch.setattr(virtual_midi_service, '_message', 'VEXT virtual MIDI is stopped.')
    yield
    (virtual_midi_service._cable, virtual_midi_service._attempted,
     virtual_midi_service._state, virtual_midi_service._message) = previous


def test_startup_reserves_owned_port_before_monitor(isolated_virtual_midi):
    db.init_db(DB_PATH)
    order = []
    with mock.patch.object(virtual_midi_service, 'status', return_value={
            'name': 'VEXT', 'state': 'active', 'owned': True, 'message': ''}), \
            mock.patch.object(virtual_midi_service, 'start', side_effect=lambda: order.append('service')), \
            mock.patch.object(web.midi_watch, 'start', side_effect=lambda: (
                order.append('monitor'),
                assert_reserved(web._midi_settings()['reserved']))):
        web._start_midi_monitor()
    assert order == ['service', 'monitor']


def assert_reserved(reserved):
    assert reserved == ['VEXT']


def test_startup_continues_if_service_raises(isolated_virtual_midi):
    with mock.patch.object(virtual_midi_service, 'start', side_effect=RuntimeError('driver unavailable')) as start, \
            mock.patch.object(web.midi_watch, 'start') as monitor:
        web._start_midi_monitor()
    start.assert_called_once()
    monitor.assert_called_once()


def test_disabled_service_does_not_create_cable_or_block_monitor(isolated_virtual_midi, monkeypatch):
    from app.hosting import virtual_midi

    monkeypatch.setenv('VEXT_VIRTUAL_MIDI', 'off')
    with mock.patch.object(virtual_midi, 'native', side_effect=AssertionError('native driver touched')), \
            mock.patch.object(web.midi_watch, 'start') as monitor:
        web._start_midi_monitor()
    assert virtual_midi_service.status()['state'] == 'disabled'
    monitor.assert_called_once()


def test_service_start_is_idempotent_and_shutdown_closes_owned_port(isolated_virtual_midi, monkeypatch):
    from app.hosting import virtual_midi

    calls = []

    class Cable:
        muted = False
        problem = ''
        received = sent = failures = overflows = 0

        def __init__(self, *_args, **_kwargs):
            calls.append('create')

        def close(self):
            calls.append('close')

    monkeypatch.setenv('VEXT_VIRTUAL_MIDI', '1')
    monkeypatch.setattr(virtual_midi, 'native', lambda: object())
    monkeypatch.setattr(virtual_midi, 'Cable', Cable)
    virtual_midi_service.start()
    virtual_midi_service.start()
    assert calls == ['create']

    with mock.patch.object(web.midi_watch, 'shutdown', side_effect=lambda: calls.append('monitor-stop')):
        asyncio.run(web._stop_midi_monitor())
    assert calls == ['create', 'monitor-stop', 'close']


def test_no_reserved_fl_port_or_bridge_setting_and_aax_filter_updates():
    db.init_db(DB_PATH)
    client = TestClient(web.app, base_url='http://127.0.0.1')
    with db.connect(DB_PATH) as conn:
        db.set_setting(conn, 'fl_launch_port', 'Previously reserved keyboard')
        for fmt in ('VST3', 'AAX'):
            conn.execute("INSERT INTO plugins(name,normalized_name,vendor,format,host_path,status,scanned_at) VALUES('One','one','Acme',?,?,'ok','today')", (fmt, 'C:\\Plugin.' + fmt.lower()))
    with mock.patch.object(midi, 'list_inputs', return_value=[{'id': 'keyboard', 'name': 'Previously reserved keyboard'}]):
        inputs = client.get('/api/midi/devices').json()
        assert inputs['reserved_inputs'] == [] and len(inputs['inputs']) == 1
    assert 'fl_launch_port' not in client.get('/api/settings').json()
    assert client.put('/api/settings/fl_launch_port', json={'value': 'anything'}, headers={security.TOKEN_HEADER: security.TOKEN}).status_code == 404
    with mock.patch.object(scan_service, 'pro_tools_present', return_value=False):
        assert [r['format'] for r in client.get('/api/plugins').json()] == ['VST3']
        stats = client.get('/api/stats').json()
        assert stats['total'] == 1 and stats['aax_visible'] is False
    with mock.patch.object(scan_service, 'pro_tools_present', return_value=True):
        assert {r['format'] for r in client.get('/api/plugins').json()} == {'VST3', 'AAX'}
        assert client.get('/api/stats').json()['aax_visible'] is True
