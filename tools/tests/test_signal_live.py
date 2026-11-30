"""Signal coordinator/API tests with fake audio workers; no windows or devices."""
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-signal-live-test-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from app import analysis_tap, signal_gen, signal_live


@pytest.fixture
def audio(monkeypatch):
    instances = []
    class Direct:
        def __init__(self):
            self.proc = SimpleNamespace(poll=lambda: None)
            self.path = None
            self.state = {'on': False}
            self.calls = []
            instances.append(self)
        def command(self, cmd, **body):
            self.calls.append((cmd, body))
            if cmd == 'signal':
                self.state = {'on': body['on'], 'rate': body.get('samplerate', 48000), 'frames_out': 1000}
        def snapshot(self): return dict(self.state)
        def close(self): self.state['on'] = False
    monkeypatch.setattr(signal_live, '_Direct', Direct)
    monkeypatch.setattr(signal_live, '_direct', None)
    monkeypatch.setattr(signal_live, '_on', False)
    monkeypatch.setattr(signal_live, '_target', None)
    monkeypatch.setattr(signal_live, '_error', None)
    monkeypatch.setattr(signal_live, '_patch', signal_gen.clean_patch({}))
    yield instances
    signal_live.close()


def test_status_and_stopped_edits_create_no_audio_worker(audio):
    assert not signal_live.status()['on']
    signal_live.control({'osc': {'freq': 440}})
    assert not audio
    assert analysis_tap._signal_path is None


def test_controls_reuse_the_same_worker_and_stop_releases_it(audio, monkeypatch):
    monkeypatch.setattr(signal_gen, 'render', lambda *args: pytest.fail('offline renderer used'))
    assert signal_live.control({'osc': {'freq': 100}}, True, audio={'blocksize': 512})['on']
    for freq in (200, 300, 400):
        assert signal_live.control({'osc': {'freq': freq}}, True, audio={'blocksize': 512})['on']
    assert len(audio) == 1
    assert audio[0].calls[-1][1]['patch']['osc']['freq'] == 400
    assert not signal_live.control(on=False)['on']
    assert audio[0].calls[-1][1]['on'] is False


def test_routes_to_an_effect_and_back_to_direct_without_leaving_old_audio(audio, monkeypatch):
    state, commands = {}, []
    session = SimpleNamespace(alive=lambda: True, snapshot=lambda: state, tap_path=None,
                              command=lambda cmd, **fields: commands.append((cmd, fields)))
    monkeypatch.setattr(signal_live, '_session', lambda: session)
    def effect(plugin_id, patch, on, settings):
        state.update(source_kind='signal', signal={'on': on}, audio={'rate': 48000}, plugin_name='Test effect')
    monkeypatch.setattr(signal_live.plugin_host, 'set_signal', effect)
    assert signal_live.control({}, True)['on']
    result = signal_live.control({}, True, plugin_id=12)
    assert result['through'] == 'Test effect'
    assert audio[0].calls[-1][1]['on'] is False
    assert signal_live.control({}, True)['on']
    assert commands[-1] == ('signal', {'on': False})


def test_device_failure_is_reported_and_clears_running_state(audio):
    signal_live.control({}, True)
    def fail(*args, **kwargs): raise RuntimeError('output unavailable')
    audio[0].command = fail
    with pytest.raises(RuntimeError, match='output unavailable'):
        signal_live.control({}, True)
    assert not signal_live.status()['on']


def test_stop_releases_running_audio_even_after_a_lost_start_ack(audio, monkeypatch):
    signal_live.control({}, True)
    monkeypatch.setattr(signal_live, '_on', False)  # view did not receive Start's success
    assert audio[0].snapshot()['on']
    signal_live.control(patch=[], on=False)  # stopping must not depend on patch validity
    assert not audio[0].snapshot()['on']


def test_api_is_read_only_until_start_and_validates_patch(audio, monkeypatch):
    from fastapi.testclient import TestClient
    from app import db, security, web
    from app.config import DB_PATH
    db.init_db(DB_PATH)
    monkeypatch.setattr(web, '_playback_settings', lambda: {'samplerate': 48000, 'blocksize': 512})
    client = TestClient(web.app, base_url='http://127.0.0.1')
    assert not client.get('/api/playground/signal/live').json()['on']
    assert not audio
    headers = {security.TOKEN_HEADER: security.TOKEN}
    assert client.post('/api/playground/signal/live', headers=headers, json={'on': True, 'patch': []}).status_code == 409
    assert not audio
    result = client.post('/api/playground/signal/live', headers=headers, json={'on': True, 'patch': {}})
    assert result.status_code == 200 and result.json()['on']
    assert client.post('/api/playground/signal/live', json={'on': True, 'patch': {}}).status_code == 403
