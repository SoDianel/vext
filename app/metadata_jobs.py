"""Local metadata jobs (re-scan, re-analyze, picture check, Waves picture repair) and the saved
job history shared with the AI batches (app/ai_batch.py) and the capture job.

A local job runs on a daemon thread, one at a time. It waits for the scan lock (so it never
interleaves with a scan or the folder watcher's automatic one), then walks its items in order
calling a runner supplied by the caller: runner(conn, item_id) -> None. A runner that raises marks
that item failed (its own writes are rolled back); ItemSkipped marks it skipped with a reason.
The job commits every COMMIT_EVERY items and honors Stop between items.

Every kind of job is also written to the `metadata_jobs` table (written on start, item states at
most every FLUSH_INTERVAL seconds and on finish) so that after a restart the owner can see what was
interrupted. The in-memory registries stay the source of live status. Nothing resumes on its own.
"""

import json
import logging
import sqlite3
import threading
import time
from datetime import datetime, timezone

from app import db

log = logging.getLogger("vext.metadata_jobs")

VERBS = ("rescan", "reanalyze", "picture_check", "waves_repair")
COMMIT_EVERY = 25          # items per write transaction
FLUSH_INTERVAL = 2.0       # seconds between two item-state writes of one job
KEEP_SAVED = 20            # finished / stopped jobs kept in the table
KEEP_IN_MEMORY = 5         # finished local jobs kept for status()
BUSY_MESSAGE = "A re-scan is running. Wait for it or stop it."


class JobBusy(RuntimeError):
    """Another local job is running (the endpoint answers 409)."""


class ItemSkipped(Exception):
    """Raised by a runner for an item that must not be processed; str() is the reason."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------- the saved table (also used by ai_batch and the capture job) ----------

def _item_rows(items) -> str:
    return json.dumps(
        [{"id": i.get("id"), "name": i.get("name"), "state": i.get("state"), "error": i.get("error"), "changed": i.get("changed")}
         for i in items], ensure_ascii=False)


def _save_items(conn, job_id: str, items, state: str | None = None, finished_at: str | None = None) -> None:
    if state is None:
        conn.execute("UPDATE metadata_jobs SET items=? WHERE id=?", (_item_rows(items), job_id))
    else:
        conn.execute("UPDATE metadata_jobs SET items=?, state=?, finished_at=? WHERE id=?",
                     (_item_rows(items), state, finished_at, job_id))


def prune(conn, keep: int = KEEP_SAVED) -> None:
    """Keeps the last `keep` finished / stopped jobs. Running and interrupted ones stay."""
    conn.execute(
        "DELETE FROM metadata_jobs WHERE state IN ('done', 'stopped') AND id NOT IN ("
        "SELECT id FROM metadata_jobs WHERE state IN ('done', 'stopped') "
        "ORDER BY created_at DESC, rowid DESC LIMIT ?)", (keep,))


def next_counter(db_path: str, prefix: str) -> int:
    """The highest number already used by a saved job id like 'b12' / 'm3' (0 when none), so ids
    stay unique across restarts. Never raises."""
    try:
        with db.connect(db_path) as conn:
            best = 0
            for (job_id,) in conn.execute("SELECT id FROM metadata_jobs WHERE id LIKE ?", (prefix + "%",)):
                tail = job_id[len(prefix):]
                if tail.isdigit():
                    best = max(best, int(tail))
            return best
    except Exception:  # noqa: BLE001
        log.warning("Couldn't read the saved job ids", exc_info=True)
        return 0


class JobWriter:
    """Writes one job's row. Every method swallows its errors: saving the history must never
    break the job it describes."""

    def __init__(self, db_path: str, job_id: str, interval: float = FLUSH_INTERVAL):
        self.db_path = db_path
        self.job_id = job_id
        self.interval = interval
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def start(self, kind: str, verb: str, section: str | None, target: str | None, agent: str | None,
              options: dict, items, created_at: str) -> None:
        try:
            with db.connect(self.db_path) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO metadata_jobs "
                    "(id, kind, verb, section, target, agent, options, items, state, created_at, finished_at) "
                    "VALUES (?,?,?,?,?,?,?,?,'running',?,NULL)",
                    (self.job_id, kind, verb, section, target, agent,
                     json.dumps(options or {}, ensure_ascii=False, default=str), _item_rows(items), created_at))
        except Exception:  # noqa: BLE001
            log.warning("Couldn't save job %s", self.job_id, exc_info=True)

    def maybe(self, items_fn, conn=None) -> None:
        """Writes the item states unless that was done less than `interval` seconds ago. `items_fn`
        returns the current items. With `conn`, writes through it (the job thread's own connection,
        which may hold the write lock) and commits."""
        now = time.monotonic()
        if now - self._last < self.interval or not self._lock.acquire(blocking=False):
            return
        try:
            self._last = now
            self._write(items_fn(), None, None, conn)
        finally:
            self._lock.release()

    def finish(self, items, state: str, finished_at: str | None = None, conn=None) -> None:
        with self._lock:
            self._write(items, state, finished_at or _now(), conn, final=True)

    def _write(self, items, state, finished_at, conn, final: bool = False) -> None:
        try:
            if conn is not None:
                _save_items(conn, self.job_id, items, state, finished_at)
                if final:
                    prune(conn)
                conn.commit()
                return
            with db.connect(self.db_path) as own:
                _save_items(own, self.job_id, items, state, finished_at)
                if final:
                    prune(own)
        except Exception:  # noqa: BLE001
            log.warning("Couldn't save job %s", self.job_id, exc_info=True)


def mark_interrupted(conn) -> int:
    """Backend start: a job still 'running' in the table lost its process. Returns how many."""
    cur = conn.execute("UPDATE metadata_jobs SET state='interrupted' WHERE state='running'")
    return cur.rowcount


def _counts(items) -> dict:
    counts = {"queued": 0, "running": 0, "done": 0, "failed": 0, "skipped": 0}
    for it in items:
        counts[it.get("state")] = counts.get(it.get("state"), 0) + 1
    return counts


def list_saved(conn, state: str | None = None) -> list[dict]:
    """Saved jobs, newest first: interrupted and finished (and running ones of this process).
    `state` filters ('interrupted', 'done', 'stopped', 'running')."""
    sql = ("SELECT id, kind, verb, section, target, agent, options, items, state, created_at, finished_at "
           "FROM metadata_jobs")
    params: tuple = ()
    if state:
        sql += " WHERE state=?"
        params = (state,)
    sql += " ORDER BY created_at DESC, rowid DESC"
    out = []
    for r in conn.execute(sql, params).fetchall():
        try:
            options, items = json.loads(r[6] or "{}"), json.loads(r[7] or "[]")
        except ValueError:
            options, items = {}, []
        out.append({"id": r[0], "kind": r[1], "verb": r[2], "section": r[3], "target": r[4], "agent": r[5],
                    "options": options, "items": items, "state": r[8], "created_at": r[9],
                    "finished_at": r[10], "total": len(items), "counts": _counts(items)})
    return out


def dismiss(job_id: str, db_path: str | None = None) -> bool:
    """Forgets a saved job (an interrupted one stays listed until this). A running job can't be
    dismissed. Returns whether a row went."""
    if db_path is None:
        from app.config import DB_PATH
        db_path = DB_PATH
    with db.connect(db_path) as conn:
        cur = conn.execute("DELETE FROM metadata_jobs WHERE id=? AND state != 'running'", (job_id,))
        gone = cur.rowcount > 0
    with _registry_lock:
        job = _jobs.get(job_id)
        if job is not None and not job.running:
            del _jobs[job_id]
    return gone


# ---------- local jobs ----------

class _Job:
    def __init__(self, job_id: str, verb: str, section: str | None, options: dict, db_path: str):
        self.id = job_id
        self.verb = verb
        self.section = section
        self.options = options
        self.db_path = db_path
        self.lock = threading.Lock()
        self.running = True
        self.state = "running"
        self.stop_requested = threading.Event()
        self.waiting_for_scan = False
        self.items: dict = {}
        self.order: list = []
        self.started_at = _now()
        self.finished_at: str | None = None
        self.error: str | None = None
        self.writer: JobWriter | None = None


_jobs: dict[str, _Job] = {}
_registry_lock = threading.Lock()
_counter = 0


def _set(job: _Job, key, **changes) -> None:
    with job.lock:
        job.items[key].update(changes)


def _items_of(job: _Job) -> list[dict]:
    with job.lock:
        return [dict(job.items[k]) for k in job.order]


def _scan_lock():
    from app import scan_service
    return scan_service._scan_lock


def _run_item(conn, runner, key):
    """One item inside a savepoint, so a runner that fails halfway leaves no partial write behind
    (a runner that commits by itself ends the savepoint; then there is nothing to roll back)."""
    try:
        conn.execute("SAVEPOINT vext_item")
        saved = True
    except sqlite3.Error:
        saved = False
    try:
        result = runner(conn, key)
    except BaseException:
        if saved:
            try:
                conn.execute("ROLLBACK TO vext_item")
                conn.execute("RELEASE vext_item")
            except sqlite3.Error:
                pass
        raise
    if saved:
        try:
            conn.execute("RELEASE vext_item")
        except sqlite3.Error:
            pass
    return result


def _finalize_items(job, conn, finalize):
    # Once, for the items that finished (a stopped job still finishes the ones it did): the work
    # that is cheaper for all of them together, like the analysis passes of a re-scan.
    done = [k for k in job.order if job.items[k]["state"] == "done"]
    try:
        changes = finalize(conn, done)
        if isinstance(changes, dict):
            for key in done:
                if key in changes:
                    _set(job, key, changed=changes[key])
    except Exception as exc:  # noqa: BLE001
        log.exception("Job %s: finishing failed", job.id)
        job.error = str(exc) or exc.__class__.__name__
    conn.commit()



def _process_item(job, key, runner, conn):
    _set(job, key, state="running")
    try:
        changed = _run_item(conn, runner, key)
        _set(job, key, state="done", changed=changed if isinstance(changed, (dict, list, tuple)) else None)
    except ItemSkipped as exc:
        _set(job, key, state="skipped", error=str(exc) or None)
    except Exception as exc:  # noqa: BLE001 - one item's failure never ends the job
        log.info("Job %s: item %s failed: %s", job.id, key, exc)
        _set(job, key, state="failed", error=str(exc) or exc.__class__.__name__)


def _process(job: _Job, runner, conn, finalize=None) -> None:
    since_commit = 0
    for key in job.order:
        if job.stop_requested.is_set():
            break
        _process_item(job, key, runner, conn)
        since_commit += 1
        if since_commit >= int(job.options.get("commit_every", COMMIT_EVERY)):
            conn.commit()
            since_commit = 0
        if job.writer is not None:
            job.writer.maybe(lambda: _items_of(job), conn)
    conn.commit()
    if finalize is not None:
        _finalize_items(job, conn, finalize)


def _run(job: _Job, runner, finalize=None) -> None:
    lock = _scan_lock()
    acquired = False
    try:
        job.waiting_for_scan = True
        while not job.stop_requested.is_set():
            if lock.acquire(timeout=0.25):
                acquired = True
                break
        job.waiting_for_scan = False
        if acquired and not job.stop_requested.is_set():
            with db.connect(job.db_path) as conn:
                _process(job, runner, conn, finalize)
    except Exception as exc:  # noqa: BLE001
        log.exception("Job %s crashed", job.id)
        job.error = str(exc) or exc.__class__.__name__
    finally:
        if acquired:
            lock.release()
        job.waiting_for_scan = False
        with job.lock:
            for it in job.items.values():
                if it["state"] in ("queued", "running"):
                    it["state"] = "skipped"
            job.state = "stopped" if (job.stop_requested.is_set() or job.error) else "done"
            job.finished_at = _now()
        if job.writer is not None:
            job.writer.finish(_items_of(job), job.state, job.finished_at)
        with job.lock:
            job.running = False


def start(verb: str, section: str | None, item_ids, runner, options: dict | None = None,
          db_path: str | None = None, finalize=None) -> str:
    """Starts a local job over `item_ids` (ids, or {"id", "name"} dicts) and returns its id.
    `runner(conn, item_id)` handles one item. Raises JobBusy when a local job is already running,
    ValueError for an unknown verb or no items."""
    global _counter
    if verb not in VERBS:
        raise ValueError(f"Unknown job: {verb}")
    unique = {}
    for item in item_ids or []:
        item = item if isinstance(item, dict) else {"id": item}
        unique.setdefault(item["id"], item)
    items = list(unique.values())
    if not items:
        raise ValueError("Nothing to do.")
    if db_path is None:
        from app.config import DB_PATH
        db_path = DB_PATH
    with _registry_lock:
        if any(j.running for j in _jobs.values()):
            raise JobBusy(BUSY_MESSAGE)
        _counter = max(_counter, next_counter(db_path, "m")) + 1
        job = _Job(f"m{_counter}", verb, section, dict(options or {}), db_path)
        for i in items:
            job.items[i["id"]] = {"id": i["id"], "name": i.get("name"), "state": "queued", "error": None}
        job.order = [i["id"] for i in items]
        job.writer = JobWriter(db_path, job.id)
        _jobs[job.id] = job
        done = [j for j in _jobs.values() if not j.running]
        for old in done[:-KEEP_IN_MEMORY]:
            del _jobs[old.id]
    job.writer.start("local", verb, section, None, None, job.options, _items_of(job), job.started_at)
    threading.Thread(target=_run, args=(job, runner, finalize), name=f"vext-{job.id}", daemon=True).start()
    return job.id


def stop(job_id: str | None = None) -> None:
    """Stops the running local job (or the given one): items not yet started are skipped."""
    with _registry_lock:
        targets = [j for j in _jobs.values() if j.running and (job_id is None or j.id == job_id)]
    for job in targets:
        job.stop_requested.set()


def running() -> bool:
    with _registry_lock:
        return any(j.running for j in _jobs.values())


def _snapshot(job: _Job) -> dict:
    items = _items_of(job)
    return {
        "id": job.id,
        "kind": "local",
        "verb": job.verb,
        "section": job.section,
        "state": job.state,
        "running": job.running,
        "total": len(items),
        "counts": _counts(items),
        "items": items,
        "options": job.options,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "waiting_for_scan": job.waiting_for_scan,
        "stop_requested": job.stop_requested.is_set(),
        "error": job.error,
    }


def snapshot(job_id: str) -> dict | None:
    with _registry_lock:
        job = _jobs.get(job_id)
    return _snapshot(job) if job else None


def status() -> dict:
    """The local jobs of this process, oldest first: the running one and the latest finished."""
    with _registry_lock:
        jobs = [_snapshot(j) for j in _jobs.values()]
    return {"running": any(j["running"] for j in jobs), "jobs": jobs}


def _picture_backfill_items(conn, missing, os, pictures, plugin_host):
    items = []
    for row in db.catalog_plugins(conn):
        key = pictures._key(row["host_path"])
        if key not in missing:
            continue
        try:
            current = os.path.getmtime(plugin_host.image_path(row["host_path"]))
        except OSError:
            continue
        if missing[key] is not None and abs(current - missing[key]) < 1:
            items.append({"id": row["id"], "name": row["name"]})
    return items


def start_picture_backfill(db_path: str | None = None) -> str | None:
    """Background startup task: hash current legacy pictures once, without opening a plugin or
    changing a picture. Runs through the local registry so progress is visible and resumable.
    Called after old running jobs have been marked interrupted, on a housekeeping thread.
    """
    import os
    from app import pictures, plugin_host
    if db_path is None:
        from app.config import DB_PATH
        db_path = DB_PATH
    try:
        with db.connect(db_path) as conn:
            missing = {r[0]: r[1] for r in conn.execute(
                "SELECT key, mtime FROM picture_meta WHERE sha1 IS NULL")}
            items = _picture_backfill_items(conn, missing, os, pictures, plugin_host)
        if not items:
            return None
        # Imported after app startup: the router uses this registry too.
        from app.metadata_api import _picture_check_one
        changes = {}
        def runner(conn, pid):
            result = _picture_check_one(conn, pid, changes)
            return result if result is not None else changes.get(pid, [])
        while True:
            try:
                return start("picture_check", "pictures", items, runner,
                             options={"startup_backfill": True, "commit_every": 50}, db_path=db_path)
            except JobBusy:
                time.sleep(0.25)
    except Exception:
        log.exception("Couldn't check legacy picture hashes")
        return None
