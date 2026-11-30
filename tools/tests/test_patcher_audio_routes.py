from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import patcher_service, playground_audio, plugin_host, web


def client():
    app = FastAPI()
    for route in web.app.routes:
        if getattr(route, 'path', '').startswith('/api/playground/audio'):
            app.router.routes.append(route)
    return TestClient(app)


def setup_graph(monkeypatch):
    calls = []
    class Player:
        _mode = 'file'
        _source = 'source.wav'
        recorder = SimpleNamespace(want=False)
        def set_envelope(self, edits): calls.append(('envelope', edits))
    class Engine:
        source = 'audio'
        player = Player()
        def stop(self, restart=False): calls.append(('stop', restart))
    engine = Engine()
    monkeypatch.setattr(patcher_service, 'active_engine', lambda: engine)
    monkeypatch.setattr(plugin_host, '_sessions', {})
    return engine, calls


def test_edit_and_undo_update_active_graph_envelope(monkeypatch):
    engine, calls = setup_graph(monkeypatch)
    monkeypatch.setattr(playground_audio, 'edit', lambda *args: {'ok': True})
    monkeypatch.setattr(playground_audio, 'undo', lambda: {'ok': True})
    monkeypatch.setattr(playground_audio, 'source_for_play', lambda: ('source.wav', [{'gain': .5}], 1))
    monkeypatch.setattr(plugin_host, 'set_envelope', lambda *args: None)
    c = client()
    assert c.post('/api/playground/audio/edit', json={'op': 'normalize'}).status_code == 200
    assert c.post('/api/playground/audio/undo').status_code == 200
    assert calls == [('envelope', [{'gain': .5}]), ('envelope', [{'gain': .5}])]
    engine.player._source = 'other.wav'
    c.post('/api/playground/audio/undo')
    assert len(calls) == 2


def test_graph_recording_cannot_be_deleted_while_armed(monkeypatch):
    engine, calls = setup_graph(monkeypatch)
    engine.player.recorder.want = True
    monkeypatch.setattr(playground_audio, 'clear_recording', lambda busy: calls.append(('delete', busy)))
    response = client().delete('/api/playground/audio/recording')
    assert response.status_code == 409
    assert not calls


def test_open_stops_graph_before_replacing_audio(monkeypatch):
    _, calls = setup_graph(monkeypatch)
    monkeypatch.setattr(playground_audio, 'state', lambda: {'source_path': 'source.wav'})
    monkeypatch.setattr(playground_audio, 'open_file', lambda path: calls.append(('open', path)) or {'ok': True})
    response = client().post('/api/playground/audio/open', json={'path': 'new.wav'})
    assert response.status_code == 200
    assert calls == [('stop', True), ('open', 'new.wav')]
