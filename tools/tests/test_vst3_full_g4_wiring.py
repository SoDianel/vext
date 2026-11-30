"""End-to-end wiring tests for MIDI output (G4 follow-up):
web.py setting validation, /api/midi/devices listing, and plugin_host forwarding."""

import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app import db, fl_launch, fl_launch_api, host_worker as hw, plugin_host as ph, virtual_midi_service, web
from app.hosting import midi, midi_output


def _route_client(*paths):
    app = FastAPI()
    for route in web.app.routes:
        if getattr(route, "path", "") in paths:
            app.router.routes.append(route)
    return TestClient(app, base_url="http://127.0.0.1")


def _make_db(tmp_path, monkeypatch):
    path = str(tmp_path / "g4_wiring.db")
    db.init_db(path)
    monkeypatch.setattr(web, "DB_PATH", path)
    return path


def _midi_env(tmp_path, monkeypatch, *, owned=False, bridge_active=False, fl_port="VEXT", outputs=()):
    _make_db(tmp_path, monkeypatch)
    with db.connect(web.DB_PATH) as conn:
        db.set_setting(conn, "fl_launch_port", fl_port)
    monkeypatch.setattr(virtual_midi_service, "status",
                        lambda: {"name": "VEXT", "state": "active" if owned else "stopped", "owned": owned})
    monkeypatch.setattr(fl_launch_api, "reservation_active", lambda: bridge_active)
    monkeypatch.setattr(fl_launch, "connection", lambda conn: {"connected": bridge_active})
    monkeypatch.setattr(midi_output, "_outputs", lambda: list(enumerate(outputs)))
    monkeypatch.setattr(midi_output, "list_outputs", lambda strict=False: list(outputs))


def test_midi_output_setting_validation_and_persistence(tmp_path, monkeypatch):
    calls = []

    class FakeThread:
        def __init__(self, target, daemon):
            self.target = target
            calls.append(("thread", target.__name__, daemon))

        def start(self):
            calls.append(("start", self.target.__name__))

    monkeypatch.setattr(web.threading, "Thread", FakeThread)
    monkeypatch.setattr(web.midi_watch, "poke", lambda: calls.append(("poke",)))

    # 1. Reserved FL control port (owned virtual port) is rejected.
    _midi_env(tmp_path, monkeypatch, owned=True, bridge_active=False, outputs=["VEXT", "LoopOut"])
    client = _route_client("/api/settings/{key}", "/api/settings")

    assert web._SETTINGS_DEFAULTS["midi_output"] == ""
    r_reserved = client.put("/api/settings/midi_output", json={"value": "VEXT"})
    assert r_reserved.status_code == 400
    assert "reserved" in r_reserved.json()["detail"].lower()

    # 2. Custom FL bridge port is also rejected when bridge reservation is active.
    _midi_env(tmp_path, monkeypatch, owned=False, bridge_active=True, fl_port="FLBridge",
              outputs=["FLBridge", "LoopOut"])
    r_bridge = client.put("/api/settings/midi_output", json={"value": "flbridge"})
    assert r_bridge.status_code == 400
    assert "reserved" in r_bridge.json()["detail"].lower()

    # 3. Unknown port is rejected.
    r_unknown = client.put("/api/settings/midi_output", json={"value": "MissingPort"})
    assert r_unknown.status_code == 400
    assert "not connected" in r_unknown.json()["detail"].lower() or "isn't connected" in r_unknown.json()["detail"].lower()

    # 4. Duplicate/ambiguous WinMM output name is rejected.
    _midi_env(tmp_path, monkeypatch, owned=False, bridge_active=False, outputs=["DupOut", "DupOut", "LoopOut"])
    r_dup = client.put("/api/settings/midi_output", json={"value": "DupOut"})
    assert r_dup.status_code == 400

    # 5. Valid connected non-reserved port is accepted and applies MIDI settings live.
    calls.clear()
    r_ok = client.put("/api/settings/midi_output", json={"value": "LoopOut"})
    assert r_ok.status_code == 200 and r_ok.json() == {"ok": True}
    with db.connect(web.DB_PATH) as conn:
        assert db.get_setting(conn, "midi_output", None) == "LoopOut"
    assert calls == [("thread", "apply_midi_settings", True), ("start", "apply_midi_settings"), ("poke",)]

    # 6. Empty string "" (off) is accepted without touching WinMM output listing.
    monkeypatch.setattr(midi_output, "_outputs", lambda: pytest.fail("should not list outputs for empty value"))
    r_off = client.put("/api/settings/midi_output", json={"value": ""})
    assert r_off.status_code == 200 and r_off.json() == {"ok": True}
    with db.connect(web.DB_PATH) as conn:
        assert db.get_setting(conn, "midi_output", None) == ""


def test_midi_devices_endpoint_includes_outputs_and_reserved_outputs(tmp_path, monkeypatch):
    _midi_env(tmp_path, monkeypatch, owned=True, bridge_active=False, outputs=["VEXT", "LoopOut"])
    monkeypatch.setattr(midi, "list_inputs", lambda: [{"index": 0, "id": "Keys", "name": "Keys"}])
    monkeypatch.setattr(ph, "open_midi_inputs", lambda: {"open": ["Keys"], "failed": [], "available": ["Keys"]})

    with db.connect(web.DB_PATH) as conn:
        db.set_setting(conn, "midi_output", "VEXT")  # even if stale in DB, must not surface as active output

    client = _route_client("/api/midi/devices")
    res = client.get("/api/midi/devices")
    assert res.status_code == 200
    body = res.json()
    assert body["inputs"] == [{"id": "Keys", "name": "Keys"}]
    assert body["open"] == ["Keys"]
    assert body["failed"] == []
    assert body["reserved_inputs"] == ["VEXT"]
    assert body["outputs"] == [{"id": "VEXT", "name": "VEXT"}, {"id": "LoopOut", "name": "LoopOut"}]
    assert body["reserved_outputs"] == ["VEXT"]
    assert body["settings"]["output"] == ""


def test_plugin_host_forwards_midi_output_spawn_standby_live_and_loaded_state(monkeypatch):
    # 1. _spawn_worker passes VEXT_MIDI_OUTPUT when configured, omits when empty.
    popen_envs = []

    class FakeProc:
        def __init__(self, env):
            self.pid = 999
            self.stdin = io.StringIO()
            self.stdout = io.StringIO()
            self.stderr = io.StringIO()
            popen_envs.append(env)

        def poll(self):
            return None

    monkeypatch.setattr(ph.subprocess, "Popen", lambda *a, **kw: FakeProc(kw.get("env")))
    monkeypatch.setattr(ph._Job, "attach", staticmethod(lambda proc, limit: None))
    monkeypatch.setattr(ph, "worker_command", lambda path, args: ["python", "-m", "app.host_worker", path, *args])
    monkeypatch.setattr(ph, "worker_arch", lambda path: "x64")

    monkeypatch.setattr(ph, "_midi_settings",
                        lambda: {"inputs": "", "channel": 0, "block_pitchbend": False, "output": "LoopOut"})
    ph._spawn_worker("C:/plugin.vst3", [])
    assert popen_envs[-1]["VEXT_MIDI_OUTPUT"] == "LoopOut"

    monkeypatch.setattr(ph, "_midi_settings",
                        lambda: {"inputs": "", "channel": 0, "block_pitchbend": False, "output": ""})
    ph._spawn_worker("C:/plugin.vst3", [])
    assert "VEXT_MIDI_OUTPUT" not in popen_envs[-1]

    # 2. Standby assignment forwards midi_output in the "load" payload and host_worker._standby applies it.
    standby_proc = FakeProc({})
    monkeypatch.setattr(ph, "_take_standby", lambda: (standby_proc, None))
    monkeypatch.setattr(ph.threading, "Thread", lambda *a, **kw: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(ph, "_midi_settings",
                        lambda: {"inputs": "", "channel": 0, "block_pitchbend": False, "output": "StandbyOut"})
    session = ph._Session("C:/plugin.vst3", ("C:/plugin.vst3", []))
    load_msg = json.loads(standby_proc.stdin.getvalue().strip())
    assert load_msg["cmd"] == "load" and load_msg["midi_output"] == "StandbyOut"

    # Verify host_worker._standby applies and clears VEXT_MIDI_OUTPUT from the load message.
    monkeypatch.setattr(hw, "emit", lambda *a, **kw: None)
    monkeypatch.setattr(hw, "sys", SimpleNamespace(stdin=io.StringIO(json.dumps(load_msg) + "\n")))
    monkeypatch.delenv("VEXT_MIDI_OUTPUT", raising=False)
    job = hw._standby()
    assert job == ("C:/plugin.vst3", []) and os.environ.get("VEXT_MIDI_OUTPUT") == "StandbyOut"

    clear_msg = json.dumps({"cmd": "load", "path": "C:/plugin.vst3", "args": [], "midi_output": ""}) + "\n"
    monkeypatch.setattr(hw, "sys", SimpleNamespace(stdin=io.StringIO(clear_msg)))
    hw._standby()
    assert "VEXT_MIDI_OUTPUT" not in os.environ

    # 3. _audio_event forwards midi_out_capable into session state.
    assert ph._CLOSED["midi_out_capable"] is False
    with session.lock:
        session._audio_event("loaded", {"accepts_midi": True, "midi_out_capable": True})
    assert session.state["midi_out_capable"] is True and session.state["accepts_midi"] is True

    # 4. apply_midi_settings sends live midi_output command to open sessions (set and clear).
    sent_commands = []

    class FakeOpenSession:
        def command(self, name, **kwargs):
            sent_commands.append((name, kwargs))

    monkeypatch.setattr(ph, "_open_sessions", lambda: [FakeOpenSession()])
    monkeypatch.setattr(ph, "_release_midi", lambda: None)
    monkeypatch.setattr(ph, "_midi_settings",
                        lambda: {"inputs": ["Keys"], "channel": 2, "block_pitchbend": True,
                                 "reserved": ["VEXT"], "output": "LivePort"})
    ph.apply_midi_settings()
    assert ("midi_output", {"timeout": 10, "port": "LivePort"}) in sent_commands

    sent_commands.clear()
    monkeypatch.setattr(ph, "_midi_settings",
                        lambda: {"inputs": ["Keys"], "channel": 2, "block_pitchbend": True,
                                 "reserved": ["VEXT"], "output": ""})
    ph.apply_midi_settings()
    assert ("midi_output", {"timeout": 10, "port": ""}) in sent_commands
