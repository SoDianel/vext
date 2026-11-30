"""Patcher master tempo (docs/specs/spec_host_tempo.md, Patcher follow-up): one BPM for the whole graph, sent to
every graph instance (now, when an instance becomes ready, and per block), and the play/stop flag sent to the
graph workers when the Patcher stops, plays, or a file ends. Pure tests: fake graph instances, a fake player and
fake worker plugins; no plugin DLL, no worker process, no device.

Runs with a temporary VEXT_ROOT (set before the app is imported; the suite must never touch the live database).

Run:  .venv-native\\Scripts\\python.exe -m pytest tools/tests/test_patcher_tempo.py -q
"""
import json
import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ["VEXT_ROOT"] = tempfile.mkdtemp(prefix="vext-patcher-tempo-test-")

import pytest

from app import patcher_engine, patcher_graph, patcher_service
from app.graph_rpc import GraphBuffer
from app.hosting import tempo_hint

# ---------- fakes ----------

class FakeWorkerPlugin:
    """A plugin object with the set_transport signature the hosts have."""

    def __init__(self):
        self.calls = []

    def set_transport(self, bpm=None, playing=None, position=None):
        self.calls.append({"bpm": bpm, "playing": playing, "position": position})


class FakePlayer:
    def __init__(self, mode=None, paused=False):
        self._mode = mode
        self._paused = paused
        self.plugin = FakeWorkerPlugin()
        self.stopped = 0

    def stop(self):
        self.stopped += 1
        self._mode = None


class FakeGraphInstance:
    """A graph instance as the Engine holds it: a GraphPluginProxy's transport surface, recording what it got."""

    def __init__(self, is_instrument=False):
        self.is_instrument = is_instrument
        self.transports = []  # every set_transport call, in order
        self.prepared = False
        self.closed = False

    def set_transport(self, transport):
        self.transports.append(dict(transport))

    def process(self, audio, events, rate, transport=None):  # _panic() may call this for instrument nodes
        return audio

    def prepare(self):
        self.prepared = True

    def snapshot(self):
        return {"is_instrument": self.is_instrument}

    def close(self):
        self.closed = True

    def last(self):
        return self.transports[-1] if self.transports else None


def make_engine(mode="file", paused=False, tempo=100.0, nodes=("a", "b")):
    """An Engine without its device, midi or worker startup: only the fields the transport methods use."""
    engine = patcher_engine.Engine.__new__(patcher_engine.Engine)
    graph = patcher_graph.default_graph()
    graph["nodes"] += [{"id": key, "kind": "plugin", "plugin_id": 1, "instrument": False, "identity": {"path": "x"}}
                       for key in nodes]
    engine._graph = graph
    engine.lock = threading.RLock()
    engine.render_lock = threading.RLock()
    engine.proxies = {}
    engine.instances = {}
    engine.loading = {}
    engine.errors = {}
    engine.settings = None
    engine.closed = False
    engine.source = None
    engine._midi_lock = threading.Lock()
    engine._events = []
    engine.player = FakePlayer(mode=mode, paused=paused)
    engine.adapter = patcher_engine._Adapter(engine, graph, tempo)
    return engine


@pytest.fixture()
def taps(monkeypatch):
    """stop() clears the analyzer taps; they are not part of these tests."""
    from app import patcher_taps
    monkeypatch.setattr(patcher_taps, "idle", lambda: None)


# ---------- the master tempo reaches every instance ----------

def test_master_tempo_applies_to_every_graph_instance():
    engine = make_engine()
    a, b = FakeGraphInstance(), FakeGraphInstance()
    engine.proxies = {"a": a, "b": b}
    engine.set_tempo(120)
    assert a.last()["bpm"] == 120.0 and b.last()["bpm"] == 120.0
    assert engine.adapter.bpm == 120.0


def test_a_tempo_change_while_stopped_still_reaches_the_instances():
    engine = make_engine(mode=None)
    a = FakeGraphInstance()
    engine.proxies = {"a": a}
    engine.set_tempo(64)
    assert a.last() == {"bpm": 64.0, "playing": False}


def test_a_new_instance_gets_the_master_tempo_when_it_is_ready():
    engine = make_engine(mode=None, nodes=("a",))
    engine.adapter.set_tempo(133.0)
    new = FakeGraphInstance()
    engine.loading["a"] = new
    engine._prepare("a", new)
    assert new.prepared
    assert engine.proxies["a"] is new
    assert new.transports[0] == {"bpm": 133.0, "playing": False}


def test_a_new_instance_started_while_playing_gets_the_play_state_too():
    engine = make_engine(mode="file", nodes=("a",))
    engine.adapter.set_tempo(90.0)
    new = FakeGraphInstance()
    engine.loading["a"] = new
    engine._prepare("a", new)
    assert new.transports[0] == {"bpm": 90.0, "playing": True}


def test_an_instance_that_fails_to_prepare_gets_no_transport():
    engine = make_engine(nodes=("a",))
    bad = FakeGraphInstance()
    bad.prepare = lambda: (_ for _ in ()).throw(RuntimeError("no plugin"))
    engine.loading["a"] = bad
    engine._prepare("a", bad)
    assert bad.transports == [] and "a" not in engine.proxies


def test_a_send_that_fails_does_not_stop_the_others():
    engine = make_engine()
    broken, good = FakeGraphInstance(), FakeGraphInstance()
    broken.set_transport = lambda transport: (_ for _ in ()).throw(RuntimeError("worker gone"))
    engine.proxies = {"a": broken, "b": good}
    engine.set_tempo(111)
    assert good.last()["bpm"] == 111.0


def test_the_block_path_carries_the_master_tempo_in_its_transport(monkeypatch):
    engine = make_engine(mode="file", tempo=77.0)
    seen = {}

    def fake_render(data, rate, midi, transport):
        seen.update(transport)
        return data

    monkeypatch.setattr(engine.adapter.runtime, "render", fake_render)
    import numpy as np
    engine.adapter(np.zeros((2, 8), dtype=np.float32), 48000)
    assert seen["bpm"] == 77.0 and seen["playing"] is True


# ---------- play and stop flags ----------

def test_stop_sends_playing_false_to_every_instance(taps):
    engine = make_engine(mode="file")
    a, b = FakeGraphInstance(), FakeGraphInstance()
    engine.proxies = {"a": a, "b": b}
    engine.broadcast_transport()
    assert a.last()["playing"] is True and b.last()["playing"] is True
    engine.stop()
    assert engine.player.stopped == 1
    assert a.last() == {"bpm": 100.0, "playing": False}
    assert b.last() == {"bpm": 100.0, "playing": False}


def test_play_sends_playing_true_to_every_instance():
    engine = make_engine(mode="file")
    a = FakeGraphInstance()
    engine.proxies = {"a": a}
    engine.broadcast_transport()
    assert a.last()["playing"] is True


def test_a_paused_file_is_sent_as_not_playing():
    engine = make_engine(mode="file", paused=True)
    a = FakeGraphInstance()
    engine.proxies = {"a": a}
    engine.broadcast_transport()
    assert a.last()["playing"] is False


def test_the_end_of_a_file_sends_playing_false():
    engine = make_engine(mode="file")
    a = FakeGraphInstance()
    engine.proxies = {"a": a}
    engine.broadcast_transport()
    engine.adapter.graph_event("file_ended", {"finished": True})
    assert engine.source is None
    assert a.last()["playing"] is False


def test_a_paused_browser_source_is_sent_as_not_playing(monkeypatch):
    engine = make_engine(mode="file")
    engine.source = "browser"
    from app import browser_audio
    monkeypatch.setattr(browser_audio, "active_playing", lambda: False)
    a = FakeGraphInstance()
    engine.proxies = {"a": a}
    engine.broadcast_transport()
    assert a.last()["playing"] is False


# ---------- the worker side: a change is applied once ----------

def make_buffer():
    buffer = GraphBuffer.__new__(GraphBuffer)
    buffer.mapping = None
    buffer.max_frames = 64
    buffer.last_seq = 0
    buffer._transport = {}
    return buffer


def test_worker_applies_tempo_and_play_state_once_per_change():
    player = FakePlayer()
    buffer = make_buffer()
    buffer.apply_transport(player, {"bpm": 120.0, "playing": True})
    buffer.apply_transport(player, {"bpm": 120.0, "playing": True})  # same values: nothing sent
    buffer.apply_transport(player, {"bpm": 120.0, "playing": False})
    assert player.plugin.calls == [
        {"bpm": 120.0, "playing": True, "position": None},
        {"bpm": None, "playing": False, "position": None},
    ]


def test_a_new_worker_gets_the_tempo_again():
    player = FakePlayer()
    first = make_buffer()
    first.apply_transport(player, {"bpm": 150.0, "playing": True})
    restarted = make_buffer()  # a restarted worker starts with no memory of what it was given
    restarted.apply_transport(player, {"bpm": 150.0, "playing": True})
    assert player.plugin.calls[-1]["bpm"] == 150.0


def test_block_render_path_sends_bpm_only_when_it_changes():
    player = FakePlayer()
    buffer = make_buffer()
    buffer._set_transport(player, {"transport": {"bpm": 100.0, "playing": True, "position": 0.0}})
    buffer._set_transport(player, {"transport": {"bpm": 100.0, "playing": True, "position": 0.5}})
    # the second block changes only the position, which is sent inline on every block
    assert [c["bpm"] for c in player.plugin.calls] == [100.0, None]


# ---------- the Patcher state and endpoint ----------

@pytest.fixture()
def service(monkeypatch):
    """The Patcher service with no engine, and its saved tempo restored afterwards."""
    monkeypatch.setattr(patcher_service, "_engine", None)
    monkeypatch.setattr(patcher_service, "_tempo_bpm", tempo_hint.DEFAULT_BPM)
    yield patcher_service
    settings = patcher_service._root / patcher_service.SETTINGS_NAME
    if settings.exists():
        settings.unlink()


def test_state_reports_the_master_tempo(service):
    assert service._snapshot()["tempo_bpm"] == 100.0


def test_set_tempo_saves_and_applies_to_the_engine(service):
    engine = make_engine(mode=None)
    a = FakeGraphInstance()
    engine.proxies = {"a": a}
    service._engine = engine
    assert service._set_tempo(140.0) == 140.0
    assert a.last()["bpm"] == 140.0
    saved = json.loads((service._root / service.SETTINGS_NAME).read_text(encoding="utf-8"))
    assert saved == {"tempo_bpm": 140.0}
    assert service._read_tempo() == 140.0


def test_a_saved_tempo_is_read_back_and_clamped(service):
    (service._root / service.SETTINGS_NAME).parent.mkdir(parents=True, exist_ok=True)
    (service._root / service.SETTINGS_NAME).write_text('{"tempo_bpm": 9999}', encoding="utf-8")
    assert service._read_tempo() == 300.0
    (service._root / service.SETTINGS_NAME).write_text("not json", encoding="utf-8")
    assert service._read_tempo() == tempo_hint.DEFAULT_BPM


@pytest.fixture()
def client(service):
    from fastapi.testclient import TestClient

    from app import security
    from app.web import app
    # the app only answers the hosts in security.ALLOWED_HOSTS (TrustedHostMiddleware), and a request that
    # changes something must carry the token (security.TOKEN_HEADER)
    test_client = TestClient(app, base_url="http://127.0.0.1")
    test_client.headers[security.TOKEN_HEADER] = security.TOKEN
    return test_client


def test_endpoint_clamps_and_answers_ok_and_bpm(client):
    response = client.post("/api/patcher/tempo", json={"bpm": 5})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "bpm": 20.0}
    response = client.post("/api/patcher/tempo", json={"bpm": 118.5})
    assert response.json() == {"ok": True, "bpm": 118.5}


@pytest.mark.parametrize("body", [{"bpm": "fast"}, {"bpm": None}, {"bpm": [120]}, {}, {"tempo": 120}])
def test_endpoint_rejects_a_non_number_with_422(client, body):
    assert client.post("/api/patcher/tempo", json=body).status_code == 422


def test_endpoint_rejects_nan_with_422(client):
    response = client.post("/api/patcher/tempo", content=b'{"bpm": NaN}',
                           headers={"content-type": "application/json"})  # the client's token header is kept
    assert response.status_code == 422
