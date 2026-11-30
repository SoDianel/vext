"""Worker reuse and session lifecycle characterization without launching processes."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace as NS

os.environ.setdefault("VEXT_ROOT", tempfile.mkdtemp(prefix="vext-sonar-sessions-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest
from app import db, plugin_host as ph


class Process:
    def __init__(self, messages=(), returncode=0, broken=False):
        self.stdout = io.StringIO("\n".join(json.dumps(m) for m in messages))
        self.stdin = io.StringIO()
        self.pid = 42
        self.returncode = returncode
        if broken:
            self.stdin.close()

    def poll(self):
        return self.returncode

    def wait(self, timeout):
        return self.returncode


@pytest.mark.parametrize("reusable,broken,spare_present,arch", [
    (False, False, True, "x64"), (True, False, True, "x64"),
    (False, True, True, "x64"), (True, True, True, "x64"),
    (False, False, False, "x64"), (False, False, True, "x86"),
])
def test_capture_worker_reuses_or_replaces_spares(monkeypatch, reusable, broken, spare_present, arch):
    calls = []
    proc = Process(returncode=None, broken=broken)
    job = NS(close=lambda: calls.append("close"))
    spare = (proc, job) if spare_present else None
    spawned = Process(returncode=None)
    spares = NS(waves_worker=lambda p: calls.append("waves") or (spare, True),
                take=lambda: calls.append("take") or spare, fill=lambda: calls.append("fill"))
    monkeypatch.setattr(ph, "worker_arch", lambda p: arch)
    monkeypatch.setattr(ph, "kill_tree", lambda p: calls.append("kill"))
    monkeypatch.setattr(ph, "_spawn_worker", lambda p, a: calls.append("spawn") or (spawned, None))
    args = ["--format", "VST3"]
    result = ph._capture_worker({"format": "WAVES" if reusable else "VST3"}, spares, "shell", args)
    reused = spare_present and arch == "x64" and not broken
    assert result[0] is (proc if reused else spawned)
    assert ("spawn" in calls) == (not reused)
    assert ("kill" in calls) == (broken and spare_present and arch == "x64")
    assert ("fill" in calls) == (not reusable or broken)
    if reused:
        assert json.loads(proc.stdin.getvalue()) == {"cmd": "load", "path": "shell", "args": args}


@pytest.mark.parametrize("ready,memory,cancelled,returncode,keep", [
    (True, None, False, None, True), (False, None, False, None, False),
    (True, "limit", False, None, False), (True, None, True, None, False),
    (True, None, False, 0, False),
])
def test_finish_capture_worker_reuses_only_healthy_live_workers(monkeypatch, ready, memory, cancelled, returncode, keep):
    calls = []
    proc = Process(returncode=returncode)
    job = NS(close=lambda: calls.append("close"))
    finished = threading.Event()
    monkeypatch.setattr(ph, "memory_reason", lambda j: memory)
    monkeypatch.setattr(ph, "kill_tree", lambda p: calls.append("kill"))
    monkeypatch.setattr(ph, "_pictures", {"cancelled": cancelled})
    monkeypatch.setattr(ph, "_pictures_current", {"procs": {proc}})
    assert ph._finish_capture_worker(finished, job, ready, proc) == (memory, keep)
    assert finished.is_set()
    assert not ph._pictures_current["procs"]
    assert calls == ([] if keep else ["kill", "close"])


@pytest.mark.parametrize("loaded,elapsed,timeout", [(False, 10000, True), (True, 10000, True), (True, 0, False)])
def test_capture_watchdog_distinguishes_load_and_draw(monkeypatch, loaded, elapsed, timeout):
    killed = []
    proc = Process(returncode=None)
    waits = iter([False, True])
    finished = NS(wait=lambda n: next(waits))
    phase = {"loaded": loaded, "since": 0, "timed_out": False}
    monkeypatch.setattr(ph.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(ph, "kill_tree", killed.append)
    ph._capture_watchdog(finished, proc, phase)()
    assert phase["timed_out"] == timeout
    assert killed == ([proc] if timeout else [])


def session_shell():
    session = ph._Session.__new__(ph._Session)
    session.state = {**ph._CLOSED, "gain": {}, "live": None}
    session.lock = threading.Lock()
    session.timings = {}
    session.started_at = 0
    session.host_path = "fixture.vst3"
    session.graph = False
    session._loaded = False
    session._usage_recorded = True
    session._issue = None
    session._acks = {}
    session._now_playing = ""
    session.closing = False
    return session


def test_reader_dispatches_real_audio_and_window_events_in_order(monkeypatch):
    session = session_shell()
    messages = [
        {"event": "loaded", "load_s": 2, "no_output": True, "live_port": 12, "live_key": "test"},
        {"event": "editor", "hwnd": 5, "width": 300, "height": 200, "hidden": True},
        {"event": "revealed"}, {"event": "editor", "hidden": True},
        {"event": "gain", "in_db": 2},
        {"event": "playing", "file": "a.wav", "position_s": 1, "note": "fallback", "paused": True},
        {"event": "position", "position_s": 2, "balance_db": 3, "rec_dirty": "recording", "buffering": False},
        {"event": "record", "on": True}, {"event": "paused", "position_s": 3}, {"event": "resumed"},
        {"event": "live_started", "rate": 48000, "out_rate": 44100, "block": 256, "note": "live"},
        {"event": "live", "frames_in": 10}, {"event": "live_stopped"},
        {"event": "live", "frames_in": 20}, {"event": "bypass", "on": True},
        {"event": "mix", "on": True}, {"event": "hotkey", "seq": 8},
        {"event": "stopped", "finished": True, "position_s": 4},
        {"event": "status", "dialog": True, "message": "dialog"},
        {"event": "ack", "id": 9, "result": {"ok": True}}, {"event": "closed"}]
    session.proc = Process(messages)
    session.proc.stdout = io.StringIO("bad json\n" + session.proc.stdout.getvalue())
    waiter = {"done": threading.Event()}
    session._acks[9] = waiter
    calls, records, snapshots = [], [], []
    session._after_load = lambda: None
    session._audio_event = lambda *a: calls.append(("audio", a[0]))
    session._transport_event = lambda event: calls.append(("transport", event))
    monkeypatch.setattr(ph, "ensure_standby", lambda **k: calls.append(("standby", k)))
    monkeypatch.setattr(ph, "record_result", lambda *a, **k: records.append((a, k)))
    monkeypatch.setattr(ph, "_record_news", lambda msg: records.append(msg))
    monkeypatch.setattr(ph, "_changed", lambda: snapshots.append(dict(session.state)))
    monkeypatch.setattr(ph, "_session_reader_closed", lambda s, clean: calls.append(("closed", clean)))
    monkeypatch.setattr(ph.threading, "Thread", lambda **k: NS(start=lambda: calls.append(("thread", k["daemon"]))))
    session._read()
    assert calls[-1] == ("closed", True)
    assert session._loaded and session.live_port == 12 and session.live_key == "test"
    assert session.state["editor_hwnd"] is None  # closed clears the editor handle
    assert not session.state["editor_hidden"]
    assert session.state["gain"]["balance_db"] == 3
    assert session.state["position_s"] == 4 and session.state["space_seq"] == 8
    assert session.state["bypass"] and not session.state["mix"]
    assert waiter["done"].is_set() and waiter["result"] == {"ok": True}
    assert {"dirty": "recording"} in records and {"on": True} in records
    assert len([c for c in calls if c[0] == "standby"]) == 1
    assert any(s.get("source_kind") == "browser" for s in snapshots)
    assert all(calls.index(("audio", event)) < calls.index(("transport", event))
               for event in {c[1] for c in calls if c[0] == "audio"})


@pytest.mark.parametrize("loaded,code,message,issue", [
    (False, "failed", "Can't open this plugin: broken", {"code": "failed", "reason": "broken"}),
    (True, "failed", "broken", None), (False, None, None, None),
])
def test_session_error_and_unknown_ack_preserve_issue_rules(loaded, code, message, issue):
    session = session_shell()
    session._loaded = loaded
    logged = []
    session._log_error = lambda *a: logged.append(a)
    assert not ph._session_result_event(session, session.state, "error", {"code": code, "message": message}, False)
    assert session._issue == issue
    assert logged == [(message or "unknown error", code)]
    assert ph._session_result_event(session, session.state, "ack", {"id": 100}, True)


@pytest.mark.parametrize("failed", [False, True])
def test_loaded_usage_records_once_but_reports_each_load(monkeypatch, failed):
    session = session_shell()
    session._usage_recorded = False
    session.graph = True
    session._log_source = lambda: "fixture"
    calls = []
    def execute(*args):
        calls.append(args)
        if failed:
            raise RuntimeError("db unavailable")
    monkeypatch.setattr(db, "connect", lambda p: contextlib.nullcontext(NS(execute=execute)))
    monkeypatch.setattr(ph, "record_result", lambda *a, **k: calls.append("result"))
    monkeypatch.setattr(ph.logbuf, "add", lambda *a: calls.append(("log", a)))
    ph._session_loaded_event(session, "status", {})
    ph._session_loaded_event(session, "loaded", {})
    ph._session_loaded_event(session, "loaded", {})
    assert session._usage_recorded
    assert calls.count("result") == 2
    assert len([c for c in calls if isinstance(c, tuple) and c[0].startswith("INSERT")]) == 1
    assert any(isinstance(c, tuple) and c[0] == "log" for c in calls) == failed


@pytest.mark.parametrize("clean,memory,loaded,closing,returncode", [
    (True, None, True, False, 0), (False, None, True, False, 1),
    (False, "limit", False, False, 1), (False, None, True, True, 1),
])
def test_reader_close_awakens_waiters_before_closing_job(monkeypatch, clean, memory, loaded, closing, returncode):
    session = session_shell()
    session._loaded, session.closing = loaded, closing
    session.state["recording"] = True
    calls = []
    session.proc = Process(returncode=returncode)
    waiter = threading.Event()
    session._acks[1] = {"done": waiter}
    def close_job():
        assert waiter.is_set()
        calls.append("close")
    session.job = NS(limit_gb=2, peak_mb=lambda: 100, close=close_job)
    session._drop_tap = lambda: calls.append("tap")
    session._sound_crash = lambda c: calls.append(("sound", c))
    session._failure_report = lambda *a: "report"
    session._log_source = lambda: "fixture"
    session._log_windows_report = lambda pid: None
    monkeypatch.setattr(ph, "memory_reason", lambda j: memory)
    monkeypatch.setattr(ph, "_record_news", lambda msg: calls.append(msg))
    monkeypatch.setattr(ph, "_record_load_failure", lambda s: calls.append("failure"))
    monkeypatch.setattr(ph, "_changed", lambda: calls.append("changed"))
    monkeypatch.setattr(ph.logbuf, "add", lambda *a: calls.append("log"))
    monkeypatch.setattr(ph.threading, "Thread", lambda **k: NS(start=lambda: calls.append("windows-report")))
    ph._session_reader_closed(session, clean)
    assert calls[0] == "tap" and calls[-2:] == ["close", "changed"]
    assert session.state["memory"] == {"limit_gb": 2, "peak_mb": 100}
    assert {"on": False, "ended": True} in calls
    assert ("log" in calls) == (not clean and not closing)
    assert ("windows-report" in calls) == (not clean and not closing and bool(returncode))


@pytest.mark.parametrize("loaded,code,records", [(False, "failed", True), (False, "dialog", False),
                                                 (False, "blank", False), (True, "failed", False)])
def test_capture_errors_record_only_real_load_failures(monkeypatch, loaded, code, records):
    calls = []
    monkeypatch.setattr(ph, "record_result", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(ph, "_dialog_reason", lambda s: "dialog reason")
    result = ph._capture_error_event({"code": code, "message": "Can't open this plugin: broken"},
                                    {"loaded": loaded}, {"host_path": "fixture"})
    assert result == {"ok": False, "code": code, "reason": "dialog reason" if code == "dialog" else "broken"}
    assert bool(calls) == records


@pytest.mark.parametrize("result,cancelled,memory,timed_out,loaded,code", [
    (None, True, None, False, False, None), ({"ok": True}, True, None, False, False, None),
    (None, False, "limit", False, False, "memory"), (None, False, None, True, False, "timeout"),
    (None, False, None, True, True, "timeout"), (None, False, None, False, True, "crashed"),
    (None, False, None, False, False, "crashed"),
])
def test_capture_outcome_precedence(monkeypatch, result, cancelled, memory, timed_out, loaded, code):
    monkeypatch.setattr(ph, "_pictures", {"cancelled": cancelled})
    outcome = ph._capture_outcome(result, {"timed_out": timed_out, "loaded": loaded}, memory, {"total": 2})
    if outcome is None:
        assert cancelled and result is None
    else:
        assert outcome.get("code") == code and outcome["timings"] == {"total": 2}


@pytest.mark.parametrize("loaded,closing,code,fmt", [
    (True, False, "crashed", "VST3"), (False, True, "crashed", "VST3"),
    (False, False, "crashed", "VST3"), (False, False, "timeout", "VST3"),
    (False, False, "failed", "VST3"), (False, False, "crashed", "VST2"),
])
def test_load_failure_records_only_real_load_failures(monkeypatch, loaded, closing, code, fmt):
    """VST3 has one host (VEXT's own): a failure is recorded as is, with no route to escalate to."""
    session = session_shell()
    session._loaded, session.closing = loaded, closing
    session.launch_args = ["--format", fmt]
    session._issue = {"code": code, "reason": "broken."}
    records = []
    monkeypatch.setattr(ph, "record_result", lambda *a, **k: records.append((a, k)))
    ph._record_load_failure(session)
    if loaded or closing:
        assert not records
        return
    assert session.state["host_issue"] == {"code": code, "reason": "broken.", "retry": code in ph.RETRY_CODES}
    assert records == [((session.host_path,), {"ok": False, "code": code, "reason": "broken."})]


def test_load_failure_defaults_to_crashed_issue(monkeypatch):
    session = session_shell()
    session.launch_args = ["--format", "VST2"]
    calls = []
    monkeypatch.setattr(ph, "record_result", lambda *a, **k: calls.append(k))
    ph._record_load_failure(session)
    assert calls == [{"ok": False, "code": "crashed", "reason": "the plugin crashed while loading"}]


def test_vst3_route_ladder_is_gone():
    """pedalboard and its safe/native route ladder were removed: nothing may still escalate routes."""
    for name in ("escalate_vst3_route", "confirm_vst3_route", "_escalate_probe_route", "VST3_ROUTES", "VST3_RETRY_NOTE"):
        assert not hasattr(ph, name), name


@pytest.mark.parametrize("ok,instrument,rendered,returncode,cancelled,action", [
    (True, True, None, -1, False, "crash"), (True, True, True, 0, False, "clear"),
    (True, True, False, -1, False, None), (True, True, None, 1, False, None),
    (False, True, True, 0, False, None), (True, False, True, 0, False, None),
    (True, True, True, 0, True, None),
])
def test_probe_sound_crash_requires_missing_render_after_abnormal_exit(monkeypatch, ok, instrument, rendered, returncode, cancelled, action):
    calls = []
    monkeypatch.setattr(ph, "_check", {"cancelled": cancelled})
    monkeypatch.setattr(ph, "record_sound_crash", lambda p: calls.append(("crash", p)))
    monkeypatch.setattr(ph, "clear_sound_crash", lambda p: calls.append(("clear", p)))
    ph._probe_sound_result({"ok": ok}, instrument, rendered, Process(returncode=returncode), {"host_path": "fixture"})
    assert calls == ([(action, "fixture")] if action else [])


@pytest.mark.parametrize("ok,tail", [(True, []), (False, []), (False, ["last diagnostic"])])
def test_probe_outcome_log_consumes_stderr_tail(monkeypatch, ok, tail):
    messages = []
    monkeypatch.setattr(ph, "_stderr_tails", {42: tail})
    monkeypatch.setattr(ph, "describe_exit", lambda code: "access violation")
    monkeypatch.setattr(ph.logbuf, "add", lambda *a: messages.append(a))
    ph._log_probe_outcome({"ok": ok, "code": "crashed", "reason": "broken"},
                          {"name": "Fixture", "host_path": "fixture", "format": "VST3"}, Process())
    assert not ph._stderr_tails
    if ok:
        assert not messages
    else:
        assert messages[0][0] == "check:Fixture" and messages[0][2] == "warning"
        assert "access violation" in messages[0][1]
        assert ("last diagnostic" in messages[0][1]) == bool(tail)


@pytest.mark.parametrize("crashed,error,known", [(True, "The plugin host stopped unexpectedly", True),
    (True, "The plugin host stopped unexpectedly", False), (False, "The plugin host stopped unexpectedly", True),
    (True, "The plugin stopped: limit.", True)])
def test_crash_description_only_rewrites_unexplained_known_exit(monkeypatch, crashed, error, known):
    session = session_shell()
    session.proc = Process(returncode=-1)
    session.state["error"] = error
    monkeypatch.setattr(ph, "_EXIT_CODES", {0xFFFFFFFF: "access violation: details"} if known else {})
    ph._describe_session_crash(session, crashed, error)
    assert session.state["error"] == ("The plugin host crashed: access violation. Details are in the Log."
        if crashed and known and error.startswith("The plugin host stopped unexpectedly") else error)
