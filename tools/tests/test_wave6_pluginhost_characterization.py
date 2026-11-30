"""Wave 6 extraction guards for app/plugin_host.py: synchronous fakes, no worker, plugin or device.

These pin the CURRENT behavior of the functions tools/sonarqube/wave6-plan-plugin-host.md plans to
extract from (_Session._audio_event, _Session._after_load, _host_issue, _PictureJob.add, _finish_item,
_after_capture, pictures_start). They characterize what the code does today, including odd corners;
they do not prescribe new behavior. Everything runs in a temporary VEXT_ROOT.

Run:  .venv-native\\Scripts\\python.exe -m pytest tools\\tests\\test_wave6_pluginhost_*.py -q
"""
import atexit
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
WORK = tempfile.mkdtemp(prefix="vext-wave6-pluginhost-")
os.environ.setdefault("VEXT_ROOT", WORK)
atexit.register(shutil.rmtree, WORK, ignore_errors=True)

import pytest  # noqa: E402

from app import metadata_jobs  # noqa: E402
from app import plugin_host as ph  # noqa: E402
from app.hosting import deps, waves  # noqa: E402


class CheckedLock:
    """Detects a moved critical-section boundary without scheduling threads."""

    def __init__(self):
        self.held = False
        self.entries = 0

    def __enter__(self):
        assert not self.held, "lock re-entered"
        self.held = True
        self.entries += 1
        return self

    def __exit__(self, *args):
        self.held = False

    def notify_all(self):
        assert self.held, "notify_all outside the lock"


class NoLock:
    """The caller already holds the session lock: the code under test must not take it."""

    def __enter__(self):
        raise AssertionError("lock acquired by code that runs under the caller's lock")

    def __exit__(self, *args):
        return False


@pytest.fixture
def pictures_globals(monkeypatch):
    """Saves and restores the module-level picture-job state these tests touch."""
    monkeypatch.setattr(ph, "memory_limit_gb", lambda: 1)
    saved = (dict(ph._pictures), list(ph._pictures["results"]), list(ph._pictures["items"]),
             dict(ph._pictures_current), list(ph._pictures_current["names"]), ph._capture_job,
             list(ph._capture_counter))
    ph._pictures.update(running=False, total=0, done=0, ok=0, failed=0, skipped=0, current=None,
                        started_at=None, finished_at=None, cancelled=False, results=[], id=None, verb=None,
                        options={}, items=[])
    yield
    pictures, results, items, current, names, job, counter = saved
    ph._pictures.clear()
    ph._pictures.update(pictures, results=results, items=items)
    ph._pictures_current.clear()
    ph._pictures_current.update(current, names=names)
    ph._capture_job = job
    ph._capture_counter[:] = counter


# ---------------------------------------------------------------- _Session._audio_event (line 1140)

def audio_session(**state):
    s = object.__new__(ph._Session)
    s.state = {**ph._CLOSED, "audio": None, "midi": None, "signal": None, "message": "m0", "error": "e0",
               "sound_off": "off0", "source_kind": None, "accepts_midi": False, **state}
    s._sound_since = None
    s._sound_proven = False
    s.host_path = "C:/fixture.vst3"
    s.lock = NoLock()
    return s


def test_audio_event_loaded_resets_midi_and_accepts_midi():
    s = audio_session()
    s._audio_event("loaded", {"event": "loaded", "accepts_midi": 1})
    assert s.state["accepts_midi"] is True
    assert s.state["midi"] == {"inputs": None, "count": 0, "last": "", "held": 0}
    assert s.state["audio"] is None and s.state["error"] == "e0"


@pytest.mark.parametrize("event", ["playing", "live_started"])
def test_audio_event_playing_and_live_started_only_reset_audio(event):
    s = audio_session(source_kind="file", signal={"on": True})
    s._audio_event(event, {"audio": None, "note": "ignored"})
    assert s.state["audio"] == {"xruns": 0, "peak_out": 0.0}
    assert s.state["signal"] is None  # via _signal_audio_event
    assert s.state["source_kind"] == "file" and s.state["message"] == "m0" and s.state["error"] == "e0"
    assert s.state["sound_off"] == "off0" and s._sound_since is None


@pytest.mark.parametrize("note,message", [("hello", "hello"), (None, ""), ("", "")])
def test_audio_event_instrument_started(monkeypatch, note, message):
    monkeypatch.setattr(ph.time, "monotonic", lambda: 123.5)
    s = audio_session(source_kind="file")
    s._audio_event("instrument_started", {"audio": {"rate": 44100}, "note": note})
    assert s.state["audio"] == {"rate": 44100, "xruns": 0, "peak_out": 0.0}
    assert s._sound_since == 123.5
    assert s.state["source_kind"] == "instrument" and s.state["sound_off"] is None
    assert s.state["error"] is None and s.state["message"] == message


@pytest.mark.parametrize("event", ["stopped", "live_stopped"])
def test_audio_event_stopped_and_live_stopped_clear_audio_only(event):
    s = audio_session(audio={"xruns": 1}, source_kind="instrument")
    s._sound_since = 5.0
    s._audio_event(event, {})
    assert s.state["audio"] is None
    assert s.state["source_kind"] == "instrument" and s.state["message"] == "m0" and s._sound_since == 5.0


def test_audio_event_instrument_stopped_while_instrument_is_the_source():
    s = audio_session(audio={"xruns": 1}, source_kind="instrument")
    s._sound_since = 5.0
    s._audio_event("instrument_stopped", {})
    assert s.state["audio"] is None and s._sound_since is None
    assert s.state["source_kind"] is None and s.state["message"] == ""


def test_audio_event_instrument_stopped_keeps_another_source():
    s = audio_session(audio={"xruns": 1}, source_kind="file")
    s._sound_since = 5.0
    s._audio_event("instrument_stopped", {})
    assert s.state["audio"] is None and s._sound_since is None
    assert s.state["source_kind"] == "file" and s.state["message"] == "m0"


def test_audio_event_progress_and_midi_routing():
    s = audio_session(audio={"xruns": 0, "peak_out": 0.0}, midi={"inputs": None, "count": 0, "last": "", "held": 0})
    s._audio_event("position", {"xruns": 3, "peak_out": 0.5, "unrelated": 1})
    assert s.state["audio"] == {"xruns": 3, "peak_out": 0.5}
    s._audio_event("midi", {"count": 4, "last": "C4", "other": 1})
    assert s.state["midi"] == {"inputs": None, "count": 4, "last": "C4", "held": 0}
    s._audio_event("midi_inputs", {"open": ["a"], "failed": None})
    assert s.state["midi"]["inputs"] == {"open": ["a"], "failed": [], "available": []}


def test_audio_event_signal_and_unhandled_events():
    s = audio_session(audio={"xruns": 0}, signal={"on": True})
    s._audio_event("closed", {})
    assert s.state["signal"] is None and s.state["audio"] == {"xruns": 0}
    s._audio_event("bypass", {"on": True})
    assert s.state["audio"] == {"xruns": 0}
    s._audio_event("signal_started", {"audio": {"rate": 1}, "note": "n"})
    assert s.state["source_kind"] == "signal" and s.state["audio"] == {"rate": 1}


# ---------------------------------------------------------------- _Session._after_load (line 1226)

class AfterLoadSession:
    _after_load = ph._Session._after_load
    _send_initial_gain = getattr(ph._Session, "_send_initial_gain", None)

    def __init__(self, fmt="VST3", editor_only=False, instrument=False, closing=False,
                 fail=None, start_error=None):
        self.host_path = "C:/fixture.vst3"
        self.lock = CheckedLock()
        self.closing = closing
        self.state = {"is_instrument": instrument}
        self.calls = []
        self.fail = fail or {}
        self.start_error = start_error
        self.snap = {"format": fmt, "editor_only": editor_only, "is_instrument": instrument}

    def snapshot(self):
        assert not self.lock.held
        return dict(self.snap)

    def send(self, name, **kwargs):
        assert not self.lock.held
        self.calls.append(("send", name, kwargs))

    def command(self, name, **kwargs):
        assert not self.lock.held
        self.calls.append(("command", name, kwargs))
        if name in self.fail:
            raise self.fail[name]

    def _send_tap(self):
        self.calls.append(("tap",))

    def start_sound(self):
        assert not self.lock.held
        self.calls.append(("start_sound",))
        if self.start_error:
            raise self.start_error

    def names(self):
        return [c[1] if len(c) > 1 else c[0] for c in self.calls]


@pytest.fixture
def after_load_env(monkeypatch):
    env = SimpleNamespace(auto_balance=False, crash=None, crash_calls=[], released=[])
    monkeypatch.setattr(ph, "_midi_settings", lambda: {"inputs": "in", "channel": 3})
    monkeypatch.setattr(ph, "_release_midi", lambda: env.released.append(True))
    monkeypatch.setattr(ph, "_auto_balance_on", lambda: env.auto_balance)

    def sound_crash(path):
        env.crash_calls.append(path)
        return env.crash
    monkeypatch.setattr(ph, "sound_crash", sound_crash)
    return env


def test_after_load_never_restores_state_and_has_no_restore_warning(after_load_env):
    assert not hasattr(ph._Session, "_apply_initial_restore")
    s = AfterLoadSession()
    s._after_load()
    assert s.names() == ["tap", "gain", "midi_inputs"]
    assert "graph_set_state" not in s.names()
    assert "restore_warning" not in s.state
    assert after_load_env.released == [True] and after_load_env.crash_calls == []


@pytest.mark.parametrize("auto,expected", [(True, True), (False, False)])
def test_after_load_default_gain_and_auto_balance(after_load_env, auto, expected):
    after_load_env.auto_balance = auto
    before = dict(ph._GAIN_DEFAULT)
    s = AfterLoadSession()
    s._after_load()
    gain = [c for c in s.calls if c[1:2] == ("gain",)][0][2]
    assert gain == {"timeout": 5, **before, "auto_balance": expected}
    assert ph._GAIN_DEFAULT == before
    assert "graph_set_state" not in s.names()
    assert "restore_warning" not in s.state


def test_after_load_gain_host_error_is_swallowed(after_load_env):
    s = AfterLoadSession(fail={"gain": ph.HostError("no gain")})
    s._after_load()
    assert s.names() == ["tap", "gain", "midi_inputs"]
    assert "error" not in s.state


def test_after_load_midi_inputs_host_error_is_swallowed(after_load_env):
    s = AfterLoadSession(fail={"midi_inputs": ph.HostError("no midi")}, instrument=True)
    s._after_load()
    assert s.names() == ["tap", "gain", "midi_inputs", "start_sound"]


def test_after_load_editor_only_does_not_start_audio(after_load_env):
    s = AfterLoadSession(editor_only=True, instrument=True)
    s._after_load()
    assert s.calls == []






def test_after_load_effect_stops_after_midi(after_load_env):
    s = AfterLoadSession()
    s._after_load()
    assert s.names() == ["tap", "gain", "midi_inputs"]
    assert after_load_env.crash_calls == []


def test_after_load_closing_instrument_does_not_start_sound(after_load_env):
    s = AfterLoadSession(instrument=True, closing=True)
    s._after_load()
    assert "start_sound" not in s.names() and after_load_env.crash_calls == []


def test_after_load_recorded_crash_keeps_sound_off(after_load_env):
    after_load_env.crash = {"at": "2026-11-01T10:00:00", "native_adapter": None}
    s = AfterLoadSession(instrument=True)
    s._after_load()
    assert "start_sound" not in s.names()
    assert s.state["sound_off"] == ("It crashed the last time VEXT played it (2026-11-01), so its sound is off. "
                                    "Its window still works.")






def test_after_load_non_native_crash_ignores_adapter(after_load_env):
    after_load_env.crash = {"at": "2026-11-03T10:00:00", "native_adapter": -5}
    s = AfterLoadSession(instrument=True)
    s._after_load()
    assert "start_sound" not in s.names() and "2026-11-03" in s.state["sound_off"]


def test_after_load_start_sound_host_error_is_reported(after_load_env):
    s = AfterLoadSession(instrument=True, start_error=ph.HostError("device busy"))
    s._after_load()
    assert s.names() == ["tap", "gain", "midi_inputs", "start_sound"]
    assert s.state["error"] == "device busy"


# ---------------------------------------------------------------- _host_issue (line 1526)

def catalog_row(fmt="VST3", path="C:/p/Fixture.vst3", status="ok", reason=None, bitness=64):
    return {"format": fmt, "host_path": path, "status": status, "status_reason": reason, "bitness": bitness}


@pytest.fixture
def issue_env(monkeypatch):
    env = SimpleNamespace(exists=True, native=None, binary="bin", arches=[], shell=("C:/shell.vst3", "VST3"),
                          names=None, pick=True, last=None, x86=["x86"], exists_calls=[], native_calls=[])

    def exists(p):
        env.exists_calls.append(p)
        return env.exists
    monkeypatch.setattr(ph.os.path, "exists", exists)
    monkeypatch.setattr(ph.os.path, "isdir", lambda p: p.endswith("bundle.vst3"))

    monkeypatch.setattr(deps, "vst3_binary", lambda p: env.binary)
    monkeypatch.setattr(deps, "bundle_arches", lambda p: env.arches)
    monkeypatch.setattr(waves, "find_shell", lambda p: env.shell)
    monkeypatch.setattr(waves, "bundle_version", lambda p: "15")
    monkeypatch.setattr(waves, "pick", lambda name, names: env.pick)
    monkeypatch.setattr(ph, "_cached_shell_names", lambda shell, cache: env.names)
    monkeypatch.setattr(ph, "last_result", lambda p: env.last)
    monkeypatch.setattr(ph, "x86_worker", lambda: env.x86)
    return env


def test_host_issue_static_rules_in_order(issue_env):
    assert ph._host_issue(catalog_row(fmt="AU"), set(), {}) == {"code": "format", "reason": ph._format_reason("AU")}
    assert ph._host_issue(catalog_row(status="broken", reason="bad"), set(), {}) == {
        "code": "flagged", "reason": "it is flagged in the catalog (bad)"}
    assert ph._host_issue(catalog_row(status="broken"), set(), {})["reason"] == "it is flagged in the catalog (broken)"
    assert ph._host_issue(catalog_row(status="broken"), {"C:/p/Fixture.vst3"}, {})["code"] == "flagged"
    assert ph._host_issue(catalog_row(), {"C:/p/Fixture.vst3"}, {}) == {"code": "quarantined",
                                                                      "reason": "it is in the quarantine"}
    issue_env.exists = False
    assert ph._host_issue(catalog_row(), set(), {}) == {"code": "missing",
                                                        "reason": "the plugin file no longer exists"}


def test_host_issue_waves_existence_checks_the_bundle(issue_env):
    path = waves.variant_path("C:/Waves/Plug-Ins V15/C1.bundle", "C1 comp Stereo")
    issue_env.exists = False
    ph._host_issue(catalog_row(fmt="WAVES", path=path), set(), {})
    assert issue_env.exists_calls == [waves.bundle_path(path)]


def test_host_issue_unsupported_format_precedes_bitness_checks(issue_env):
    assert ph._host_issue(catalog_row(fmt="FL-NATIVE", bitness=32), set(), {}) == {
        "code": "format", "reason": ph._format_reason("FL-NATIVE")}
    assert issue_env.native_calls == []
    issue_env.x86 = None
    assert ph._host_issue(catalog_row(fmt="VST2", path="C:/p/a.dll", bitness=32), set(), {}) == {
        "code": "bitness", "reason": ph.BITNESS_REASON}
    issue_env.x86 = ["x86"]
    assert ph._host_issue(catalog_row(fmt="VST2", path="C:/p/a.dll", bitness=32), set(), {}) is None






def test_host_issue_vst3_bundle_checks_only_directories(issue_env):
    bundle = catalog_row(path="C:/p/bundle.vst3")
    issue_env.binary = None
    issue_env.arches = ["x86-win"]
    assert ph._host_issue(bundle, set(), {}) == {"code": "bitness",
                                                 "reason": "it is a 32-bit plugin (its bundle has no 64-bit binary)"}
    issue_env.arches = []
    assert ph._host_issue(bundle, set(), {}) == {"code": "damaged",
                                                 "reason": "the bundle has no Windows 64-bit binary"}
    assert ph._host_issue(catalog_row(path="C:/p/file.vst3"), set(), {}) is None
    issue_env.binary = "bin"
    issue_env.last = {"ok": False, "code": None, "reason": None, "at": "t2", "native_adapter": None}
    assert ph._host_issue(bundle, set(), {}) == {"code": "failed", "reason": "it failed to load", "at": "t2"}


def test_host_issue_waves_shell_and_license(issue_env):
    row = catalog_row(fmt="WAVES", path=waves.variant_path("C:/Waves/Plug-Ins V15/C1.bundle", "C1 comp Stereo"))
    issue_env.shell = None
    assert ph._host_issue(row, set(), {}) == {"code": "no_shell", "reason": "no 64-bit WaveShell V15 is installed"}
    issue_env.shell = ("C:/shell.vst3", "VST3")
    assert ph._host_issue(row, set(), {}) is None  # names unknown: openable
    issue_env.names, issue_env.pick = ["Other"], None
    assert ph._host_issue(row, set(), {})["code"] == "not_licensed"
    issue_env.pick = "C1 comp Stereo"
    assert ph._host_issue(row, set(), {}) is None


def test_host_issue_recorded_results(issue_env):
    row = catalog_row(fmt="VST2", path="C:/p/a.dll")
    issue_env.last = {"ok": True, "code": None, "reason": None, "at": "t"}
    assert ph._host_issue(row, set(), {}) is None
    issue_env.last = {"ok": False, "code": "bitness", "reason": "32", "at": "t"}
    assert ph._host_issue(row, set(), {}) is None  # stale: the 32-bit host exists now
    issue_env.x86 = None
    assert ph._host_issue(row, set(), {}) == {"code": "bitness", "reason": "32", "at": "t"}


def test_host_issue_wrapper_adds_retry(issue_env):
    issue_env.last = {"ok": False, "code": "timeout", "reason": "slow", "at": "t"}
    assert ph.host_issue(catalog_row(), set(), {}) == {"code": "timeout", "reason": "slow", "at": "t", "retry": True}
    issue_env.exists = False
    assert ph.host_issue(catalog_row(), set(), {})["retry"] is False
    issue_env.exists = True
    issue_env.last = None
    assert ph.host_issue(catalog_row(), set(), {}) is None


# ---------------------------------------------------------------- _PictureJob.add (line 2566)

BUNDLE = "C:\\Waves\\Plug-Ins V15\\C1.bundle"
_row_ids = iter(range(5000, 100000))


def prow(fmt="CLAP", name=None, path=None, vendor="Acme"):
    i = next(_row_ids)
    return {"id": i, "name": name if name is not None else f"P{i}", "vendor": vendor, "format": fmt,
            "host_path": path or f"C:\\plugins\\p{i}.clap"}


def wrow(shell_name):
    return prow("WAVES", shell_name, waves.variant_path(BUNDLE, shell_name), "Waves")


@pytest.fixture
def picture_job(pictures_globals, monkeypatch):
    monkeypatch.setattr(ph, "_picture_order", lambda rows: list(rows))  # isolate from recorded load times
    return ph._PictureJob("fixture", None, None)


def test_picture_job_add_lone_rows_dedup_and_items(picture_job):
    a, b = prow(name=""), prow(name="B")
    label = lambda r: r["name"]  # noqa: E731
    assert picture_job.add([a, b, a], label, {b["id"]: 0}, share_layouts=True) == 2
    assert picture_job.names == {a["id"]: os.path.basename(a["host_path"]), b["id"]: "B"}
    assert picture_job.cls == {a["id"]: 1, b["id"]: 0}
    assert [r["id"] for r in picture_job.pending] == [b["id"], a["id"]]  # reorder: class first, stable
    assert picture_job.groups[a["id"]] == {"key": ("#", a["id"]), "rep": a, "members": [], "failed": []}
    assert picture_job.open_groups == {}
    assert [i["id"] for i in ph._pictures["items"]] == [a["id"], b["id"]]
    assert ph._pictures["items"][0] == {"id": a["id"], "name": os.path.basename(a["host_path"]), "state": "queued",
                                        "error": None}
    assert picture_job.items[a["id"]] is ph._pictures["items"][0]
    assert ph._pictures["total"] == 2
    assert picture_job.add([a, b], label, {}, share_layouts=True) == 0
    assert ph._pictures["total"] == 2 and len(picture_job.pending) == 2


def test_picture_job_add_groups_waves_layouts(picture_job):
    mono, stereo, ms = wrow("C1 comp Mono"), wrow("C1 comp Stereo"), wrow("C1 comp Mono/Stereo")
    other = wrow("L2 Stereo")
    classes = {mono["id"]: 0, stereo["id"]: 2, ms["id"]: 2, other["id"]: 1}
    assert picture_job.add([mono, ms, stereo, other], lambda r: r["name"], classes, share_layouts=True) == 4
    assert [r["id"] for r in picture_job.pending] == [stereo["id"], other["id"]]
    group = picture_job.groups[stereo["id"]]
    assert group["rep"] is stereo and group["members"] == [ms, mono] and group["failed"] == []
    assert picture_job.cls[stereo["id"]] == 0  # the group's best class
    key = group["key"]
    assert picture_job.open_groups[key] is group
    assert len(ph._pictures["items"]) == 4


def test_picture_job_add_without_layout_sharing(picture_job):
    mono, stereo = wrow("C1 comp Mono"), wrow("C1 comp Stereo")
    picture_job.add([mono, stereo], lambda r: r["name"], {}, share_layouts=False)
    assert [r["id"] for r in picture_job.pending] == [mono["id"], stereo["id"]]
    assert picture_job.open_groups == {}


def test_picture_job_add_merges_into_open_group_and_swaps_representative(picture_job):
    mono, ms = wrow("C1 comp Mono"), wrow("C1 comp Mono/Stereo")
    lone = prow()
    picture_job.add([lone, mono], lambda r: r["name"], {mono["id"]: 2}, share_layouts=True)
    group = picture_job.groups[mono["id"]]
    assert [r["id"] for r in picture_job.pending] == [lone["id"], mono["id"]]
    # Mono/Stereo sorts before Mono: it becomes the representative, in the same pending slot.
    assert picture_job.add([ms], lambda r: r["name"], {ms["id"]: 1}, share_layouts=True) == 1
    assert [r["id"] for r in picture_job.pending] == [lone["id"], ms["id"]]  # replaced in place (classes tie)
    assert mono["id"] not in picture_job.groups and picture_job.groups[ms["id"]] is group
    assert group["rep"] is ms and group["members"] == [mono]
    assert picture_job.cls[ms["id"]] == 1
    stereo = wrow("C1 comp Stereo")
    picture_job.add([stereo], lambda r: r["name"], {stereo["id"]: 2}, share_layouts=True)
    assert group["rep"] is stereo and group["members"] == [ms, mono]
    assert picture_job.cls[stereo["id"]] == 1


def test_picture_job_add_merge_keeps_representative_when_it_still_sorts_first(picture_job):
    stereo, mono = wrow("C1 comp Stereo"), wrow("C1 comp Mono")
    picture_job.add([stereo], lambda r: r["name"], {stereo["id"]: 2}, share_layouts=True)
    group = picture_job.groups[stereo["id"]]
    picture_job.add([mono], lambda r: r["name"], {mono["id"]: 0}, share_layouts=True)
    assert group["rep"] is stereo and group["members"] == [mono]
    assert picture_job.cls[stereo["id"]] == 0 and picture_job.pending == [stereo]


def test_picture_job_add_after_representative_started_makes_a_new_group(picture_job):
    stereo, mono = wrow("C1 comp Stereo"), wrow("C1 comp Mono")
    picture_job.add([stereo], lambda r: r["name"], {}, share_layouts=True)
    assert picture_job.next_row() is stereo  # started: its group closes
    assert picture_job.open_groups == {}
    picture_job.add([mono], lambda r: r["name"], {}, share_layouts=True)
    assert picture_job.pending == [mono] and picture_job.groups[mono["id"]]["members"] == []


# ---------------------------------------------------------------- _finish_item (line 2657)

class FakeWriter:
    def __init__(self):
        self.calls = []

    def maybe(self, items):
        self.calls.append(("maybe", items))

    def start(self, *args):
        self.calls.append(("start", args))

    def finish(self, *args):
        self.calls.append(("finish", args))


def fake_job(on_saved=None, rows=()):
    job = SimpleNamespace(on_saved=on_saved, outcomes=[], writer=FakeWriter(), names={}, items={})
    job.snapshot_items = lambda: "SNAPSHOT"
    for r in rows:
        item = {"id": r["id"], "name": r["name"], "state": "running", "error": None}
        job.items[r["id"]] = item
        job.names[r["id"]] = r["name"]
        ph._pictures["items"].append(item)
    return job


@pytest.fixture
def recorded(monkeypatch, pictures_globals):
    calls = []

    def record(host_path, **kwargs):
        assert ph._pictures_lock.acquire(blocking=False), "recorded under _pictures_lock"
        ph._pictures_lock.release()
        calls.append((host_path, kwargs))
    monkeypatch.setattr(ph, "_record_picture", record)
    return calls


def test_finish_item_success_records_saves_and_counts(recorded):
    r = prow()
    saved = []

    def on_saved(row):
        assert ph._pictures_lock.acquire(blocking=False), "on_saved under _pictures_lock"
        ph._pictures_lock.release()
        saved.append(row["id"])
    job = fake_job(on_saved, [r])
    result = {"ok": True, "method": "print", "timings": {"total_s": 1}}
    ph._finish_item(job, r, result)
    assert recorded == [(r["host_path"], {"ok": True, "method": "print", "vendor": "acme", "timings": {"total_s": 1}})]
    assert saved == [r["id"]]
    assert job.items[r["id"]] == {"id": r["id"], "name": r["name"], "state": "done", "error": None}
    assert job.outcomes == [result]
    assert (ph._pictures["done"], ph._pictures["ok"], ph._pictures["failed"], ph._pictures["skipped"]) == (1, 1, 0, 0)
    assert ph._pictures["results"] == [{"id": r["id"], "name": r["name"], "ok": True, "reason": None}]
    assert job.writer.calls == [("maybe", job.snapshot_items)]


def test_finish_item_on_saved_failure_is_swallowed(recorded):
    r = prow()
    job = fake_job(lambda row: 1 / 0, [r])
    ph._finish_item(job, r, {"ok": 1})
    assert job.items[r["id"]]["state"] == "done" and ph._pictures["ok"] == 1
    assert recorded[0][1] == {"ok": True, "method": None, "vendor": "acme", "timings": None}


def test_finish_item_success_without_on_saved(recorded):
    r = prow()
    job = fake_job(None, [r])
    ph._finish_item(job, r, {"ok": True})
    assert ph._pictures["ok"] == 1 and len(recorded) == 1


def test_finish_item_failure_records_reason_and_code(recorded):
    r = prow()
    saved = []
    job = fake_job(saved.append, [r])
    result = {"ok": False, "code": "blank", "reason": "stayed blank", "timings": {"x": 1}}
    ph._finish_item(job, r, result)
    assert recorded == [(r["host_path"], {"ok": False, "reason": "stayed blank", "code": "blank", "vendor": "acme",
                                          "timings": {"x": 1}})]
    assert saved == []
    assert job.items[r["id"]]["state"] == "failed" and job.items[r["id"]]["error"] == "stayed blank"
    assert (ph._pictures["done"], ph._pictures["failed"]) == (1, 1)
    assert ph._pictures["results"][-1] == {"id": r["id"], "name": r["name"], "ok": False, "reason": "stayed blank"}


@pytest.mark.parametrize("ok", [True, False])
def test_finish_item_skipped_records_nothing(recorded, ok):
    r = prow()
    saved = []
    job = fake_job(saved.append, [r])
    ph._finish_item(job, r, {"ok": ok, "reason": "ignored"}, skipped="Kept the picture you chose.")
    assert recorded == [] and saved == []
    assert job.items[r["id"]] == {"id": r["id"], "name": r["name"], "state": "skipped",
                                  "error": "Kept the picture you chose."}
    assert (ph._pictures["done"], ph._pictures["skipped"], ph._pictures["ok"]) == (1, 1, 0)
    assert ph._pictures["results"][-1]["ok"] is False
    assert ph._pictures["results"][-1]["reason"] == "Kept the picture you chose."


def test_finish_item_unknown_item_and_results_trim(recorded, monkeypatch):
    monkeypatch.setattr(ph, "PICTURE_RESULTS_KEPT", 2)
    job = fake_job()
    rows = [prow() for _ in range(3)]
    for r in rows:
        ph._finish_item(job, r, {"ok": False, "reason": "r"})
    assert [x["id"] for x in ph._pictures["results"]] == [rows[1]["id"], rows[2]["id"]]
    assert ph._pictures["results"][0]["name"] is None and ph._pictures["done"] == 3
    assert len(job.outcomes) == 3 and len(job.writer.calls) == 3


# ---------------------------------------------------------------- _after_capture (line 2690)

class AfterCaptureJob:
    def __init__(self, groups=None, cls=None):
        self.turn = CheckedLock()
        self.groups = groups or {}
        self.deferred = {}
        self.cls = cls or {}
        self.pending = []
        self.states = []

    def set_state(self, row, state, error=None):
        assert not self.turn.held
        self.states.append((row["id"], state, error))


@pytest.fixture
def capture_env(monkeypatch):
    env = SimpleNamespace(finished=[], shared=[], share_answers={})

    def finish(job, row, result, skipped=None):
        assert not job.turn.held
        env.finished.append((row["id"], result, skipped))

    def share(rep, sibling, source):
        env.shared.append((rep["id"], sibling["id"], source))
        return env.share_answers.get(sibling["id"], ("done", None))
    monkeypatch.setattr(ph, "_finish_item", finish)
    monkeypatch.setattr(ph, "_share_picture", share)
    return env


def test_after_capture_lone_success_and_failure(capture_env):
    r = prow()
    job = AfterCaptureJob()
    ph._after_capture(job, r, {"ok": True})
    ph._after_capture(job, r, {"ok": False, "reason": "x"})
    assert capture_env.finished == [(r["id"], {"ok": True}, None), (r["id"], {"ok": False, "reason": "x"}, None)]
    assert capture_env.shared == [] and job.states == [] and job.pending == []


@pytest.mark.parametrize("method,source", [("vst3-snapshot", "vst3-snapshot"), ("print", "auto-capture"),
                                           (None, "auto-capture")])
def test_after_capture_success_shares_with_members_then_failed_siblings(capture_env, method, source):
    rep, m1, m2, m3, f1 = prow(), prow(), prow(), prow(), prow()
    failed_result = {"ok": False, "reason": "f1 failed"}
    job = AfterCaptureJob(groups={rep["id"]: {"key": ("b", "c1"), "rep": rep, "members": [m1, m2, m3],
                                              "failed": [(f1, failed_result)]}})
    job.deferred = {f1["id"]: (f1, failed_result), m1["id"]: "stale"}
    capture_env.share_answers = {m2["id"]: ("skipped", "Kept the picture you chose."),
                                 m3["id"]: ("failed", "couldn't share the picture: io")}
    result = {"ok": True, "method": method}
    ph._after_capture(job, rep, result)
    assert rep["id"] not in job.groups
    assert capture_env.shared == [(rep["id"], s["id"], source) for s in (m1, m2, m3, f1)]
    assert capture_env.finished == [
        (rep["id"], result, None),
        (m1["id"], {"ok": True, "code": None, "reason": None, "method": "layout"}, None),
        (m2["id"], {"ok": True, "code": None, "reason": None, "method": "layout"}, "Kept the picture you chose."),
        (m3["id"], {"ok": False, "code": "failed", "reason": "couldn't share the picture: io", "method": "layout"},
         None),
        (f1["id"], {"ok": True, "code": None, "reason": None, "method": "layout"}, None),
    ]
    assert job.deferred == {}
    assert job.turn.entries == 5  # pop the group, then one per sibling
    assert job.states == [] and job.pending == []


def test_after_capture_failure_hands_the_group_to_the_next_sibling(capture_env):
    rep, m1, m2, f0 = prow(), prow(), prow(), prow()
    earlier = {"ok": False, "reason": "f0"}
    job = AfterCaptureJob(groups={rep["id"]: {"key": ("b", "c1"), "rep": rep, "members": [m1, m2],
                                              "failed": [(f0, earlier)]}}, cls={rep["id"]: 0, m1["id"]: 2})
    job.pending = [prow()]
    result = {"ok": False, "reason": "blank"}
    ph._after_capture(job, rep, result)
    assert capture_env.finished == [] and capture_env.shared == []
    assert job.states == [(rep["id"], "queued", "blank")]
    assert job.deferred == {rep["id"]: (rep, result)}
    assert job.cls[m1["id"]] == 0
    assert job.groups == {m1["id"]: {"key": ("b", "c1"), "rep": m1, "members": [m2],
                                     "failed": [(f0, earlier), (rep, result)]}}
    assert job.pending[0] is m1 and len(job.pending) == 2


def test_after_capture_failure_next_sibling_class_defaults_to_one(capture_env):
    rep, m1 = prow(), prow()
    job = AfterCaptureJob(groups={rep["id"]: {"key": "k", "rep": rep, "members": [m1], "failed": []}})
    ph._after_capture(job, rep, {"ok": False})
    assert job.cls[m1["id"]] == 1 and job.states == [(rep["id"], "queued", None)]


def test_after_capture_last_failure_finishes_every_tried_member(capture_env):
    rep, f0, f1 = prow(), prow(), prow()
    r0, r1 = {"ok": False, "reason": "a"}, {"ok": False, "reason": "b"}
    job = AfterCaptureJob(groups={rep["id"]: {"key": "k", "rep": rep, "members": [], "failed": [(f0, r0), (f1, r1)]}})
    job.deferred = {f0["id"]: (f0, r0), f1["id"]: (f1, r1)}
    result = {"ok": False, "reason": "c"}
    ph._after_capture(job, rep, result)
    assert capture_env.finished == [(rep["id"], result, None), (f0["id"], r0, None), (f1["id"], r1, None)]
    assert job.deferred == {} and capture_env.shared == []


# ---------------------------------------------------------------- pictures_start (line 2787)

@pytest.fixture
def start_env(pictures_globals, monkeypatch):
    env = SimpleNamespace(writers=[], ended=[], lanes=[], counter=0, capacity={"lanes": 3, "fixture": True})

    class Writer(FakeWriter):
        def __init__(self, db_path, job_id):
            super().__init__()
            self.job_id = job_id
            env.writers.append(self)
    monkeypatch.setattr(metadata_jobs, "JobWriter", Writer)
    monkeypatch.setattr(metadata_jobs, "next_counter", lambda db_path, prefix: env.counter)
    monkeypatch.setattr(ph.capture_capacity, "plan", lambda **kw: dict(env.capacity))
    monkeypatch.setattr(ph, "_picture_classes", lambda rows: {})
    monkeypatch.setattr(ph, "_picture_order", lambda rows: list(rows))

    def spawn_lanes(job):
        assert not job.ended
        env.lanes.append(len(job.pending))
    monkeypatch.setattr(ph._PictureJob, "spawn_lanes", spawn_lanes)
    monkeypatch.setattr(ph, "_end_job", lambda job: env.ended.append(job))
    ph._capture_counter[0] = 0
    ph._pictures_current["names"] = ["stale"]
    return env


def test_pictures_start_creates_a_job(start_env):
    start_env.counter = 41
    a, native = prow(), prow("FL-NATIVE")
    status = ph.pictures_start([a, native], replace=True, share_layouts=False)
    job = ph._capture_job
    assert job.id == "c42" and ph._capture_counter[0] == 42
    assert status["running"] is True and status["id"] == "c42" and status["verb"] == "recapture"
    assert status["options"] == {"replace": True, "share_layouts": False,
                                 "concurrency": 3, "capacity": {"lanes": 3, "fixture": True}}
    assert [i["id"] for i in status["items"]] == [a["id"]]  # FL-NATIVE filtered out
    assert status["total"] == 1 and status["cancelled"] is False and status["started_at"]
    assert ph._pictures_current["names"] == []
    writer = start_env.writers[0]
    assert writer.job_id == "c42"
    assert writer.calls == [("start", ("capture", "recapture", "pictures", None, None, ph._pictures["options"],
                                       [{"id": a["id"], "name": a["name"], "state": "queued", "error": None}],
                                       status["started_at"]))]
    assert start_env.lanes == [1] and start_env.ended == []


def test_pictures_start_counter_uses_the_larger_source(start_env):
    ph._capture_counter[0] = 9
    start_env.counter = 3
    ph.pictures_start([prow()])
    assert ph._capture_job.id == "c10" and ph._pictures["verb"] == "capture"




def test_pictures_start_enqueues_into_the_running_job(start_env):
    a, b = prow(), prow()
    first = ph.pictures_start([a])
    job = ph._capture_job
    second = ph.pictures_start([a, b], replace=True)
    assert ph._capture_job is job and second["id"] == first["id"] and second["verb"] == "capture"
    assert [i["id"] for i in second["items"]] == [a["id"], b["id"]]
    assert len(start_env.writers) == 1
    assert [c[0] for c in start_env.writers[0].calls] == ["start", "maybe"]
    assert start_env.writers[0].calls[1][1] == job.snapshot_items
    assert start_env.lanes == [1, 2]


def test_pictures_start_refuses_while_stopping(start_env):
    ph.pictures_start([prow()])
    ph._pictures["cancelled"] = True
    with pytest.raises(ph.PicturesBusy, match="^The capture is stopping; try again in a moment.$"):
        ph.pictures_start([prow()])
    assert ph._pictures["total"] == 1


def test_pictures_start_with_nothing_to_do_ends_at_once(start_env):
    status = ph.pictures_start([prow("FL-NATIVE")])
    job = ph._capture_job
    assert start_env.ended == [job] and job.ended is True
    assert [c[0] for c in start_env.writers[0].calls] == ["start"]
    assert status["running"] is True  # _end_job is faked here; the real one clears it


def test_pictures_start_enqueue_that_ends_the_job_skips_maybe(start_env):
    ph.pictures_start([prow()])
    job = ph._capture_job
    job.pending.clear()
    ph.pictures_start([])
    assert start_env.ended == [job]
    assert [c[0] for c in start_env.writers[0].calls] == ["start"]


def test_pictures_start_retries_when_the_job_is_just_ending(start_env, monkeypatch):
    ph.pictures_start([prow()])
    old = ph._capture_job
    old.ended = True
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        ph._pictures["running"] = False  # what the real _end_job does meanwhile
    monkeypatch.setattr(ph.time, "sleep", sleep)
    b = prow()
    status = ph.pictures_start([b])
    assert sleeps == [0.01]
    assert ph._capture_job is not old and status["id"] == "c2"
    assert [i["id"] for i in status["items"]] == [b["id"]]
    assert len(start_env.writers) == 2
