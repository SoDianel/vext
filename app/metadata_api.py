"""Actions > Metadata endpoints (docs/METADATA_SECTIONS_SPEC.md, section 5.2): counts, the five
section lists, preview and run of the four verbs (re-scan, re-analyze, re-investigate, re-capture),
the one activity feed, job control, and Apply / Discard / "Use FL's value" that don't depend on a
row still being listed. The definitions live in app/metadata_sections.py.

Included from app/web.py next to `review.router`. Nothing here imports app.web at load time (web
imports this module); the few web helpers needed are fetched when a request arrives.
"""

import hashlib
import logging
import os
import sqlite3

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app import ai_agents, ai_batch, db, metadata_jobs, metadata_sections, pictures, plugin_host, scan_service
from app.config import DB_PATH
from app.hosting import waves
from app.metadata_sections import LINK_FIELDS, NONE_FLAG, SKIP_GONE, blank

CLEAR_VENDOR_SQL = "vendor=NULL"
CLEAR_PLUGIN_TYPE_SQL = "plugin_type=NULL"
CLEAR_CATEGORIES_SQL = "categories=''"


log = logging.getLogger("vext.metadata_api")
router = APIRouter()

SKIP_OWN_EDIT = "your own edit"
_WATCHED = ("vendor", "vendor_source", "plugin_type", "plugin_type_basis", "name", "version", "size_bytes")
_changes: dict = {}          # local job id -> {item id: [fields that changed]}, for the activity feed
KEEP_CHANGES = 20


# ---------- request bodies ----------

class RunBody(BaseModel):
    section: str
    verb: str
    scope: dict = Field(default_factory=lambda: {"kind": "section"})
    sub: dict = Field(default_factory=dict)       # secondary selects: {"link": "kvr"} / {"source": "web"}
    options: dict = Field(default_factory=dict)   # include_manual, share_layouts, ask_ai, limit
    agent: str | None = None       # AI agent id; "" = none (Pictures only); omitted = codex


class ApplyBody(BaseModel):
    scope: dict = Field(default_factory=lambda: {"kind": "ids", "ids": []})
    sub: dict = Field(default_factory=dict)
    overwrite_manual: bool = False
    replace_links: bool = False
    siblings: bool = True
    choices: dict[int, int] | None = None     # Pictures: plugin id -> chosen candidate id


class DiscardBody(BaseModel):
    scope: dict = Field(default_factory=lambda: {"kind": "ids", "ids": []})
    sub: dict = Field(default_factory=dict)


class ResumeBody(BaseModel):
    agent: str | None = None


def _bad(exc: Exception):
    return HTTPException(400, str(exc))


def _section(section: str) -> str:
    if section not in metadata_sections.SECTIONS:
        raise HTTPException(404, f"unknown section: {section}")
    return section


# ---------- summary, list ----------

@router.get("/api/metadata/summary")
def metadata_summary():
    with db.connect(DB_PATH) as conn:
        return metadata_sections.summary(conn)


@router.get("/api/metadata/activity")
def metadata_activity():
    """Everything running or recently finished, in one payload (the page polls this)."""
    capture = plugin_host.pictures_status()
    capture["queued_ids"] = metadata_sections.capture_queued_ids()
    local = []
    for job in metadata_jobs.status()["jobs"]:
        changed = _changes.get(job["id"], {})
        job = dict(job)
        job["items"] = [{**it, "changed": changed.get(it["id"], it.get("changed", []))} for it in job["items"]]
        local.append(job)
    with db.connect(DB_PATH) as conn:
        saved = metadata_jobs.list_saved(conn, "interrupted")
    interrupted = [{"id": j["id"], "kind": j["kind"], "verb": j["verb"], "section": j["section"],
                    "target": j["target"], "agent": j["agent"], "created_at": j["created_at"],
                    "remaining": len(_remaining(j))} for j in saved]
    return {"ai": ai_batch.status(), "capture": capture, "local": local, "interrupted": interrupted}


@router.get("/api/metadata/{section}")
def metadata_list(section: str, filter: str | None = None, q: str = "", link: str = "any", source: str = "any",
                  sort: str = "name", offset: int = 0, limit: int = 200):
    _section(section)
    if section == "links":
        sub = {"link": link}
    else:
        sub = {"source": source} if section == "pictures" else {}
    with db.connect(DB_PATH) as conn:
        try:
            return metadata_sections.list_rows(conn, section, filter, q, sub, sort, offset, limit)
        except ValueError as exc:
            raise _bad(exc)


# ---------- preview and run ----------

def _options(body: RunBody) -> dict:
    options = dict(body.options or {})
    if body.agent is not None:
        options["agent"] = body.agent
    return options


def _plan(conn, body: RunBody):
    section = _section(body.section)
    try:
        ids = metadata_sections.resolve(conn, section, body.scope, secondary=body.sub)
        return metadata_sections.plan(conn, section, body.verb, ids, _options(body)), ids
    except ValueError as exc:
        raise _bad(exc)


@router.post("/api/metadata/preview")
def metadata_preview(body: RunBody):
    with db.connect(DB_PATH) as conn:
        p, ids = _plan(conn, body)
    options = _options(body)
    ai = body.verb in ("reinvestigate", "investigate") and (body.section != "pictures" or options.get("agent", "codex") != "")
    return {"count": len(ids), "eligible": len(p.eligible), "ai_calls_max": len(p.eligible) if ai else 0,
            "skipped": p.skipped_counts(), "optional": p.optional, "waves": {"layout_shared": p.layout_shared},
            "names": p.first_names(), "targets": {t: len(v) for t, v in p.targets.items()}}


def _resolve_agent(conn, agent_id: str):
    """The agent's config, or an HTTP error saying why it can't run (as /api/ai/batch/start does)."""
    if agent_id not in ai_agents.AGENTS:
        raise HTTPException(400, "unknown agent")
    agent = ai_agents.get(agent_id)
    if not agent.supported:
        raise HTTPException(409, f"{agent.label} can't be used by VEXT yet: {agent.unsupported_reason}")
    if not agent.installed():
        raise HTTPException(409, f"Install {agent.label} first (Configuration > AI).")
    try:
        return ai_agents.config_for(conn, agent_id)
    except ai_agents.ResearchError as exc:
        raise HTTPException(400, str(exc))


def _nothing(p) -> HTTPException:
    counts = p.skipped_counts()
    why = "; ".join(f"{c['count']} {c['reason']}" for c in counts[:3])
    return HTTPException(409, "Nothing to do" + (f": {why}." if why else "."))


def _run(section: str, verb: str, plan, options: dict, agent: str | None) -> dict:
    if not plan.eligible:
        raise _nothing(plan)
    if verb in ("rescan", "reanalyze", "waves_repair"):
        local_verb = "picture_check" if section == "pictures" and verb == "reanalyze" else verb
        jobs = [_start_local(local_verb, section, plan, options)]
    elif verb in ("reinvestigate", "investigate"):
        jobs = _start_ai(section, verb, plan, options, agent)
    else:
        jobs = [_start_capture(plan, options)]
    return {"ok": True, "jobs": jobs, "skipped": plan.skipped_counts()}


@router.post("/api/metadata/run")
def metadata_run(body: RunBody):
    with db.connect(DB_PATH) as conn:
        p, _ids = _plan(conn, body)
    return _run(body.section, body.verb, p, _options(body), body.agent)


# -- local jobs --

def _snapshot(conn, plugin_id) -> dict:
    row = db.get_plugin(conn, plugin_id)
    snap = {k: row[k] for k in _WATCHED}
    snap["categories"] = ",".join(sorted(db.category_slugs_by_plugin(conn).get(plugin_id, [])))
    return snap


def _diff(before: dict, after: dict) -> list:
    return [k for k in after if after[k] != before.get(k)]


def _picture_check_one(conn, plugin_id, changed: dict | None = None) -> list:
    """Re-analyze in Pictures: hash the picture, make sure it has a record, and notice a Waves variant
    that still holds its bundle's picture."""
    row = db.get_plugin(conn, plugin_id)
    if row is None:
        raise metadata_jobs.ItemSkipped("it isn't in the catalog any more")
    host_path = row["host_path"]
    path = plugin_host.image_path(host_path)
    if not os.path.isfile(path):
        raise metadata_jobs.ItemSkipped("it has no picture")
    with open(path, "rb") as f:
        data = f.read()
    sha1 = hashlib.sha1(data, usedforsecurity=False).hexdigest()
    key, mtime = pictures._key(host_path), os.path.getmtime(path)
    rec = conn.execute("SELECT mtime, provenance, owner_set, sha1 FROM picture_meta WHERE key=?", (key,)).fetchone()
    if rec is None:
        touched = _record_untracked_picture(conn, row, data, sha1)
    elif rec[0] is None or abs(rec[0] - mtime) >= 1:
        # A recorded file replaced outside VEXT is an explicit owner choice, even if its bytes
        # happen to match an old bundle picture.
        pictures.record_source(conn, host_path, "capture", owner_set=1, sha1=sha1)
        touched = ["sha1", "provenance"]
    else:
        touched = _refresh_recorded_picture(conn, row, rec, data, sha1, key)
    if touched and changed is not None:
        changed[plugin_id] = touched
    return touched


def _matching_bundle_picture(host_path, data) -> str | None:
    bundle = waves.bundle_path(host_path)
    try:
        with open(plugin_host.image_path(bundle), "rb") as f:
            if f.read() == data:
                return pictures._key(bundle)
    except OSError:
        pass
    return None


def _record_untracked_picture(conn, row, data, sha1) -> list[str]:
    host_path = row["host_path"]
    bundle_key = None
    if row["format"] == "WAVES" and waves.is_variant(host_path):
        bundle_key = _matching_bundle_picture(host_path, data)
    automatic = bool((plugin_host.picture_capture_result(host_path) or {}).get("ok"))
    pictures.record_source(conn, host_path, "auto-capture" if automatic else "capture",
                           provenance="bundle" if bundle_key else "own", copied_from=bundle_key,
                           owner_set=0 if bundle_key or automatic else 1, sha1=sha1)
    return ["sha1", "provenance"] if bundle_key else ["sha1"]


def _refresh_recorded_picture(conn, row, rec, data, sha1, key) -> list[str]:
    touched = []
    if rec[3] != sha1:
        conn.execute("UPDATE picture_meta SET sha1=? WHERE key=?", (sha1, key))
        touched.append("sha1")
    if row["format"] == "WAVES" and rec[1] == "own" and not rec[2]:
        bundle_key = _matching_bundle_picture(row["host_path"], data)
        if bundle_key is not None:
            conn.execute("UPDATE picture_meta SET provenance='bundle', copied_from=? WHERE key=?",
                         (bundle_key, key))
            touched.append("provenance")
    return touched


def _local_runner(verb: str, _section: str):
    """(runner, finalize, changes) for a local job."""
    if verb == "waves_repair":
        return _waves_repair_runner()
    if verb == "rescan":
        return _rescan_runner()
    if verb == "reanalyze":
        return _reanalyze_runner()
    changes: dict = {}
    return (lambda conn, pid: _picture_check_one(conn, pid, changes)), None, changes


def _waves_repair_runner() -> tuple:
    changes: dict = {}
    def remove(conn, pid):
        row = db.get_plugin(conn, pid)
        if row is None:
            raise metadata_jobs.ItemSkipped(SKIP_GONE)
        info = pictures.picture_info(conn, row["host_path"])
        if row["format"] != "WAVES" or not info or info["provenance"] != "bundle" or info["owner_set"]:
            raise metadata_jobs.ItemSkipped("it no longer has a carried-over picture")
        pictures.remove_picture(conn, row["host_path"], "waves-repair")
        changes[pid] = ["picture"]
        return changes[pid]
    return remove, None, changes


def _rescan_runner() -> tuple:
    changes: dict = {}
    state: dict = {}
    def runner(conn, pid):
        if "rescan" not in state:
            state["rescan"] = scan_service.Rescan(conn)
        result = state["rescan"].one(conn, pid)
        changes[pid] = sorted(result)
        return changes[pid]

    def finalize(conn, done):
        if "rescan" in state:
            state["rescan"].finish(conn, done)
    return runner, finalize, changes


def _reanalyze_runner() -> tuple:
    changes: dict = {}
    before: dict = {}

    def runner(conn, pid):
        if db.get_plugin(conn, pid) is None:
            raise metadata_jobs.ItemSkipped("it isn't in the catalog any more")
        before[pid] = _snapshot(conn, pid)
        return []

    def finalize(conn, done):
        if done:
            scan_service.refresh_analysis(conn, done)
        for pid in done:
            if db.get_plugin(conn, pid) is not None:
                diff = _diff(before.get(pid, {}), _snapshot(conn, pid))
                if diff:
                    changes[pid] = diff
        return changes
    return runner, finalize, changes


def _start_local(verb: str, section: str, plan, options: dict) -> dict:
    runner, finalize, changes = _local_runner(verb, section)
    items = [{"id": i, "name": plan.names.get(i)} for i in plan.eligible]
    try:
        job_id = metadata_jobs.start(verb, section, items, runner, options, DB_PATH, finalize)
    except metadata_jobs.JobBusy as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    _changes[job_id] = changes
    for old in list(_changes)[:-KEEP_CHANGES]:
        del _changes[old]
    return {"kind": "local", "id": job_id, "verb": verb, "queued": len(items)}


# -- AI batches --

def _start_ai(section: str, verb: str, plan, options: dict, agent: str | None) -> list:
    agent_id = "codex" if agent is None else agent
    if not agent_id and section != "pictures":
        raise HTTPException(400, "Pick an AI agent for this investigation.")
    redo = verb == "reinvestigate"
    with db.connect(DB_PATH) as conn:
        cfg = _resolve_agent(conn, agent_id) if agent_id else None
        template = db.get_setting(conn, "codex_prompt", "") or None
        concurrency = db.get_setting(conn, "ai_concurrency", str(ai_batch.DEFAULT_CONCURRENCY))
    ask_ai = _picture_ask_ai(section, options.get("ask_ai"), redo, cfg)
    jobs, errors = _start_ai_targets(section, plan, options, cfg, template, concurrency, ask_ai, redo)
    if not jobs:
        raise HTTPException(409, errors[0] if errors else "Nothing to do.")
    if errors:
        jobs[0]["errors"] = errors
    return jobs


def _picture_ask_ai(section, ask_ai, redo, cfg) -> bool | None:
    if section == "pictures" and ask_ai is None:
        if redo and cfg is not None:
            ask_ai = True
        else:
            ask_ai = False if cfg is None else None
    return ask_ai


def _start_ai_targets(section, plan, options, cfg, template, concurrency, ask_ai, redo) -> tuple:
    jobs, errors = [], []
    for target, ids in plan.targets.items():
        try:
            started = ai_batch.start(DB_PATH, target, cfg, template, concurrency, limit=options.get("limit"),
                                     ids=ids, ask_ai=ask_ai if target == "image" else None,
                                     mode="redo" if redo else "new", include_manual=bool(options.get("include_manual")),
                                     section=section)
        except (RuntimeError, ValueError) as exc:
            errors.append(str(exc))
            continue
        jobs.append({"kind": "ai", "id": started[0], "target": target, "queued": started[1]})
    return jobs, errors


# -- capture --

def _capture_order(plan) -> list:
    """Carried-over pictures first, then missing ones, then the rest (the capture job sorts inside each)."""
    with db.connect(DB_PATH) as conn:
        ctx = metadata_sections.context(conn, "pictures", want=set())
        rows = []
        for pid in plan.eligible:
            r = ctx.by_id.get(pid)
            if r is not None:
                meta = ctx.meta_of(r)
                if meta and meta["current"] and meta["provenance"] == "bundle":
                    rank = 0
                else:
                    rank = 1 if meta is None else 2
                rows.append((rank, r))
    rows.sort(key=lambda t: t[0])
    return [r for _rank, r in rows]


def _start_capture(plan, options: dict):
    rows = _capture_order(plan)
    kwargs = {"label": lambda r: r["name"] or os.path.basename(r["host_path"]),
              "replace": True, "share_layouts": bool(options.get("share_layouts", True))}
    try:
        status = plugin_host.pictures_enqueue(rows, **kwargs)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    return {"kind": "capture", "id": (status or {}).get("id"), "queued": len(rows)}


# ---------- job control ----------

def _remaining(job: dict) -> list:
    return [it["id"] for it in job["items"] if it.get("state") in ("queued", "running")]


@router.post("/api/metadata/jobs/{job_id}/stop")
def metadata_job_stop(job_id: str):
    """Stops a job of any kind: b* AI batch, c* capture job, m* local job."""
    if job_id.startswith("b"):
        ai_batch.stop(job_id)
    elif job_id.startswith("m"):
        metadata_jobs.stop(job_id)
    elif job_id.startswith("c"):
        plugin_host.pictures_cancel()
    else:
        raise HTTPException(404, "unknown job")
    return {"ok": True}


@router.delete("/api/metadata/jobs/{job_id}")
def metadata_job_dismiss(job_id: str):
    """Forgets an interrupted or finished job record (a running one stays)."""
    dismissed = metadata_jobs.dismiss(job_id, DB_PATH)
    if dismissed and job_id.startswith("b"):
        with ai_batch._registry_lock:
            batch = ai_batch._batches.get(job_id)
            if batch is not None and not batch.running:
                del ai_batch._batches[job_id]
    elif dismissed and job_id.startswith("c"):
        forget = getattr(plugin_host, "pictures_dismiss", None)
        if forget is not None:
            forget(job_id)
    return {"ok": True, "dismissed": dismissed}


_RESUME_VERB = {"picture_check": "reanalyze", "capture": "recapture"}


@router.post("/api/metadata/jobs/{job_id}/resume")
def metadata_job_resume(job_id: str, body: ResumeBody | None = None):
    """Runs the items an interrupted job had not finished as a new job (same verb and options)."""
    with db.connect(DB_PATH) as conn:
        job = next((j for j in metadata_jobs.list_saved(conn, "interrupted") if j["id"] == job_id), None)
        if job is None:
            raise HTTPException(404, "no such interrupted job")
        ids = _remaining(job)
        if not ids:
            metadata_jobs.dismiss(job_id, DB_PATH)
            raise HTTPException(409, "Nothing is left to do for that job.")
        section = job["section"] or ""
        verb = _RESUME_VERB.get(job["verb"], job["verb"])
        if job["kind"] == "capture":
            section, verb = "pictures", "recapture"
        options = dict(job["options"] or {})
        agent = body.agent if body and body.agent is not None else job["agent"]
        try:
            if verb == "waves_repair":
                plan = _repair_plan(conn, ids)
            else:
                plan = metadata_sections.plan(conn, _section(section), verb, ids,
                                              {**options, "agent": agent if agent is not None else "codex"})
        except ValueError as exc:
            raise _bad(exc)
    result = _run(section, verb, plan, options, agent if agent is not None else "codex")
    metadata_jobs.dismiss(job_id, DB_PATH)
    return result


# ---------- apply and discard ----------

def _clear(conn, pid: int, sets: str) -> None:
    conn.execute(f"UPDATE enrichment_suggestions SET {sets} WHERE plugin_id=?", (pid,))


def _drop_if_empty(conn, pid: int) -> None:
    from app import review
    review._drop_if_empty(conn, pid)


def _suggestion_row(conn, pid: int):
    conn.row_factory = sqlite3.Row
    return db.get_enrichment_suggestion(conn, pid)


def _apply_vendor(conn, row, e, body: ApplyBody):
    value = e["vendor"]
    if blank(value):
        return None
    if row["vendor_source"] == "manual":
        if (row["vendor"] or "").lower() == value.lower():
            _clear(conn, row["id"], CLEAR_VENDOR_SQL)      # nothing to change: the answer is moot
            _drop_if_empty(conn, row["id"])
            return None
        if not body.overwrite_manual:
            return SKIP_OWN_EDIT
    db.update_plugin_manual(conn, row["id"], {"vendor": value})
    if e["vendor_url"] and not db.get_vendor_info(conn, value):
        db.upsert_vendor_reference(conn, value, e["vendor_url"], e["vendor_status"], e["vendor_status_note"],
                                   source="manual")
    _clear(conn, row["id"], CLEAR_VENDOR_SQL)
    return True


def _apply_type(conn, row, e, body: ApplyBody):
    value = e["plugin_type"]
    if blank(value):
        return None
    if not db.is_plugin_type(conn, value):
        return "not a plugin type"
    if row["plugin_type_source"] == "manual":
        if row["plugin_type"] == value:
            _clear(conn, row["id"], CLEAR_PLUGIN_TYPE_SQL)
            _drop_if_empty(conn, row["id"])
            return None
        if not body.overwrite_manual:
            return SKIP_OWN_EDIT
    db.update_plugin_manual(conn, row["id"], {"plugin_type": value})
    _clear(conn, row["id"], CLEAR_PLUGIN_TYPE_SQL)
    return True


def _apply_categories(conn, row, e, body: ApplyBody):
    slugs = [x for x in (e["categories"] or "").split(",") if x]
    if not slugs:
        return None
    if db.plugin_has_manual_categories(conn, row["id"]):
        if set(db.category_slugs_by_plugin(conn).get(row["id"], [])) == set(slugs):
            _clear(conn, row["id"], CLEAR_CATEGORIES_SQL)
            _drop_if_empty(conn, row["id"])
            return None
        if not body.overwrite_manual:
            return SKIP_OWN_EDIT
    db.set_plugin_categories_manual(conn, row["id"], slugs)
    _clear(conn, row["id"], CLEAR_CATEGORIES_SQL)
    return True


def _apply_links(conn, row, e, body: ApplyBody):
    from app import review
    value = review._suggestion("links", e, row)
    if value is None:
        return None
    changes = dict(value["found"])
    changes.update({NONE_FLAG[f]: True for f in value["none"]})
    if body.replace_links:
        changes.update(value["changed"])
    if not changes:
        return "only different links, tick Replace changed links"
    db.update_plugin_manual(conn, row["id"], changes)
    if body.siblings and row["format"] == "WAVES":
        _fill_waves_link_siblings(conn, row, changes, value["found"])
    # A normal Apply fills gaps. Keep different existing links waiting until the owner explicitly
    # chooses Replace changed links; otherwise a mixed answer silently loses its relook findings.
    clear_fields = LINK_FIELDS if body.replace_links else tuple(value["found"])
    if clear_fields:
        _clear(conn, row["id"], ", ".join(f"{f}=NULL" for f in clear_fields))
    _clear(conn, row["id"], "links_checked=0")
    return True


def _fill_waves_link_siblings(conn, row, changes, found) -> None:
    bundle = waves.bundle_path(row["host_path"]).lower()
    mine = {k: v for k, v in changes.items() if k in found or k in NONE_FLAG.values()}
    for other in conn.execute("SELECT * FROM plugins WHERE format='WAVES' AND id != ?", (row["id"],)).fetchall():
        if waves.bundle_path(other["host_path"]).lower() != bundle:
            continue
        fill = _missing_sibling_links(other, mine)
        if fill:
            db.update_plugin_manual(conn, other["id"], fill)


def _missing_sibling_links(other, mine) -> dict:
    fill = {}
    for f in LINK_FIELDS:
        if blank(other[f]) and not other[NONE_FLAG[f]]:
            if f in mine:
                fill[f] = mine[f]
            elif NONE_FLAG[f] in mine:
                fill[NONE_FLAG[f]] = True
    return fill


_APPLIERS = {"vendor": _apply_vendor, "type": _apply_type, "categories": _apply_categories, "links": _apply_links}


def _scope_ids(conn, section: str, scope: dict, sub: dict) -> list:
    try:
        return metadata_sections.resolve(conn, section, scope, secondary=sub)
    except ValueError as exc:
        raise _bad(exc)


@router.post("/api/metadata/{section}/apply")
def metadata_apply(section: str, body: ApplyBody):
    """Applies the waiting answer of every row in scope that has one, whether or not the row is still
    in the filter it was found by."""
    _section(section)
    with db.connect(DB_PATH) as conn:
        ids = _scope_ids(conn, section, body.scope, body.sub)
        if section == "vendors":
            applied, skipped = _apply_vendor_scope(conn, ids)
        elif section == "pictures":
            applied, skipped = _apply_picture_scope(conn, ids, body)
        else:
            applied, skipped = _apply_plugin_scope(conn, section, ids, body)
            db.sync_plugin_vendor_info(conn)
    return {"ok": True, "applied": applied, "skipped": skipped}


def _apply_vendor_scope(conn, ids) -> tuple:
    applied, skipped = 0, []
    for name in ids:
        if conn.execute("SELECT 1 FROM vendor_suggestions WHERE vendor=?", (name,)).fetchone() is None:
            continue
        try:
            db.apply_vendor_suggestion(conn, name)
            applied += 1
        except ValueError as exc:
            skipped.append({"id": name, "reason": str(exc)})
    return applied, skipped


def _apply_picture_choice(conn, pid, cands, body) -> str | None:
    choices = body.choices or {}
    chosen = choices.get(pid)
    sug = next((c for c in cands if c["id"] == chosen), None) if chosen is not None else cands[0]
    if sug is None:
        return "the chosen picture isn't one of its candidates"
    try:
        pictures.apply_suggestion(conn, sug["id"], replace=bool(body.overwrite_manual) or sug.get("origin") == "link")
    except FileExistsError:
        return "a picture you chose"
    except (ValueError, OSError) as exc:
        return str(exc)
    return None


def _apply_picture_scope(conn, ids, body) -> tuple:
    applied, skipped = 0, []
    waiting = pictures.list_suggestions(conn, set(ids))
    for pid in ids:
        cands = waiting.get(pid)
        if not cands:
            continue
        reason = _apply_picture_choice(conn, pid, cands, body)
        if reason is not None:
            skipped.append({"id": pid, "reason": reason})
        else:
            applied += 1
    return applied, skipped


def _apply_plugin_scope(conn, section, ids, body) -> tuple:
    applied, skipped = 0, []
    apply_one = _APPLIERS[section]
    for pid in ids:
        row = db.get_plugin(conn, pid)
        if row is None:
            skipped.append({"id": pid, "reason": SKIP_GONE})
            continue
        e = _suggestion_row(conn, pid)
        if e is None:
            continue
        result = apply_one(conn, row, e, body)
        if result is True:
            _drop_if_empty(conn, pid)
            applied += 1
        elif result:
            skipped.append({"id": pid, "reason": result})
    return applied, skipped


_DISCARD = {
    "vendor": ("vendor", CLEAR_VENDOR_SQL),
    "type": ("plugin_type", CLEAR_PLUGIN_TYPE_SQL),
    "categories": ("categories", CLEAR_CATEGORIES_SQL),
}


@router.post("/api/metadata/{section}/discard")
def metadata_discard(section: str, body: DiscardBody):
    """Drops the waiting answer of every row in scope. The plugins themselves are untouched."""
    _section(section)
    with db.connect(DB_PATH) as conn:
        ids = _scope_ids(conn, section, body.scope, body.sub)
        if section == "vendors":
            discarded = _discard_vendor_scope(conn, ids)
        elif section == "pictures":
            discarded = _discard_picture_scope(conn, ids)
        else:
            discarded = _discard_plugin_scope(conn, section, ids)
    return {"ok": True, "discarded": discarded}


def _discard_vendor_scope(conn, ids) -> int:
    discarded = 0
    for name in ids:
        if conn.execute("SELECT 1 FROM vendor_suggestions WHERE vendor=?", (name,)).fetchone():
            db.delete_vendor_suggestion(conn, name)
            discarded += 1
    return discarded


def _discard_picture_scope(conn, ids) -> int:
    discarded = 0
    for pid in pictures.list_suggestions(conn, set(ids)):
        pictures.discard_suggestions(conn, pid)
        discarded += 1
    return discarded


def _discard_plugin_scope(conn, section, ids) -> int:
    discarded = 0
    for pid in ids:
        e = _suggestion_row(conn, pid)
        if e is not None and _discard_plugin_suggestion(conn, section, pid, e):
            discarded += 1
    return discarded


def _discard_plugin_suggestion(conn, section, pid, e) -> bool:
    if section == "links":
        if not (any(not blank(e[f]) for f in LINK_FIELDS) or e["links_checked"]):
            return False
        _clear(conn, pid, "store_url=NULL, kvr_url=NULL, equipboard_url=NULL, links_checked=0")
    else:
        column, sets = _DISCARD[section]
        if blank(e[column]):
            return False
        _clear(conn, pid, sets)
    _drop_if_empty(conn, pid)
    return True


# ---------- use FL Studio's value ----------

class UseFlBody(BaseModel):
    scope: dict = {"kind": "ids", "ids": []}
    sub: dict = {}


@router.post("/api/metadata/vendor/use-fl")
def metadata_use_fl_vendor(body: UseFlBody):
    """Rows that are Missing a vendor and have FL's: FL's vendor (canonical spelling) as a manual edit."""
    applied, skipped = 0, []
    with db.connect(DB_PATH) as conn:
        ids = _scope_ids(conn, "vendor", body.scope, body.sub)
        ctx = metadata_sections.context(conn, "vendor", want={"missing"})
        for pid in ids:
            row = ctx.by_id.get(pid)
            if row is None:
                skipped.append({"id": pid, "reason": SKIP_GONE})
            elif "missing" not in metadata_sections.row_flags(ctx, row):
                skipped.append({"id": pid, "reason": "it already has a vendor"})
            elif blank(row["fl_vendor"]):
                skipped.append({"id": pid, "reason": "FL Studio names no vendor for it"})
            elif row["vendor_source"] == "manual":
                skipped.append({"id": pid, "reason": SKIP_OWN_EDIT})
            else:
                from app import vendors_catalog
                db.update_plugin_manual(conn, pid, {"vendor": vendors_catalog.canonicalize(row["fl_vendor"])})
                applied += 1
        db.sync_plugin_vendor_info(conn)
    return {"ok": True, "applied": applied, "skipped": skipped}


@router.post("/api/metadata/type/use-fl")
def metadata_use_fl_type(body: UseFlBody):
    """Rows whose type is Missing or Conflicting and that FL has a type for: FL's type as a manual edit."""
    applied, skipped = 0, []
    with db.connect(DB_PATH) as conn:
        ids = _scope_ids(conn, "type", body.scope, body.sub)
        ctx = metadata_sections.context(conn, "type", want={"missing", "conflicting"})
        for pid in ids:
            row = ctx.by_id.get(pid)
            if row is None:
                skipped.append({"id": pid, "reason": SKIP_GONE})
                continue
            flags = metadata_sections.row_flags(ctx, row)
            if not ({"missing", "conflicting"} & flags):
                skipped.append({"id": pid, "reason": "its type is not missing or in conflict"})
            elif blank(row["fl_type"]) or not db.is_plugin_type(conn, row["fl_type"]):
                skipped.append({"id": pid, "reason": "FL Studio names no type for it"})
            elif row["plugin_type_source"] == "manual":
                skipped.append({"id": pid, "reason": SKIP_OWN_EDIT})
            else:
                db.update_plugin_manual(conn, pid, {"plugin_type": row["fl_type"]})
                applied += 1
    return {"ok": True, "applied": applied, "skipped": skipped}


# ---------- explicit repair of the old Waves bundle-picture copies ----------

class WavesRepairBody(BaseModel):
    action: str = "detect"
    ids: list[int] | None = None
    share_layouts: bool = True


def _repair_plan(conn, ids=None):
    ctx = metadata_sections.context(conn, "pictures", want={"carried_over"})
    requested = list(ids) if ids is not None else [r["id"] for r in ctx.rows
        if "carried_over" in metadata_sections.row_flags(ctx, r)]
    plan = metadata_sections.Plan("pictures", "waves_repair", requested)
    for pid in dict.fromkeys(requested):
        row = ctx.by_id.get(pid)
        if row is None:
            plan.skip(pid, None, SKIP_GONE)
            continue
        plan.names[pid] = row["name"]
        meta = ctx.meta_of(row)
        if row["format"] != "WAVES" or not meta or not meta["current"] or meta["provenance"] != "bundle" or meta["owner_set"]:
            plan.skip(pid, row["name"], "it no longer has a carried-over picture")
        else:
            plan.eligible.append(pid)
    return plan


@router.post("/api/pictures/waves-repair")
def waves_picture_repair(body: WavesRepairBody):
    """Detect inherited images, remove only marked bundle copies with backups, or re-capture them.
    Removing/recapturing is always requested explicitly; startup only classifies existing files."""
    if body.action not in ("detect", "remove", "recapture"):
        raise HTTPException(400, "action must be detect, remove or recapture")
    with db.connect(DB_PATH) as conn:
        if body.action == "detect":
            ids = body.ids if body.ids is not None else [r["id"] for r in db.catalog_plugins(conn)
                                                        if r["format"] == "WAVES"]
            plan = metadata_sections.plan(conn, "pictures", "reanalyze", ids)
        else:
            plan = _repair_plan(conn, body.ids)
            if body.action == "recapture":
                plan = metadata_sections.plan(conn, "pictures", "recapture", plan.eligible,
                                               {"share_layouts": body.share_layouts})
    verb = {"detect": "reanalyze", "remove": "waves_repair", "recapture": "recapture"}[body.action]
    return _run("pictures", verb, plan, {"share_layouts": body.share_layouts}, None)
