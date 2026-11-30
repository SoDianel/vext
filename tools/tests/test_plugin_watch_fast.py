"""Tests for the plugin watcher's FAST PATH (app/plugin_watch.py only_new_entries / _fast_add /
_WatchLoop.analyze / reconcile_due and app/scan_service.py add_new_entries): an install is cataloged on
its own within seconds, and the full scan still follows.

Everything runs in a temporary VEXT_ROOT with fake plugin folders. Never the real plugin folders or the
real VEXT data (VEXT_ROOT is set BEFORE app.config is imported).

Run:  .venv-native\\Scripts\\python.exe -m pytest tools/tests/test_plugin_watch_fast.py -q
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
# Alone, this file works in a temporary VEXT_ROOT too (set before app.config is imported); when another test
# file already imported app.config (test_plugin_watch.py sets its own temporary root), that one stays.
os.environ.setdefault("VEXT_ROOT", tempfile.mkdtemp(prefix="vext-watch-fast-test-"))

import pytest

from app import db, plugin_watch, scan_service
from app.config import ScanRoot


@pytest.fixture(autouse=True)
def catalog(monkeypatch, tmp_path):
    """A temporary catalog per test: the modules under test are pointed at it, so nothing can touch the
    real VEXT data whatever VEXT_ROOT was when app.config got imported."""
    path = str(tmp_path / "plugins.db")
    monkeypatch.setattr(scan_service, "DB_PATH", path)
    monkeypatch.setattr(plugin_watch, "DB_PATH", path)
    fl_empty = tmp_path / "fl-database"
    fl_empty.mkdir()
    db.init_db(path)
    with db.connect(path) as conn:
        db.set_setting(conn, "fl_plugin_db_root", str(fl_empty))   # never the real FL Studio database
        conn.commit()
    return path


@pytest.fixture
def root(monkeypatch, tmp_path):
    folder = tmp_path / "plugins" / "VST3"
    folder.mkdir(parents=True)
    scan_root = ScanRoot(str(folder), str(folder), "VST3", "unknown", (".vst3",), True)
    monkeypatch.setattr(db, "scan_roots_as_objects", lambda conn: [scan_root])
    return scan_root


def vst3(root) -> Path:
    return Path(root.host_path)


def make_bundle(path: Path, name: str, vendor: str = "Acme Audio") -> Path:
    """A fake VST3 bundle the scanner can read from its moduleinfo.json (no factory read needed)."""
    (path / "Contents" / "Resources").mkdir(parents=True, exist_ok=True)
    (path / "Contents" / "x86_64-win").mkdir(parents=True, exist_ok=True)
    (path / "Contents" / "x86_64-win" / path.name).write_bytes(b"MZ" + b"\0" * 400)
    (path / "Contents" / "Resources" / "moduleinfo.json").write_text(json.dumps({
        "Name": name, "Version": "1.0", "Factory Info": {"Vendor": vendor},
        "Classes": [{"CID": "00112233445566778899AABBCCDDEEFF", "Category": "Audio Module Class", "Name": name,
                     "Vendor": vendor, "Sub Categories": ["Fx", "Dynamics"]}]}), encoding="utf-8")
    return path


def row(host_path: str):
    with db.connect(scan_service.DB_PATH) as conn:
        found = conn.execute("SELECT id, name, vendor, format, host_path FROM plugins WHERE host_path=?",
                             (host_path,)).fetchone()
    return None if found is None else dict(zip(("id", "name", "vendor", "format", "host_path"), found))


# ---------- only_new_entries (pure) ----------

FOLDER = r"c:\plugins"


def test_only_new_entries_returns_just_the_unknown_ones():
    old = {FOLDER: {FOLDER + r"\a.vst3": 1}}
    new = {FOLDER: {FOLDER + r"\a.vst3": 1, FOLDER + r"\b.vst3": 2, FOLDER + r"\c.vst3": 3}}
    found = plugin_watch.only_new_entries(old, new, {FOLDER + r"\a.vst3"}, set(), set())
    assert found == {FOLDER + r"\b.vst3", FOLDER + r"\c.vst3"}


def test_nothing_new_is_none():
    snap = {FOLDER: {FOLDER + r"\a.vst3": 1}}
    assert plugin_watch.only_new_entries(snap, snap, {FOLDER + r"\a.vst3"}, set(), set()) is None


def test_ignored_and_known_entries_are_not_new():
    new = {FOLDER: {FOLDER + r"\a.vst3": 1, FOLDER + r"\skip.vst3": 1}}
    assert plugin_watch.only_new_entries(new, new, {FOLDER + r"\a.vst3"}, {FOLDER + r"\skip.vst3"}, set()) is None


def test_a_removal_alongside_an_install_needs_the_full_scan():
    old = {FOLDER: {FOLDER + r"\gone.vst3": 1}}
    new = {FOLDER: {FOLDER + r"\fresh.vst3": 2}}
    assert plugin_watch.only_new_entries(old, new, {FOLDER + r"\gone.vst3"}, set(), set()) is None


def test_a_removal_that_is_in_quarantine_is_not_a_removal():
    old = {FOLDER: {FOLDER + r"\moved.vst3": 1}}
    new = {FOLDER: {FOLDER + r"\fresh.vst3": 2}}
    found = plugin_watch.only_new_entries(old, new, {FOLDER + r"\moved.vst3"}, set(), {FOLDER + r"\moved.vst3"})
    assert found == {FOLDER + r"\fresh.vst3"}


def test_an_update_alongside_an_install_needs_the_full_scan_unless_a_scan_just_read_it():
    old = {FOLDER: {FOLDER + r"\a.vst3": 1}}
    new = {FOLDER: {FOLDER + r"\a.vst3": 2, FOLDER + r"\b.vst3": 3}}
    known = {FOLDER + r"\a.vst3"}
    assert plugin_watch.only_new_entries(old, new, known, set(), set()) is None
    assert plugin_watch.only_new_entries(old, new, known, set(), set(), check_updates=False) == {FOLDER + r"\b.vst3"}


def test_startup_with_an_install_made_while_closed_is_a_fast_add():
    snap = {FOLDER: {FOLDER + r"\a.vst3": 1, FOLDER + r"\new.vst3": 2}}   # old == new at startup
    assert plugin_watch.only_new_entries(snap, snap, {FOLDER + r"\a.vst3"}, set(), set()) == {FOLDER + r"\new.vst3"}


def test_a_catalog_plugin_missing_from_disk_needs_the_full_scan_even_at_startup():
    snap = {FOLDER: {FOLDER + r"\new.vst3": 1}}
    assert plugin_watch.only_new_entries(snap, snap, {FOLDER + r"\old.vst3"}, set(), set()) is None


# ---------- scan_service.add_new_entries (real catalog in the temp VEXT_ROOT) ----------

def test_add_new_entries_catalogs_an_install_with_its_real_capitalization(root):
    bundle = make_bundle(vst3(root) / "Acme" / "One.vst3", "One")
    result = scan_service.add_new_entries([str(bundle)])
    assert result["added"] == 1 and result["skipped"] == []
    r = row(str(bundle))
    assert r is not None and (r["name"], r["vendor"], r["format"]) == ("One", "Acme Audio", "VST3")
    assert r["host_path"] == str(bundle)   # capitalization kept, never the lowercased listing key


def test_adding_the_same_entry_again_changes_nothing(root):
    bundle = make_bundle(vst3(root) / "Acme" / "Twice.vst3", "Twice")
    assert scan_service.add_new_entries([str(bundle)])["added"] == 1
    again = scan_service.add_new_entries([str(bundle)])
    assert again == {"added": 0, "ids": [], "skipped": []}
    with db.connect(scan_service.DB_PATH) as conn:
        assert conn.execute("SELECT COUNT(*) FROM plugins WHERE host_path=?", (str(bundle),)).fetchone()[0] == 1


def test_entries_it_cannot_catalog_alone_are_left_to_the_full_scan(root, tmp_path):
    outside = make_bundle(tmp_path / "elsewhere" / "Outside.vst3", "Outside")   # in no scan folder
    missing = vst3(root) / "Gone.vst3"                                                  # not on disk
    ignored = make_bundle(vst3(root) / "Ignored.vst3", "Ignored")
    with db.connect(scan_service.DB_PATH) as conn:
        db.add_ignored_plugin_path(conn, str(ignored), "Ignored")
        conn.commit()
    result = scan_service.add_new_entries([str(outside), str(missing), str(ignored)])
    assert result["added"] == 0
    assert sorted(result["skipped"]) == sorted([str(outside), str(missing), str(ignored)])
    assert row(str(outside)) is None and row(str(ignored)) is None


def test_add_new_entries_waits_for_a_running_scan_instead_of_interleaving(root):
    bundle = make_bundle(vst3(root) / "Acme" / "Waits.vst3", "Waits")
    finished = []
    import threading
    scan_service._scan_lock.acquire()
    thread = threading.Thread(target=lambda: finished.append(scan_service.add_new_entries([str(bundle)])))
    try:
        thread.start()
        time.sleep(.3)
        assert not finished and row(str(bundle)) is None   # held back by the running scan
    finally:
        scan_service._scan_lock.release()
    thread.join(10)
    assert finished and finished[0]["added"] == 1


# ---------- the watcher's decision (fakes for the catalog and the disk) ----------

class Recorder:
    def __init__(self, monkeypatch, *, known=(), listing_now=None, resources=None, fast_result=None):
        self.scans = 0
        self.fast_calls = []
        self.listing_now = listing_now
        resources = resources or {"installed": {}, "browser": {}, "pictures": {}, "pro_tools": False}
        monkeypatch.setattr(plugin_watch, "_listing", lambda roots: self.listing_now)
        monkeypatch.setattr(plugin_watch, "_resources", lambda conn: resources)
        monkeypatch.setattr(plugin_watch, "_catalog_paths", lambda conn: (set(known), set(), set()))
        monkeypatch.setattr(plugin_watch, "_auto_scan", self._scan)
        monkeypatch.setattr(plugin_watch.scan_service, "add_new_entries", self._fast_add)
        monkeypatch.setattr(plugin_watch.scan_service, "last_scan_finished", 0.0)
        self.fast_result = fast_result
        self.resources = resources

    def _scan(self):
        self.scans += 1

    def _fast_add(self, paths, log=None):
        self.fast_calls.append(list(paths))
        return self.fast_result if self.fast_result is not None else {"added": len(paths), "ids": [], "skipped": []}


def loop_with(rec: Recorder, before):
    loop = plugin_watch._WatchLoop(None)
    loop.roots = []
    loop.listing = before
    loop.resources = dict(rec.resources)
    loop.changed_at = loop.changed_since = time.monotonic() - 1
    return loop


def seq() -> int:
    return plugin_watch.status()["seq"]


def test_an_install_is_added_on_its_own_and_the_ui_is_told_at_once(monkeypatch):
    path = FOLDER + r"\Fresh.vst3"
    plugin_watch._cased[path] = FOLDER + r"\Fresh.VST3"
    before = {FOLDER: {}}
    rec = Recorder(monkeypatch, listing_now={FOLDER: {path: 5}})
    loop = loop_with(rec, before)
    start = seq()
    loop.analyze()
    assert rec.fast_calls == [[FOLDER + r"\Fresh.VST3"]]   # real capitalization, not the listing key
    assert rec.scans == 0                                   # no full scan yet
    assert seq() == start + 1
    last = plugin_watch.status()["last"]
    assert last["new"] == 1 and last["fast"] is True
    assert loop.reconcile_at is not None


def test_the_full_scan_follows_the_fast_add_only_after_its_delay(monkeypatch):
    path = FOLDER + r"\Later.vst3"
    rec = Recorder(monkeypatch, listing_now={FOLDER: {path: 5}})
    loop = loop_with(rec, {FOLDER: {}})
    loop.analyze()
    assert loop.reconcile_due() is False and rec.scans == 0
    loop.reconcile_at = time.monotonic() - 0.01
    monkeypatch.setattr(plugin_watch.scan_service, "scan_running", lambda: True)
    assert loop.reconcile_due() is False and rec.scans == 0       # never on top of a running scan
    monkeypatch.setattr(plugin_watch.scan_service, "scan_running", lambda: False)
    assert loop.reconcile_due() is True and rec.scans == 1
    assert loop.reconcile_at is None and loop.reconcile_due() is False


def test_a_removal_with_the_install_goes_straight_to_the_full_scan(monkeypatch):
    gone = FOLDER + r"\Gone.vst3"
    fresh = FOLDER + r"\Fresh.vst3"
    rec = Recorder(monkeypatch, known={gone}, listing_now={FOLDER: {fresh: 1}})
    loop = loop_with(rec, {FOLDER: {gone: 1}})
    loop.analyze()
    assert rec.fast_calls == [] and rec.scans == 1


def test_an_entry_the_fast_path_cannot_catalog_falls_back_to_the_full_scan_but_publishes_what_it_added(monkeypatch):
    a, b = FOLDER + r"\a.vst3", FOLDER + r"\b.vst3"
    rec = Recorder(monkeypatch, listing_now={FOLDER: {a: 1, b: 1}},
                   fast_result={"added": 1, "ids": [7], "skipped": [FOLDER + r"\b.vst3"]})
    loop = loop_with(rec, {FOLDER: {}})
    start = seq()
    loop.analyze()
    assert len(rec.fast_calls) == 1 and rec.scans == 1      # the full scan takes the rest, at once
    assert seq() == start + 1 and plugin_watch.status()["last"]["new"] == 1
    assert loop.reconcile_at is None


def test_a_failing_fast_add_falls_back_to_the_full_scan(monkeypatch):
    rec = Recorder(monkeypatch, listing_now={FOLDER: {FOLDER + r"\x.vst3": 1}})

    def boom(paths, log=None):
        raise RuntimeError("catalog locked")

    monkeypatch.setattr(plugin_watch.scan_service, "add_new_entries", boom)
    loop = loop_with(rec, {FOLDER: {}})
    loop.analyze()
    assert rec.scans == 1


def test_too_many_new_entries_go_to_the_full_scan(monkeypatch):
    many = {FOLDER + rf"\p{i}.vst3": 1 for i in range(plugin_watch.FAST_MAX + 1)}
    rec = Recorder(monkeypatch, listing_now={FOLDER: many})
    loop = loop_with(rec, {FOLDER: {}})
    loop.analyze()
    assert rec.fast_calls == [] and rec.scans == 1


def test_a_changed_fl_database_still_gets_the_full_scan(monkeypatch):
    path = FOLDER + r"\x.vst3"
    rec = Recorder(monkeypatch, listing_now={FOLDER: {path: 1}})
    loop = loop_with(rec, {FOLDER: {}})
    monkeypatch.setattr(plugin_watch, "_resources",
                        lambda conn: {"installed": {"a.nfo": (1, 1)}, "browser": {}, "pictures": {}, "pro_tools": False})
    loop.analyze()
    assert rec.fast_calls == [] and rec.scans == 1
