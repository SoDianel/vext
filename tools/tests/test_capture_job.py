"""Tests for the capture job's metadata-sections behaviour (app/plugin_host.py pictures_start, spec 7.3-7.5):
capture to a temp file and swap in on success, a failed capture keeps the old picture, enqueue while a job
runs (dedup, order), Waves layout sharing (and the owner's pictures being safe), the saved job row, the
snapshot rule, lanes by vendor key, and the capture endpoint's replace rules.
No real plugin and no worker process: the capture of one plugin is replaced by a fake that writes the
temp file the real one would. Everything is in a temporary VEXT_ROOT.

Run:  .venv-native\\Scripts\\python.exe tools\\tests\\test_capture_job.py
"""
import io
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
WORK = Path(tempfile.mkdtemp(prefix="vext-capture-job-"))
os.environ["VEXT_ROOT"] = str(WORK / "app")  # set before app.config is imported

from PIL import Image  # noqa: E402

from app import db, metadata_jobs, pictures  # noqa: E402
from app import plugin_host as ph  # noqa: E402
from app.config import DB_PATH  # noqa: E402
from app.hosting import waves  # noqa: E402

os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
db.init_db(DB_PATH)

_ids = iter(range(1000, 100000))
BUNDLE = str(WORK / "Waves" / "Plug-Ins V13" / "C1.bundle")


def png(level: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (200, 120), (level, 90, 160)).save(buf, "PNG")
    return buf.getvalue()


def row(vendor: str | None = "Acme", fmt: str = "CLAP", name: str | None = None, path: str | None = None) -> dict:
    i = next(_ids)
    return {"id": i, "name": name or f"Plugin {i}", "vendor": vendor, "format": fmt,
            "host_path": path or str(WORK / "plugins" / f"p{i}.clap")}


def waves_row(shell_name: str) -> dict:
    i = next(_ids)
    return {"id": i, "name": shell_name, "vendor": "Waves", "format": "WAVES",
            "host_path": waves.variant_path(BUNDLE, shell_name)}


def seed(r: dict, level: int = 10, *, source="auto-capture", provenance="own", owner_set=0) -> bytes:
    data = png(level)
    with db.connect(DB_PATH) as conn:
        pictures.set_picture(conn, r["host_path"], data, source=source, provenance=provenance,
                             owner_set=owner_set, reason="seed")
    return data


def info(r: dict) -> dict | None:
    with db.connect(DB_PATH) as conn:
        return pictures.picture_info(conn, r["host_path"])


def current_bytes(r: dict) -> bytes | None:
    try:
        return Path(ph.image_path(r["host_path"])).read_bytes()
    except OSError:
        return None


def history(r: dict) -> list:
    with db.connect(DB_PATH) as conn:
        return pictures.picture_history(conn, r["host_path"])


class NoSpares:
    def __init__(self, size):
        pass

    def fill(self):
        pass

    def take(self):
        return None

    def close(self):
        pass


class FakeCapture:
    """Replaces plugin_host._capture_one: writes the temp file a worker would, in the order it is asked."""

    def __init__(self, fail=(), level=200, gate: threading.Event | None = None, delay: float = 0.0):
        self.calls: list = []
        self.fail = set(fail)
        self.level = level
        self.gate = gate
        self.delay = delay
        self.lock = threading.Lock()
        self.running: list = []
        self.peak_waves = 0
        self.tmp_seen: list = []

    def __call__(self, r, spares=None, hint=None, native_capture=False):
        with self.lock:
            self.calls.append(r["id"])
            self.running.append(r)
            self.peak_waves = max(self.peak_waves, sum(1 for x in self.running if ph._vendor_key(x) == "waves"))
        try:
            if self.gate is not None:
                self.gate.wait(10)
            if self.delay:
                time.sleep(self.delay)
            if ph.pictures_status()["cancelled"]:
                return None
            tmp = Path(ph._capture_tmp(r["host_path"]))
            tmp.parent.mkdir(parents=True, exist_ok=True)
            if r["id"] in self.fail:
                tmp.write_bytes(b"partial")   # a failed capture may leave a partial file behind
                return {"ok": False, "code": "blank", "reason": "its window stayed blank"}
            tmp.write_bytes(png(self.level))
            self.tmp_seen.append(str(tmp))
            return {"ok": True, "code": None, "reason": None, "method": "print", "timings": {"total_s": 0.01}}
        finally:
            with self.lock:
                self.running.remove(r)


def run_job(rows, fake, **kw) -> dict:
    with mock.patch.object(ph, "_capture_one", fake), mock.patch.object(ph, "_Spares", NoSpares):
        ph.pictures_start(rows, **kw)
        return wait_job()


def wait_job(timeout: float = 20.0) -> dict:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        status = ph.pictures_status()
        if not status["running"]:
            return status
        time.sleep(0.02)
    raise AssertionError("the capture job never finished")


def wait_for(cond, timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def states(status: dict) -> dict:
    return {i["id"]: i["state"] for i in status["items"]}


# ---------- swap on success, keep on failure ----------

def case_success_swaps_in_and_backs_up():
    r = row()
    old = seed(r, 10)
    fake = FakeCapture(level=220)
    status = run_job([r], fake, replace=True)
    new = current_bytes(r)
    meta = info(r)
    hist = history(r)
    tmp_gone = all(not os.path.exists(t) for t in fake.tmp_seen)
    ok = (new == png(220) and old != new and meta["source"] == "auto-capture" and meta["owner_set"] == 0
          and meta["provenance"] == "own" and len(hist) == 1 and status["ok"] == 1 and tmp_gone
          and str(Path(ph.image_path(r["host_path"])).parent) != str(ph.CAPTURE_TMP_DIR))
    return ok, f"meta {meta}, history {len(hist)}, tmp gone {tmp_gone}, status ok {status['ok']}"


def case_new_plugin_gets_a_picture():
    r = row()
    status = run_job([r], FakeCapture(level=77))
    meta = info(r)
    return (current_bytes(r) == png(77) and meta["source"] == "auto-capture" and meta["owner_set"] == 0
            and states(status) == {r["id"]: "done"} and not history(r)), f"meta {meta}, states {states(status)}"


def case_failed_capture_keeps_old_picture():
    r = row()
    old = seed(r, 33)
    before = info(r)
    fake = FakeCapture(fail={r["id"]})
    status = run_job([r], fake, replace=True)
    item = status["items"][0]
    leftover = [p for p in ph.CAPTURE_TMP_DIR.glob("*")] if ph.CAPTURE_TMP_DIR.exists() else []
    result = ph.picture_capture_result(r["host_path"])
    ok = (current_bytes(r) == old and info(r) == before and not history(r) and status["failed"] == 1
          and item["state"] == "failed" and item["error"] == "its window stayed blank" and not leftover
          and result and result["ok"] is False)
    return ok, f"item {item}, leftover {leftover}, result {result}"


def case_swap_failure_keeps_old_picture():
    """The temp file is there but installing it fails (e.g. the backup can't be made): the old picture stays."""
    r = row()
    old = seed(r, 44)
    with mock.patch.object(pictures, "set_picture", side_effect=OSError("disk full")):
        status = run_job([r], FakeCapture(), replace=True)
    item = status["items"][0]
    return (current_bytes(r) == old and item["state"] == "failed" and "disk full" in (item["error"] or "")), \
        f"item {item}"


# ---------- enqueue ----------

def case_enqueue_dedups_and_grows_the_job():
    gate = threading.Event()
    a, b, c, d = row("A"), row("B"), row("C"), row("D")
    fake = FakeCapture(gate=gate)
    with mock.patch.object(ph, "_capture_one", fake), mock.patch.object(ph, "_Spares", NoSpares):
        first = ph.pictures_start([a, b, c])
        wait_for(lambda: len(fake.calls) == 2)
        second = ph.pictures_start([b, c, d, d])   # b, c already in the job; d twice
        gate.set()
        status = wait_job()
    ok = (first["id"] == second["id"] and first["total"] == 3 and second["total"] == 4 and status["total"] == 4
          and sorted(fake.calls) == sorted(r["id"] for r in (a, b, c, d)) and len(fake.calls) == 4
          and status["ok"] == 4 and len(status["items"]) == 4)
    return ok, f"ids {first['id']}/{second['id']}, totals {first['total']}/{second['total']}, calls {fake.calls}"


def case_enqueue_after_the_job_ended_starts_a_new_one():
    a, b = row(), row()
    first = run_job([a], FakeCapture())
    second = run_job([b], FakeCapture())
    return first["id"] != second["id"] and second["total"] == 1 and second["done"] == 1, \
        f"{first['id']} then {second['id']}, total {second['total']}"


def case_enqueue_promotes_the_preferred_layout_before_capture():
    gate = threading.Event()
    a, b = row("A"), row("B")
    mono, stereo = waves_row("Added Mono"), waves_row("Added Stereo")
    fake = FakeCapture(gate=gate)
    with mock.patch.object(ph, "_capture_one", fake), mock.patch.object(ph, "_Spares", NoSpares):
        ph.pictures_start([a, b])
        assert wait_for(lambda: len(fake.calls) == 2)
        ph.pictures_start([mono])
        ph.pictures_start([stereo])
        gate.set()
        status = wait_job()
    return (fake.calls[2:] == [stereo["id"]] and status["ok"] == 4
            and info(mono)["provenance"] == "layout"), f"calls {fake.calls}, ok {status['ok']}"


def case_dismiss_only_the_matching_finished_job():
    gate = threading.Event()
    fake = FakeCapture(gate=gate)
    with mock.patch.object(ph, "_capture_one", fake), mock.patch.object(ph, "_Spares", NoSpares):
        first = ph.pictures_start([row()])
        active_kept = not ph.pictures_dismiss(first["id"])
        gate.set()
        wait_job()
    wrong_kept = not ph.pictures_dismiss(first["id"] + "x")
    removed = ph.pictures_dismiss(first["id"])
    return active_kept and wrong_kept and removed and ph.pictures_status()["id"] is None, \
        f"active kept {active_kept}, wrong kept {wrong_kept}, dismissed {removed}"


def case_enqueue_while_stopping_is_refused():
    gate = threading.Event()
    a, b = row("A"), row("B")
    fake = FakeCapture(gate=gate)
    refused = None
    with mock.patch.object(ph, "_capture_one", fake), mock.patch.object(ph, "_Spares", NoSpares):
        ph.pictures_start([a])
        wait_for(lambda: len(fake.calls) == 1)
        with mock.patch.object(ph, "kill_tree"):
            ph.pictures_cancel()
        try:
            ph.pictures_start([b])
        except ph.PicturesBusy as e:
            refused = str(e)
        gate.set()
        status = wait_job()
    return (refused == "The capture is stopping; try again in a moment." and status["cancelled"]), \
        f"refused {refused!r}, cancelled {status['cancelled']}"


def case_order_carried_over_then_missing_then_rest():
    gate = threading.Event()
    block1, block2 = row("X1"), row("X2")
    has_pic, missing, carried = row("Acme"), row("Acme"), row("Acme")   # one vendor: one at a time, in order
    seed(has_pic, 5)
    seed(carried, 6, source="capture", provenance="bundle")
    fake = FakeCapture(gate=gate)
    with mock.patch.object(ph, "_capture_one", fake), mock.patch.object(ph, "_Spares", NoSpares):
        ph.pictures_start([block1, block2])
        wait_for(lambda: len(fake.calls) == 2)
        ph.pictures_start([has_pic, missing, carried], replace=True)
        gate.set()
        wait_job()
    order = fake.calls[2:]
    return order == [carried["id"], missing["id"], has_pic["id"]], f"order {order}"


def case_lanes_and_vendor_keys():
    """Two lanes; never two Waves at once even when other vendors are interleaved."""
    rows = [waves_row("C1 comp Stereo"), waves_row("C1 gate Stereo"), waves_row("Q10 Stereo"),
            row("Acme"), row("Acme"), row("Other")]
    fake = FakeCapture(delay=0.05)
    status = run_job(rows, fake, share_layouts=False)
    clash = [r for r in rows if ph._vendor_key(r) == "acme"]
    ok = fake.peak_waves == 1 and status["ok"] == 6 and sorted(fake.calls) == sorted(r["id"] for r in rows) \
        and len(clash) == 2
    return ok, f"peak waves {fake.peak_waves}, ok {status['ok']}"


# ---------- Waves layout sharing ----------

def case_layout_sharing_one_capture_serves_the_group():
    stereo, mono, monostereo = (waves_row("C1 comp Stereo"), waves_row("C1 comp Mono"),
                                waves_row("C1 comp Mono/Stereo"))
    other = waves_row("C1 gate Stereo")   # another plugin of the bundle: never grouped
    fake = FakeCapture(level=150)
    status = run_job([mono, other, monostereo, stereo], fake, share_layouts=True)
    rep_key = pictures._key(stereo["host_path"])
    m, ms, s = info(mono), info(monostereo), info(stereo)
    ok = (sorted(fake.calls) == sorted([stereo["id"], other["id"]])
          and s["provenance"] == "own" and ms["provenance"] == "layout" and m["provenance"] == "layout"
          and ms["copied_from"] == rep_key and m["copied_from"] == rep_key
          and ms["source"] == "auto-capture" and ms["owner_set"] == 0
          and current_bytes(mono) == current_bytes(stereo) == png(150)
          and states(status) == {r["id"]: "done" for r in (mono, other, monostereo, stereo)}
          and status["total"] == 4 and status["done"] == 4 and status["ok"] == 4)
    return ok, f"calls {fake.calls}, provenance {[m['provenance'], ms['provenance'], s['provenance']]}"


def case_layout_sharing_off_captures_each():
    rows = [waves_row("L1 limiter Stereo"), waves_row("L1 limiter Mono")]
    fake = FakeCapture()
    status = run_job(rows, fake, share_layouts=False)
    return (sorted(fake.calls) == sorted(r["id"] for r in rows)
            and all(info(r)["provenance"] == "own" for r in rows) and status["options"]["share_layouts"] is False), \
        f"calls {fake.calls}"


def case_layout_sharing_never_overwrites_the_owners_picture():
    stereo, mono, monostereo = (waves_row("Q10 Stereo"), waves_row("Q10 Mono"), waves_row("Q10 Mono/Stereo"))
    mine = seed(mono, 99, source="web", owner_set=1)
    fake = FakeCapture(level=180)
    status = run_job([stereo, mono, monostereo], fake, replace=True, share_layouts=True)
    item = {i["id"]: i for i in status["items"]}[mono["id"]]
    ok = (current_bytes(mono) == mine and info(mono)["owner_set"] == 1 and info(mono)["provenance"] == "own"
          and not history(mono) and item["state"] == "skipped"
          and info(monostereo)["provenance"] == "layout" and current_bytes(monostereo) == png(180)
          and status["skipped"] == 1 and status["done"] == 3)
    return ok, f"item {item}, status skipped {status['skipped']}"


def case_layout_fallback_to_the_next_sibling():
    stereo, monostereo, mono = (waves_row("R1 Stereo"), waves_row("R1 Mono/Stereo"), waves_row("R1 Mono"))
    fake = FakeCapture(fail={stereo["id"]}, level=120)
    status = run_job([mono, stereo, monostereo], fake)
    ok = (fake.calls == [stereo["id"], monostereo["id"]]
          and states(status) == {r["id"]: "done" for r in (stereo, monostereo, mono)}
          and info(stereo)["provenance"] == "layout" and info(stereo)["copied_from"] == pictures._key(monostereo["host_path"])
          and info(monostereo)["provenance"] == "own" and current_bytes(mono) == png(120)
          and status["failed"] == 0 and status["ok"] == 3)
    return ok, f"calls {fake.calls}, states {states(status)}"


def case_layout_all_fail_each_keeps_its_reason():
    stereo, mono = waves_row("R2 Stereo"), waves_row("R2 Mono")
    fake = FakeCapture(fail={stereo["id"], mono["id"]})
    status = run_job([stereo, mono], fake)
    items = {i["id"]: i for i in status["items"]}
    return (fake.calls == [stereo["id"], mono["id"]] and status["failed"] == 2
            and all(i["state"] == "failed" and i["error"] for i in items.values())
            and info(stereo) is None and info(mono) is None), f"items {list(items.values())}"


# ---------- persistence ----------

def case_job_row_is_saved():
    gate = threading.Event()
    a, b = row("A"), row("B")
    fake = FakeCapture(gate=gate)
    with mock.patch.object(ph, "_capture_one", fake), mock.patch.object(ph, "_Spares", NoSpares):
        started = ph.pictures_start([a, b], replace=True, share_layouts=False)
        wait_for(lambda: len(fake.calls) == 2)
        with db.connect(DB_PATH) as conn:
            during = [j for j in metadata_jobs.list_saved(conn) if j["id"] == started["id"]]
        gate.set()
        status = wait_job()
    with db.connect(DB_PATH) as conn:
        after = [j for j in metadata_jobs.list_saved(conn) if j["id"] == started["id"]]
        flipped = metadata_jobs.mark_interrupted(conn)
    d, f = during[0], after[0]
    ok = (d["state"] == "running" and d["kind"] == "capture" and d["verb"] == "recapture" and d["section"] == "pictures"
          and d["options"]["replace"] is True and d["options"]["share_layouts"] is False
          and [i["id"] for i in d["items"]] == [i["id"] for i in started["items"]]
          and f["state"] == "done" and [i["state"] for i in f["items"]] == ["done", "done"] and flipped == 0
          and started["id"].startswith("c") and status["verb"] == "recapture")
    return ok, f"during {d['state']}/{d['verb']}, after {f['state']} {[i['state'] for i in f['items']]}"


def case_restart_marks_a_running_row_interrupted():
    with db.connect(DB_PATH) as conn:
        conn.execute("INSERT OR REPLACE INTO metadata_jobs (id, kind, verb, section, options, items, state, created_at) "
                     "VALUES ('c900','capture','capture','pictures','{}','[]','running','2026-01-01T00:00:00')")
        n = metadata_jobs.mark_interrupted(conn)
        state = conn.execute("SELECT state FROM metadata_jobs WHERE id='c900'").fetchone()[0]
        conn.execute("DELETE FROM metadata_jobs WHERE id='c900'")
    next_id = run_job([row()], FakeCapture())["id"]
    return n >= 1 and state == "interrupted" and next_id != "c900", f"flipped {n}, state {state}, next id {next_id}"


def case_stopped_job_is_saved_as_stopped():
    gate = threading.Event()
    a, b, c = row("A"), row("B"), row("C")
    fake = FakeCapture(gate=gate)
    with mock.patch.object(ph, "_capture_one", fake), mock.patch.object(ph, "_Spares", NoSpares), \
            mock.patch.object(ph, "kill_tree"):
        started = ph.pictures_start([a, b, c])
        wait_for(lambda: len(fake.calls) == 2)
        ph.pictures_cancel()
        gate.set()
        status = wait_job()
    with db.connect(DB_PATH) as conn:
        saved = [j for j in metadata_jobs.list_saved(conn) if j["id"] == started["id"]][0]
    return (saved["state"] == "stopped" and all(i["state"] == "skipped" for i in status["items"])
            and status["done"] == status["skipped"] == status["total"] == 3), \
        f"saved {saved['state']}, items {[i['state'] for i in status['items']]}"


# ---------- the snapshot rule ----------

def case_snapshot_skipped_when_current_is_a_snapshot():
    ph._pictures["cancelled"] = False   # the case before stopped a job
    r = row("Acme", fmt="VST3")
    seed(r, 12, source="vst3-snapshot")
    snap = mock.Mock(return_value={"ok": True, "code": None, "reason": None, "method": "vst3-snapshot"})
    fake = FakeCapture(level=140)
    with mock.patch.object(ph, "_use_snapshot", snap), mock.patch.object(ph, "_capture_one", fake):
        result = ph._picture_one(r, None, {})
    skipped = (not snap.called and result and result["ok"] and current_bytes(r) == png(140)
               and info(r)["source"] == "auto-capture")
    fresh = row("Acme", fmt="VST3")
    seed(fresh, 13, source="auto-capture")
    with mock.patch.object(ph, "_use_snapshot", snap), mock.patch.object(ph, "_capture_one", FakeCapture()):
        used = ph._picture_one(fresh, None, {})
    return skipped and snap.called and used["method"] == "vst3-snapshot", f"skipped {skipped}, used {used}"


# ---------- the capture endpoint ----------

def case_endpoint_replace_rules():
    from app import web

    plain, mine, none, carried = row(), row(), row(), row()
    seed(plain, 1)
    seed(mine, 2, source="web", owner_set=1)
    seed(carried, 3, source="capture", provenance="bundle")
    rows = [plain, mine, none, carried]
    seen: list = []

    def fake_start(chosen, **kw):
        seen.append(([r["id"] for r in chosen], kw))
        return {"running": True}

    def call(**body):
        seen.clear()
        with mock.patch.object(web, "_hostable_rows", return_value=rows), mock.patch.object(web.plugin_host, "pictures_start", fake_start):
            web.pictures_capture(web.PicturesCaptureBody(**body))
        return seen[0]

    ids = lambda picked: sorted(picked[0])  # noqa: E731
    missing_only = call()
    replace_auto = call(replace=True, only_missing=False)
    replace_named = call(replace=True, ids=[mine["id"]])
    replace_manual = call(replace=True, include_manual=True)
    ok = (ids(missing_only) == [none["id"]] and missing_only[1]["replace"] is False and missing_only[1]["share_layouts"] is True
          and ids(replace_auto) == sorted([plain["id"], none["id"], carried["id"]])
          and replace_auto[1]["replace"] is True
          and ids(replace_named) == [mine["id"]]
          and ids(replace_manual) == sorted(r["id"] for r in rows))
    return ok, f"missing {ids(missing_only)}, replace {ids(replace_auto)}, named {ids(replace_named)}, manual {ids(replace_manual)}"


def case_endpoint_busy_is_409():
    from fastapi import HTTPException

    from app import web

    with mock.patch.object(web, "_hostable_rows", return_value=[]), \
            mock.patch.object(web.plugin_host, "pictures_start", side_effect=ph.PicturesBusy("The capture is stopping; try again in a moment.")):
        try:
            web.pictures_capture(web.PicturesCaptureBody())
        except HTTPException as e:
            return e.status_code == 409 and "stopping" in e.detail, f"{e.status_code} {e.detail}"
    return False, "no error"


CASES = [
    ("Capture: success swaps the picture in, backs the old one up, temp file gone", case_success_swaps_in_and_backs_up),
    ("Capture: a plugin without a picture gets an automatic one", case_new_plugin_gets_a_picture),
    ("Capture: a failed capture keeps the old picture", case_failed_capture_keeps_old_picture),
    ("Capture: a failed swap keeps the old picture", case_swap_failure_keeps_old_picture),
    ("Enqueue: dedup by plugin id, the running job grows", case_enqueue_dedups_and_grows_the_job),
    ("Enqueue: after the job ended a new job starts", case_enqueue_after_the_job_ended_starts_a_new_one),
    ("Enqueue: a preferred Stereo layout added before capture becomes the representative", case_enqueue_promotes_the_preferred_layout_before_capture),
    ("Dismiss: only the matching finished job is hidden", case_dismiss_only_the_matching_finished_job),
    ("Enqueue: refused while the job is stopping", case_enqueue_while_stopping_is_refused),
    ("Order: carried over, then missing, then the rest", case_order_carried_over_then_missing_then_rest),
    ("Lanes: Waves one at a time, interleaved with others", case_lanes_and_vendor_keys),
    ("Layout sharing: one capture serves Mono / Stereo / Mono-Stereo", case_layout_sharing_one_capture_serves_the_group),
    ("Layout sharing: off captures every component", case_layout_sharing_off_captures_each),
    ("Layout sharing: the owner's picture is never overwritten", case_layout_sharing_never_overwrites_the_owners_picture),
    ("Layout sharing: the next sibling takes over after a failure", case_layout_fallback_to_the_next_sibling),
    ("Layout sharing: all failing keeps each reason", case_layout_all_fail_each_keeps_its_reason),
    ("Persistence: the job row, items and options", case_job_row_is_saved),
    ("Persistence: a running row becomes interrupted at restart", case_restart_marks_a_running_row_interrupted),
    ("Persistence: a stopped job is saved as stopped", case_stopped_job_is_saved_as_stopped),
    ("Snapshot rule: skipped when the current picture is a snapshot", case_snapshot_skipped_when_current_is_a_snapshot),
    ("Endpoint: replace rules and the owner's pictures", case_endpoint_replace_rules),
    ("Endpoint: 409 while the job is stopping", case_endpoint_busy_is_409),
]


def main() -> int:
    results = []
    try:
        for name, case in CASES:
            try:
                with mock.patch.object(ph.capture_capacity, 'plan', return_value={'lanes': 2}), \
                        mock.patch.object(ph.capture_capacity, 'available_memory', return_value=16 * 1024**3):
                    passed, detail = case()
            except Exception as e:  # noqa: BLE001 - a crash is a failed case, the rest still run
                import traceback
                passed, detail = False, f"exception: {type(e).__name__}: {e}\n{traceback.format_exc()}"
            results.append(bool(passed))
            print(f"{'PASS' if passed else 'FAIL'}  {name}\n      {detail}", flush=True)
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    print(f"\n{sum(results)} of {len(results)} cases PASS")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
