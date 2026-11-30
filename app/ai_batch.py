"""Background AI investigations, run as batches on worker threads.

Targets:
  metadata     every field of a plugin that is missing one (vendor, type, categories,
               description, store link)
  links        plugins missing the official store link, KVR page or Equipboard page
  categories   plugins with no category
  types        plugins with no effect/synth type
  vendors      vendors with no website or status
  vendor       plugins with no vendor
  confirm_vendor  plugins whose vendor was only inferred, to be confirmed or corrected
  image        plugins without a picture: VEXT reads the store / KVR pages itself, the AI
               (when needed, or no AI at all) proposes picture URLs and pages, app/pictures.py
               downloads and checks them and keeps the good ones as suggestions

Each batch runs one Codex call per item, several at a time (the AI tab's "parallel
requests" setting, 5 by default). Results are saved as pending suggestions and never
applied on their own. The owner reviews them, or uses "Update all" on a target.

Several batches can run at once (up to MAX_BATCHES), for different targets or for
different plugins of one target. Each has its own Stop. A plugin already queued or
running in another batch of the same target is left out of a new one.

The UI polls status() for a live list. Jobs are also saved to metadata_jobs; after a
restart unfinished work is shown as Interrupted and resumes only on request. Suggestions
already saved are kept.
"""

import logging
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from app import ai_agents, codex_research, db, metadata_jobs

log = logging.getLogger("vext.ai_batch")

DEFAULT_CONCURRENCY = 5
MIN_CONCURRENCY = 1
MAX_CONCURRENCY = 8
MAX_BATCHES = 6          # running at once
KEEP_FINISHED = 12       # finished batches kept for the UI's row marks

TARGETS = ("metadata", "links", "categories", "types", "vendors", "vendor", "confirm_vendor", "image")

_PLUGIN_SELECT = ("SELECT p.id, p.name, p.format, p.vendor, p.host_path, p.store_url, p.kvr_url "
                  "FROM plugins p WHERE p.status = 'ok'")
_NO_SUGGESTION = "AND NOT EXISTS (SELECT 1 FROM enrichment_suggestions e WHERE e.plugin_id = p.id)"


def _no_suggestion_for(column: str) -> str:
    """Skips plugins whose pending suggestion already answers this one question."""
    return (f"AND NOT EXISTS (SELECT 1 FROM enrichment_suggestions e WHERE e.plugin_id = p.id "
            f"AND e.{column} IS NOT NULL AND e.{column} != '')")


# Each target's selection: what it is missing (_WHERE), minus what already has an answer waiting
# for review (_UNANSWERED), so a group run never repeats finished work. A run on explicit ids (a row's
# Investigate / Investigate again) skips only the first part: asking again replaces the waiting answer.
_ORDER = "ORDER BY p.normalized_name, p.format"
_WHERE = {
    "metadata": f"""{_PLUGIN_SELECT}
        AND (
              p.vendor IS NULL OR p.vendor = ''
           OR p.plugin_type IS NULL OR p.plugin_type = ''
           OR p.description_es IS NULL OR p.description_es = ''
           OR p.store_url IS NULL OR p.store_url = ''
           OR NOT EXISTS (SELECT 1 FROM plugin_categories pc WHERE pc.plugin_id = p.id)
        )""",
    "links": f"""{_PLUGIN_SELECT}
        AND ((COALESCE(p.store_url, '') = '' AND p.no_store = 0)
             OR (COALESCE(p.kvr_url, '') = '' AND p.no_kvr = 0)
             OR (COALESCE(p.equipboard_url, '') = '' AND p.no_equipboard = 0))""",
    "categories": f"""{_PLUGIN_SELECT}
        AND NOT EXISTS (SELECT 1 FROM plugin_categories pc WHERE pc.plugin_id = p.id)""",
    "types": f"""{_PLUGIN_SELECT}
        AND (p.plugin_type IS NULL OR p.plugin_type = '' OR p.plugin_type = 'unknown')""",
    "vendor": f"""{_PLUGIN_SELECT}
        AND (p.vendor IS NULL OR p.vendor = '')""",
    "confirm_vendor": f"""{_PLUGIN_SELECT}
        AND p.vendor_source = 'inferred'""",
    # Plugins without a picture: the picture is a file, so _missing_picture() filters the rows.
    "image": _PLUGIN_SELECT,
    # Vendor names come from the reference list AND from the plugins themselves: a vendor a scan
    # found may not have a reference row yet, and it still needs a website and status.
    "vendors": """SELECT n.name, n.name, 'vendor', NULL, NULL, NULL, NULL FROM (
            SELECT name FROM vendors
            UNION
            SELECT vendor FROM plugins WHERE vendor IS NOT NULL AND vendor != '' AND status = 'ok'
        ) n
        LEFT JOIN vendors v ON v.name = n.name
        WHERE (v.name IS NULL OR v.status IS NULL
               OR (COALESCE(v.url, '') = '' AND COALESCE(v.no_url, 0) = 0)
               OR (COALESCE(v.kvr_url, '') = '' AND COALESCE(v.no_kvr, 0) = 0)
               OR (COALESCE(v.equipboard_url, '') = '' AND COALESCE(v.no_equipboard, 0) = 0))""",
}
_UNANSWERED = {
    "metadata": _NO_SUGGESTION,
    "links": f"{_no_suggestion_for('store_url')} {_no_suggestion_for('kvr_url')} {_no_suggestion_for('equipboard_url')}",
    "categories": _no_suggestion_for("categories"),
    "types": _no_suggestion_for("plugin_type"),
    "vendor": _no_suggestion_for("vendor"),
    "confirm_vendor": _no_suggestion_for("vendor"),
    "image": "AND NOT EXISTS (SELECT 1 FROM picture_suggestions s WHERE s.plugin_id = p.id)",
    "vendors": "AND NOT EXISTS (SELECT 1 FROM vendor_suggestions s WHERE s.vendor = n.name)",
}
SELECTION_SQL = {
    t: f"{_WHERE[t]} {_UNANSWERED[t]} {'ORDER BY n.name' if t == 'vendors' else _ORDER}" for t in _WHERE
}
_SELECTION_ANY = {t: f"{_WHERE[t]} {'ORDER BY n.name' if t == 'vendors' else _ORDER}" for t in _WHERE}


def _missing_picture(items: list[dict]) -> list[dict]:
    from app import pictures
    index = pictures.picture_index()
    return [i for i in items if not pictures.has_picture(i["host_path"], index)]


def needing_items(conn, target: str, include_answered: bool = False) -> list[dict]:
    """Everything this target is still missing, whether or not it was tried before. Items with an
    answer waiting for review are left out unless `include_answered`."""
    if target not in TARGETS:
        raise ValueError(f"Unknown target: {target}")
    sql = (_SELECTION_ANY if include_answered else SELECTION_SQL)[target]
    rows = conn.execute(sql).fetchall()
    items = [
        {"id": r[0], "name": r[1], "format": r[2], "vendor": r[3], "host_path": r[4], "store_url": r[5],
         "kvr_url": r[6]}
        for r in rows
    ]
    return _missing_picture(items) if target == "image" else items


def _worth_retrying_picture(item: dict, search: dict | None, with_ai: bool) -> bool:
    """A plugin whose last picture search kept nothing is tried again by a group run when something
    changed that could help: a store or KVR page it didn't read yet, or an AI now that the last
    search ran without one."""
    if not search or search.get("found"):
        return False
    read = set(search.get("pages") or [])
    if any(u and u not in read for u in (item.get("store_url"), item.get("kvr_url"))):
        return True
    return with_ai and not search.get("ai_used")


MODES = ("new", "redo")
SKIP_FLAGGED = "flagged in the catalog"
SKIP_QUARANTINE = "in quarantine"
SKIP_OWN_EDIT = "your own edit"
SKIP_OWN_PICTURE = "a picture you chose"
SKIP_WAVES_VENDOR = "Waves plugins are always Waves Audio"
SKIP_DEFAULT_VENDOR = "vendor set by its format"
SKIP_BUSY = "already in progress"

# Redo: the plugin rows asked for, whatever they already hold (no _WHERE, no _UNANSWERED, no picture
# filter). Flagged ones are included here so they can be reported as skipped.
_REDO_PLUGINS = ("SELECT p.id, p.name, p.format, p.vendor, p.host_path, p.store_url, p.kvr_url, "
                 "p.status, p.vendor_source, p.plugin_type_source FROM plugins p "
                 "JOIN _redo_ids i ON i.id = p.id " + _ORDER)
_REDO_VENDORS = ("SELECT n.name, n.name, 'vendor', NULL, NULL, NULL, NULL, 'ok', NULL, NULL FROM ("
                 "SELECT name FROM vendors UNION "
                 "SELECT vendor FROM plugins WHERE vendor IS NOT NULL AND vendor != '' AND status = 'ok'"
                 ") n JOIN _redo_ids i ON i.id = n.name ORDER BY n.name")


def normalize_mode(mode: str | None) -> str:
    """'new' (the default; 'missing' is the same) or 'redo'."""
    mode = (mode or "new").lower()
    if mode == "missing":
        mode = "new"
    if mode not in MODES:
        raise ValueError(f"Unknown mode: {mode}")
    return mode


def _visible(conn, items: list[dict], target: str) -> list[dict]:
    """Drops plugins the lists don't show (AAX without Pro Tools), as the lists do."""
    if target == "vendors":
        return items
    shown = {row["id"] for row in db.catalog_plugins(conn)}
    return [i for i in items if i["id"] in shown]


def _owner_set_picture(conn, host_path: str) -> bool:
    from app import pictures
    info = pictures.picture_info(conn, host_path)
    return bool(info and info["owner_set"])


def _redo_rows(conn, target: str, ids: list) -> list[tuple]:
    """Rows for the asked ids through a temp table (a big selection never makes a giant IN list)."""
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _redo_ids (id PRIMARY KEY)")
    try:
        conn.execute("DELETE FROM _redo_ids")
        if target == "vendors":
            keys = {str(i) for i in ids}
        else:
            keys = set()
            for i in ids:
                try:
                    keys.add(int(i))
                except (TypeError, ValueError):
                    pass
        conn.executemany("INSERT OR IGNORE INTO _redo_ids(id) VALUES (?)", [(k,) for k in keys])
        return conn.execute(_REDO_VENDORS if target == "vendors" else _REDO_PLUGINS).fetchall()
    finally:
        conn.execute("DROP TABLE IF EXISTS _redo_ids")


def _redo_has_manual_value(target: str, row, item_id, manual_cats: set) -> bool:
    return {
        "vendor": row[8] == "manual", "confirm_vendor": row[8] == "manual",
        "types": row[9] == "manual", "categories": item_id in manual_cats,
        "metadata": row[8] == "manual" or row[9] == "manual" or item_id in manual_cats,
    }.get(target, False)


def _redo_skip_reason(conn, target: str, item: dict, row, quarantined: set[str], manual_cats: set, include_manual: bool) -> str | None:
    if target == "vendors":
        return None
    if row[7] != "ok":
        return SKIP_FLAGGED
    if item["host_path"].lower() in quarantined:
        return SKIP_QUARANTINE
    if target in ("vendor", "confirm_vendor") and item["format"] == "WAVES":
        return SKIP_WAVES_VENDOR
    if target in ("vendor", "confirm_vendor") and row[8] == "default":
        return SKIP_DEFAULT_VENDOR
    if not include_manual:
        if _redo_has_manual_value(target, row, item["id"], manual_cats):
            return SKIP_OWN_EDIT
        if target == "image" and _owner_set_picture(conn, item["host_path"]):
            return SKIP_OWN_PICTURE
    return None


def _plan_redo_items(conn, target: str, ids: list, include_manual: bool) -> tuple[list[dict], list[dict]]:
    rows = _redo_rows(conn, target, ids)
    items = _visible(conn, [{"id": r[0], "name": r[1], "format": r[2], "vendor": r[3], "host_path": r[4],
                             "store_url": r[5], "kvr_url": r[6]} for r in rows], target)
    meta = {r[0]: r for r in rows}
    quarantined = {p.lower() for p in db.quarantined_host_paths(conn)} if len(ids) > 1 and target != "vendors" else set()
    manual_cats = ({r[0] for r in conn.execute("SELECT DISTINCT plugin_id FROM plugin_categories WHERE source='manual'")}
                   if target in ("categories", "metadata") else set())
    kept, skipped = [], []
    for item in items:
        reason = _redo_skip_reason(conn, target, item, meta[item["id"]], quarantined, manual_cats, include_manual)
        if reason:
            skipped.append({"id": item["id"], "name": item["name"], "reason": reason})
        else:
            kept.append(item)
    return kept, skipped


def plan_items(conn, target: str, ids: list | None = None, with_ai: bool = True, mode: str = "new",
               include_manual: bool = False) -> tuple[list[dict], list[dict]]:
    """(items to investigate, skipped). Skipped is [{"id", "name", "reason"}] for rows that were asked
    for in redo mode and are left out; rows hidden from the lists are dropped without a mention.

    mode "new": what the target still needs and hasn't been tried yet; with `ids`, exactly those
    still missing, tried before or not. mode "redo" (needs `ids`): those items whatever they already
    hold, except flagged plugins, plugins in quarantine (when several are asked for), the Waves and
    format-default vendors for the vendor targets, and values the owner entered themselves (unless
    `include_manual`)."""
    mode = normalize_mode(mode)
    if mode == "redo":
        if not ids:
            raise ValueError("Investigating again needs the items to investigate.")
        if target not in TARGETS:
            raise ValueError(f"Unknown target: {target}")
        return _plan_redo_items(conn, target, ids, include_manual)
    if ids is not None:
        wanted = {str(i) for i in ids}
        items = [i for i in needing_items(conn, target, include_answered=True) if str(i["id"]) in wanted]
        return _visible(conn, items, target), []
    tried = db.attempts_for(conn, target)
    items = needing_items(conn, target)
    if target == "image":
        from app import pictures
        searches = pictures.last_search(conn)
        items = [i for i in items if str(i["id"]) not in tried
                 or _worth_retrying_picture(i, searches.get(i["id"]), with_ai)]
    else:
        items = [i for i in items if str(i["id"]) not in tried]
    return _visible(conn, items, target), []


def selected_items(conn, target: str, ids: list | None = None, with_ai: bool = True, mode: str = "new",
                   include_manual: bool = False) -> list[dict]:
    """What plan_items selects, without the skipped list."""
    return plan_items(conn, target, ids, with_ai, mode, include_manual)[0]


def clamp_concurrency(value) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = DEFAULT_CONCURRENCY
    return max(MIN_CONCURRENCY, min(MAX_CONCURRENCY, n))


class _Batch:
    def __init__(self, batch_id: str, target: str):
        self.id = batch_id
        self.lock = threading.Lock()
        self.running = True
        self.stop_requested = threading.Event()
        self.scope = ai_agents.CancelScope()
        self.target = target
        self.items: dict = {}
        self.order: list = []
        self.concurrency = DEFAULT_CONCURRENCY
        self.started_at: str | None = None
        self.agent: str | None = None
        self.ask_ai: bool | None = None
        self.finished_at: str | None = None
        self.mode = "new"
        self.section: str | None = None
        self.include_manual = False
        self.skipped: dict = {"count": 0, "reasons": {}}
        self.writer: metadata_jobs.JobWriter | None = None


_batches: dict[str, _Batch] = {}   # in start order
_registry_lock = threading.Lock()
_counter = 0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _items_of(batch: _Batch) -> list[dict]:
    with batch.lock:
        return [dict(batch.items[k]) for k in batch.order]


def _set(batch: _Batch, key, **changes) -> None:
    with batch.lock:
        batch.items[key].update(changes)
    if batch.writer is not None:
        batch.writer.maybe(lambda: _items_of(batch))   # saved at most every 2 s; never raises


def _summary_for_plugin(result: dict) -> dict:
    return {
        "vendor": result.get("vendor"),
        "secondary_vendors": result.get("secondary_vendors") or [],
        "plugin_type": result.get("plugin_type"),
        "categories": result.get("categories") or [],
        "store_url": result.get("store_url"),
        "kvr_url": result.get("kvr_url"),
        "equipboard_url": result.get("equipboard_url"),
        "confidence": result.get("confidence"),
        "notes": result.get("notes"),
    }


_CLEAR_COLUMNS = {
    "vendor": ("vendor", "vendor_url", "vendor_status", "vendor_status_note"),
    "confirm_vendor": ("vendor", "vendor_url", "vendor_status", "vendor_status_note"),
    "types": ("plugin_type",),
    "categories": ("categories",),
    "links": ("store_url", "kvr_url", "equipboard_url"),
    "metadata": ("vendor", "vendor_url", "vendor_status", "vendor_status_note", "plugin_type", "categories",
                 "description_es", "store_url", "kvr_url", "equipboard_url"),
}


def _clear_old_answer(conn, target: str, plugin_id) -> None:
    """Redo: forget the target's waiting answer and its attempt, so the new answer replaces the old
    one instead of merging with it (upsert_enrichment_suggestion keeps a field the new answer leaves
    empty)."""
    columns = _CLEAR_COLUMNS.get(target)
    if columns:
        sets = ", ".join(f"{c} = ''" if c == "categories" else f"{c} = NULL" for c in columns)
        if target in ("links", "metadata"):
            sets += ", links_checked = 0"
        conn.execute(f"UPDATE enrichment_suggestions SET {sets} WHERE plugin_id = ?", (plugin_id,))
    conn.execute("DELETE FROM investigation_attempts WHERE target = ? AND item_key = ?", (target, str(plugin_id)))


def _research_one(batch: _Batch, db_path: str, target: str, item: dict, cfg, template: str | None) -> None:
    """One item. Whatever happens, it ends in a final state (a plugin a scan removed meanwhile, or
    any unexpected error, must not leave it 'running')."""
    key = item["id"]
    try:
        _research_body(batch, db_path, target, item, cfg, template)
    except sqlite3.Error as exc:
        message = f"The answer couldn't be saved: {exc}"
        try:
            if target != "vendors":
                with db.connect(db_path) as conn:
                    if conn.execute("SELECT 1 FROM plugins WHERE id = ?", (key,)).fetchone() is None:
                        message = "The plugin left the catalog meanwhile (a scan removed it)."
        except sqlite3.Error:
            pass
        _set(batch, key, state="failed", error=message)
    except Exception as exc:  # noqa: BLE001
        log.exception("Investigation of %s failed", key)
        _set(batch, key, state="failed", error=str(exc) or exc.__class__.__name__)


def _research_body(batch: _Batch, db_path: str, target: str, item: dict, cfg, template: str | None) -> None:
    key = item["id"]
    ai_agents.use_scope(batch.scope)
    if batch.stop_requested.is_set():
        _set(batch, key, state="skipped")
        return
    _set(batch, key, state="running")
    redo = batch.mode == "redo"
    try:
        if target == "vendors":
            result = codex_research.run_vendor_research(item["name"], None, None, cfg)
            with db.connect(db_path) as conn:
                db.upsert_vendor_suggestion(conn, item["name"], result)
                if redo:
                    _clear_old_answer(conn, target, key)
                db.record_attempt(conn, target, key)
            _set(batch, key, state="done", summary={"url": result.get("url"), "status": result.get("status"),
                                                    "confidence": result.get("confidence")})
            return
        if target == "image":
            from app import pictures
            try:
                summary = pictures.investigate(db_path, item, cfg, batch.ask_ai)
            except (OSError, sqlite3.Error) as exc:
                _set(batch, key, state="failed", error=f"The pictures couldn't be stored: {exc}")
                return
            _set(batch, key, state="done", summary=summary)
            return
        if target in codex_research._FOCUSED:
            result = codex_research.run_focused(
                target, item["name"], item["format"], item["vendor"], item["host_path"], item["store_url"], cfg)
        else:
            result = codex_research.run_research(
                item["name"], item["format"], item["vendor"], item["host_path"],
                cfg=cfg, template=template if target == "metadata" else None,
                store_url=item["store_url"], focus=codex_research.FOCUS.get(target),
            )
    except codex_research.ResearchCancelled:
        _set(batch, key, state="skipped")
        return
    except codex_research.ResearchError as exc:
        _set(batch, key, state="failed", error=str(exc))
        return
    if target == "links":
        result["links_checked"] = 1   # an empty link in this answer means "looked, none found"
    with db.connect(db_path) as conn:
        if redo:
            _clear_old_answer(conn, target, key)
        db.upsert_enrichment_suggestion(conn, key, result)
        db.record_attempt(conn, target, key)
    _set(batch, key, state="done", summary=_summary_for_plugin(result))


def _run(batch: _Batch, db_path: str, target: str, items: list[dict], cfg, template: str | None,
         concurrency: int) -> None:
    try:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            for item in items:
                pool.submit(_research_one, batch, db_path, target, item, cfg, template)
    finally:
        with batch.lock:
            batch.finished_at = _now()
        if batch.writer is not None:
            batch.writer.finish(_items_of(batch), "stopped" if batch.stop_requested.is_set() else "done",
                                batch.finished_at)
        with batch.lock:
            batch.running = False


def _claimed(target: str) -> set[str]:
    """Items of this target that a running batch has queued or is researching."""
    claimed = set()
    for batch in _batches.values():
        if batch.running and batch.target == target:
            with batch.lock:
                claimed.update(str(k) for k, it in batch.items.items() if it["state"] in ("queued", "running"))
    return claimed


def _forget_old(target: str) -> None:
    """A new batch replaces the finished ones of its target; only the latest finished ones are kept."""
    for bid in [b for b, x in _batches.items() if not x.running and x.target == target]:
        del _batches[bid]
    finished = [b for b, x in _batches.items() if not x.running]
    for bid in finished[:-KEEP_FINISHED]:
        del _batches[bid]


class StartResult(tuple):
    """(batch id, how many items were queued), which also carries `.skipped`:
    {"count": n, "reasons": {reason: how many}, "items": [{"id", "name", "reason"}]}."""

    def __new__(cls, batch_id: str, queued: int, skipped: dict):
        obj = super().__new__(cls, (batch_id, queued))
        obj.skipped = skipped
        return obj


def _skip_summary(skipped: list[dict]) -> dict:
    reasons: dict = {}
    for s in skipped:
        reasons[s["reason"]] = reasons.get(s["reason"], 0) + 1
    return {"count": len(skipped), "reasons": reasons, "items": skipped}


def start(db_path: str, target: str, cfg, template: str | None, concurrency, limit: int | None = None,
          ids: list | None = None, ask_ai: bool | None = None, mode: str = "new",
          include_manual: bool = False, section: str | None = None) -> StartResult:
    """Starts a batch for one target. Returns (batch id, how many items were queued), with the
    skipped rows as `.skipped`. `cfg` may be None for "image" only (no AI: VEXT reads the store and
    KVR pages itself); `ask_ai` is passed to pictures.investigate. `mode="redo"` (needs `ids`)
    investigates items that already have a value (see plan_items); `include_manual` also takes the
    owner's own values; `section` is only recorded. Raises RuntimeError if too many batches are
    running or nothing is left to investigate."""
    global _counter
    mode = normalize_mode(mode)
    if cfg is None and target != "image":
        raise ValueError("This investigation needs an AI agent.")
    with db.connect(db_path) as conn:
        items, skipped = plan_items(conn, target, ids, cfg is not None, mode, include_manual)
    concurrency = clamp_concurrency(concurrency)
    with _registry_lock:
        if sum(1 for b in _batches.values() if b.running) >= MAX_BATCHES:
            raise RuntimeError(f"{MAX_BATCHES} investigations are already running. Wait for one to finish or stop one.")
        busy = _claimed(target)
        fresh = [i for i in items if str(i["id"]) not in busy]
        skipped += [{"id": i["id"], "name": i["name"], "reason": SKIP_BUSY}
                    for i in items if str(i["id"]) in busy] if mode == "redo" else []
        if limit:
            fresh = fresh[:limit]
        if not fresh:
            if mode == "redo" and skipped:
                why = "; ".join(f"{n} {r}" for r, n in _skip_summary(skipped)["reasons"].items())
                raise RuntimeError(f"Nothing to investigate again. Skipped: {why}.")
            raise RuntimeError("Those are already being investigated." if items
                               else "Nothing is missing for this investigation.")
        _forget_old(target)
        _counter = max(_counter, metadata_jobs.next_counter(db_path, "b")) + 1
        batch = _Batch(f"b{_counter}", target)
        codex_research.begin_batch()
        batch.concurrency = concurrency
        batch.started_at = _now()
        batch.agent = cfg.agent if cfg is not None else None
        batch.ask_ai = ask_ai
        batch.mode = mode
        batch.section = section
        batch.include_manual = bool(include_manual)
        batch.skipped = _skip_summary(skipped)
        batch.items = {
            i["id"]: {"id": i["id"], "name": i["name"], "format": i["format"], "state": "queued",
                      "error": None, "summary": None}
            for i in fresh
        }
        batch.order = [i["id"] for i in fresh]
        batch.writer = metadata_jobs.JobWriter(db_path, batch.id)
        _batches[batch.id] = batch
    batch.writer.start(
        "ai", "reinvestigate" if mode == "redo" else "investigate", section, target, batch.agent,
        {"mode": mode, "include_manual": batch.include_manual, "ask_ai": ask_ai, "limit": limit,
         "concurrency": concurrency}, _items_of(batch), batch.started_at)
    threading.Thread(
        target=_run, args=(batch, db_path, target, fresh, cfg, template, concurrency), daemon=True,
    ).start()
    return StartResult(batch.id, len(fresh), batch.skipped)


def stop(batch_id: str | None = None) -> None:
    """Stops one batch (or every running one): items not yet started are skipped, calls in flight
    are cancelled."""
    with _registry_lock:
        targets = [b for b in _batches.values() if b.running and (batch_id is None or b.id == batch_id)]
    for batch in targets:
        batch.stop_requested.set()
        ai_agents.cancel_scope(batch.scope)


def _snapshot(batch: _Batch) -> dict:
    with batch.lock:
        items = [dict(batch.items[k]) for k in batch.order]
    counts = {"queued": 0, "running": 0, "done": 0, "failed": 0, "skipped": 0}
    for it in items:
        counts[it["state"]] = counts.get(it["state"], 0) + 1
    return {
        "id": batch.id,
        "running": batch.running,
        "target": batch.target,
        "mode": batch.mode,
        "section": batch.section,
        "include_manual": batch.include_manual,
        "skipped": {"count": batch.skipped["count"], "reasons": batch.skipped["reasons"]},
        "agent": batch.agent,
        "stop_requested": batch.stop_requested.is_set(),
        "concurrency": batch.concurrency,
        "total": len(items),
        "counts": counts,
        "started_at": batch.started_at,
        "finished_at": batch.finished_at,
        "items": items,
    }


def status() -> dict:
    """Every batch, oldest first: the running ones and the latest finished of each target."""
    with _registry_lock:
        batches = [_snapshot(b) for b in _batches.values()]
    return {"running": any(b["running"] for b in batches), "max_batches": MAX_BATCHES, "batches": batches}
