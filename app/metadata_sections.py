"""Actions > Metadata: the five sections, their filters, scopes and eligibility rules.

Single source of truth (docs/METADATA_SECTIONS_SPEC.md, sections 3, 4 and 5.1) for:
  - which plugins each section's filter chips list (`row_flags`, `list_rows`, `summary`),
  - the search every list shares (`matches`),
  - which ids a scope means (`resolve`),
  - which of them a verb can run on, and why the others are left out (`plan`, `eligibility`).

Pure functions over a sqlite connection: nothing here writes, starts a job or touches the network.
The endpoints are in app/metadata_api.py; app/review.py's `_is_member` uses the same membership
helpers (`vendor_missing`, ...) so the Dashboard's health counts agree with the chips.
"""

import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from functools import cached_property

from app import ai_batch, db, metadata_jobs, pictures, plugin_host
from app.hosting import waves

FROM_FILE_LABEL = "From the file"


SECTIONS = ("vendor", "vendors", "type", "categories", "links", "pictures")   # "vendors" = the Vendors view
PLUGIN_SECTIONS = ("vendor", "type", "categories", "links", "pictures")

# Filter keys in chip order (the first entry of each tuple is where the list starts when nothing else is chosen).
FILTERS = {
    "vendor": ("missing", "ambiguous", "inferred", "waiting", "fl_differs", "nothing_found", "manual", "all"),
    "vendors": ("incomplete", "waiting", "nothing_found", "closed", "all"),
    "type": ("missing", "inferred", "conflicting", "fl_knows", "waiting", "nothing_found", "manual", "all"),
    "categories": ("missing", "inferred", "nonstandard", "waiting", "nothing_found", "manual", "all"),
    "links": ("missing", "none_marked", "waiting", "nothing_found", "vendor_closed", "complete", "all"),
    "pictures": ("missing", "carried_over", "duplicate", "waiting", "failed", "cant_open", "nothing_found",
                 "manual", "all"),
}
# The filter a section opens on: the first of these whose count is above 0, else "all".
DEFAULT_ORDER = {
    "vendor": ("missing", "ambiguous", "inferred", "waiting", "fl_differs"),
    "vendors": ("waiting", "incomplete"),
    "type": ("missing", "conflicting", "waiting", "inferred"),
    "categories": ("missing", "waiting", "inferred"),
    "links": ("missing", "waiting"),
    "pictures": ("carried_over", "missing", "waiting"),
}
# What needs the owner's attention: disjoint by definition, so a plugin is never counted twice.
ATTENTION = {
    "vendor": ("missing", "ambiguous", "inferred"),
    "type": ("missing", "conflicting"),
    "categories": ("missing",),
    "links": ("missing",),
    "pictures": ("missing", "carried_over"),
    "vendors": ("incomplete",),
}
VERBS = {
    "vendor": ("rescan", "reanalyze", "reinvestigate", "investigate"),
    "type": ("rescan", "reanalyze", "reinvestigate", "investigate"),
    "categories": ("rescan", "reanalyze", "reinvestigate", "investigate"),
    "links": ("reinvestigate", "investigate"),
    "pictures": ("reanalyze", "reinvestigate", "investigate", "recapture"),
    "vendors": ("reinvestigate", "investigate"),
}
# The ai_batch target(s) behind each section.
AI_TARGETS = {"vendor": ("vendor", "confirm_vendor"), "type": ("types",), "categories": ("categories",),
              "links": ("links",), "pictures": ("image",), "vendors": ("vendors",)}
SORTS = ("name", "vendor", "format", "investigated", "waiting")

LINK_FIELDS = ("store_url", "kvr_url", "equipboard_url")
NONE_FLAG = {"store_url": "no_store", "kvr_url": "no_kvr", "equipboard_url": "no_equipboard"}
LINK_SUBS = {"any": LINK_FIELDS, "store": ("store_url",), "kvr": ("kvr_url",), "equipboard": ("equipboard_url",)}
PICTURE_SOURCES = ("any", "captured", "snapshot", "web", "owner", "layout", "carried")

SKIP_QUARANTINE = ai_batch.SKIP_QUARANTINE
SKIP_FLAGGED = ai_batch.SKIP_FLAGGED
SKIP_BUSY = ai_batch.SKIP_BUSY
SKIP_GONE = "no longer in the catalog"
SKIP_OWN_PICTURE = ai_batch.SKIP_OWN_PICTURE
SKIP_CANT_OPEN = "can't open here"
SKIP_FILE_MISSING = "plugin file missing"
SKIP_ANSWER_WAITING = "an answer is already waiting"
SKIP_TRIED = "already investigated"

VENDOR_BADGES = {
    "moduleinfo": ("file", FROM_FILE_LABEL), "binary": ("file", FROM_FILE_LABEL),
    "vst3_factory": ("file", FROM_FILE_LABEL),
    "installer": ("installer", "From the installer"), "default": ("format", "Set by format"),
    "inferred": ("inferred", "Inferred"), "manual": ("manual", "Your edit"),
}
TYPE_BADGES = {
    "moduleinfo": ("file", FROM_FILE_LABEL), "vst3_factory": ("file", FROM_FILE_LABEL), "fl_folder": ("fl_folder", "From FL's folder"),
    "root_default": ("folder_default", "Folder default"), "categories": ("categories", "From its categories"),
    "manual": ("manual", "Your choice"),
}


# ---------- small shared definitions (also used by app/review.py) ----------

def blank(value) -> bool:
    return value is None or value == ""


def _get(row, key, default=None):
    try:
        value = row[key]
    except (KeyError, IndexError):
        return default
    return default if value is None else value


def vendor_missing(r) -> bool:
    """No vendor and no note about why: the plain "Missing" filter (ambiguous rows have their own)."""
    return blank(r["vendor"]) and blank(r["vendor_note"])


def vendor_ambiguous(r) -> bool:
    return blank(r["vendor"]) and not blank(r["vendor_note"])


def vendor_inferred(r) -> bool:
    return not blank(r["vendor"]) and r["vendor_source"] == "inferred"


def type_missing(r) -> bool:
    return blank(r["plugin_type"]) or r["plugin_type"] == "unknown"


def links_missing(r, fields=LINK_FIELDS) -> bool:
    return any(blank(r[f]) and not r[NONE_FLAG[f]] for f in fields)


def matches(row, q: str) -> bool:
    """The search of every list, the same rule as the page's `reviewVisibleRows`: a case-insensitive
    substring of "<name> <vendor> <path>". An empty search matches everything."""
    q = (q or "").strip().lower()
    if not q:
        return True
    text = f"{_get(row, 'name', '')} {_get(row, 'vendor', '') or ''} {_get(row, 'host_path', '')}"
    return q in text.lower()


def layout_key(r):
    """Waves: the Mono / Stereo / Mono-Stereo versions of one plugin of one bundle share a window
    (same bundle path, same name without the layout suffix). None for every other plugin."""
    if r["format"] != "WAVES":
        return None
    path = r["host_path"] or ""
    return (waves.bundle_path(path).lower(), waves._split(waves.plugin_name(path))[0].lower())


# ---------- host_issue without repeating the Waves shell search for every row ----------

_find_shell_lock = threading.Lock()


@contextmanager
def _memo_find_shell(cache: dict):
    """waves.find_shell and waves.candidate_shells glob several folders; host_issue calls them for every
    Waves row. Within this block each is answered once per (function, major version, Waves folder)."""
    originals = {name: getattr(waves, name) for name in ("find_shell", "candidate_shells")}

    def memoize(name, original):
        def memo(host_path):
            key = (name, waves.bundle_version(host_path),
                   os.path.dirname(os.path.dirname(waves.bundle_path(host_path).rstrip("\\/"))))
            if key not in cache:
                cache[key] = original(host_path)
            return cache[key]
        return memo

    with _find_shell_lock:
        for name, original in originals.items():
            setattr(waves, name, memoize(name, original))
        try:
            yield
        finally:
            for name, original in originals.items():
                setattr(waves, name, original)


# ---------- the context: everything a section needs, each part read once and only when asked ----------

class Ctx:
    """Rows and side tables for one section. Parts load on first use, so a count over `missing`
    never reads what `cant_open` needs."""

    def __init__(self, conn, section: str, rows=None, want=None, sub=None):
        if section not in SECTIONS:
            raise ValueError(f"Unknown section: {section}")
        self.conn = conn
        self.section = section
        self.want = None if want is None else set(want)     # filter keys to compute (None = all)
        self.sub = dict(sub or {})
        self.link_fields = LINK_SUBS.get((self.sub.get("link") or "any"), LINK_FIELDS)
        conn.row_factory = sqlite3.Row
        self._rows = rows

    def wants(self, key: str) -> bool:
        return self.want is None or key in self.want

    @cached_property
    def rows(self):
        return list(self._rows) if self._rows is not None else db.catalog_plugins(self.conn)

    @cached_property
    def by_id(self):
        return {r["id"]: r for r in self.rows}

    @cached_property
    def sugs(self):
        return {r["plugin_id"]: r for r in self.conn.execute("SELECT * FROM enrichment_suggestions")}

    @cached_property
    def cats(self):
        return db.category_tags_by_plugin(self.conn)

    def attempts(self, target: str) -> dict:
        cache = self.__dict__.setdefault("_attempts", {})
        if target not in cache:
            cache[target] = db.attempts_for(self.conn, target)
        return cache[target]

    @cached_property
    def quarantined(self):
        return db.quarantined_host_paths(self.conn)

    @cached_property
    def shared_counts(self):
        return db.size_shared_counts(self.rows)

    # pictures
    @cached_property
    def index(self):
        return pictures.picture_index()

    @cached_property
    def meta_rows(self):
        out = {}
        for r in self.conn.execute("SELECT key, source, url, page_url, mtime, provenance, copied_from, owner_set, sha1 "
                                   "FROM picture_meta"):
            out[r[0]] = {"source": r[1], "url": r[2], "page_url": r[3], "mtime": r[4], "provenance": r[5] or "own",
                         "copied_from": r[6], "owner_set": int(r[7] or 0), "sha1": r[8]}
        return out

    @cached_property
    def psugs(self):
        return pictures.list_suggestions(self.conn)

    @cached_property
    def searches(self):
        return pictures.last_search(self.conn)

    @cached_property
    def captures(self):
        return plugin_host.picture_results()

    @cached_property
    def shell_names(self):
        return plugin_host._shell_names_cache()

    @cached_property
    def history_counts(self):
        try:
            return dict(self.conn.execute("SELECT key, COUNT(*) FROM picture_history GROUP BY key").fetchall())
        except sqlite3.Error:
            return {}

    @cached_property
    def key_rows(self):
        return {pictures._key(r["host_path"]): r for r in self.rows}

    @cached_property
    def layout_groups(self):
        groups: dict = {}
        for r in self.rows:
            k = layout_key(r)
            if k is not None:
                groups.setdefault(k, []).append(r["id"])
        return groups

    def picture_file(self, r):
        """(picture key, file mtime or None)."""
        key = pictures._key(r["host_path"])
        return key, self.index.get(key + ".png")

    def meta_of(self, r):
        """The picture's record as the lists see it, or None without a picture. A picture with no
        record, or replaced since (its file is newer than the record), counts as one the owner made
        (pictures._meta). `current` says whether a record matched; `sha1` is only known then."""
        cache = self.__dict__.setdefault("_metas", {})
        if r["id"] in cache:
            return cache[r["id"]]
        key, mtime = self.picture_file(r)
        out = None
        if mtime is not None:
            rec = self.meta_rows.get(key)
            if rec and rec["mtime"] is not None and abs(rec["mtime"] - mtime) < 1:
                out = {**rec, "current": True, "key": key, "stamp": int(mtime)}
            else:
                out = {"source": "capture", "url": None, "page_url": None, "provenance": "own", "copied_from": None,
                       "owner_set": 1, "sha1": None, "current": False, "key": key, "stamp": int(mtime), "mtime": None}
        cache[r["id"]] = out
        return out

    def issue_of(self, r):
        """plugin_host.host_issue, memoized per row (a Waves find_shell is shared by version)."""
        cache = self.__dict__.setdefault("_issues", {})
        if r["id"] not in cache:
            shells = self.__dict__.setdefault("_shell_cache", {})
            with _memo_find_shell(shells):
                cache[r["id"]] = plugin_host.host_issue(r, self.quarantined, self.shell_names)
        return cache[r["id"]]

    @cached_property
    def sha_groups(self):
        groups: dict = {}
        for r in self.rows:
            meta = self.meta_of(r)
            if meta and meta["current"] and meta["sha1"]:
                groups.setdefault(meta["sha1"], []).append(r)
        return groups

    @cached_property
    def hashing_pending(self):
        """True while a picture with a current record has no hash yet (the hash job has not finished)."""
        for r in self.rows:
            meta = self.meta_of(r)
            if meta and not meta["sha1"]:
                return True
        return False

    # vendors view
    @cached_property
    def vendor_rows(self):
        return build_vendor_rows(self.conn)


def context(conn, section: str, rows=None, want=None, sub=None) -> Ctx:
    return Ctx(conn, section, rows, want, sub)


# ---------- the vendors view ----------

def build_vendor_rows(conn) -> list:
    """One entry per vendor name, as ai_batch._WHERE['vendors'] sees them: the reference list plus the
    vendors of ok plugins."""
    conn.row_factory = sqlite3.Row
    known = {r["name"]: dict(r) for r in conn.execute("SELECT * FROM vendors")}
    counts = dict(conn.execute(
        "SELECT vendor, COUNT(*) FROM plugins WHERE vendor IS NOT NULL AND vendor != '' GROUP BY vendor").fetchall())
    names = {r[0] for r in conn.execute(
        "SELECT name FROM vendors UNION SELECT vendor FROM plugins WHERE vendor IS NOT NULL AND vendor != '' "
        "AND status = 'ok'")}
    incomplete = {i["id"] for i in ai_batch.needing_items(conn, "vendors", include_answered=True)}
    pending = {p["vendor"]: p for p in db.list_vendor_suggestions(conn)}
    tried = db.attempts_for(conn, "vendors")
    out = []
    for name in sorted(names, key=lambda n: (n.lower(), n)):
        info = known.get(name) or {}
        sug = pending.get(name)
        if sug is not None:
            sug = dict(sug)
            sug["plugins"] = counts.get(name, 0)
            sug["current"] = {k: info.get(k) for k in ("url", "status", "kvr_url", "equipboard_url", "no_url", "no_kvr",
                                                       "no_equipboard")}
        out.append({
            "id": name, "name": name, "vendor": name, "host_path": "", "plugins": counts.get(name, 0),
            "url": info.get("url"), "status": info.get("status"), "status_note": info.get("status_note"),
            "kvr_url": info.get("kvr_url"), "equipboard_url": info.get("equipboard_url"),
            "no_url": info.get("no_url", 0), "no_kvr": info.get("no_kvr", 0),
            "no_equipboard": info.get("no_equipboard", 0), "source": info.get("source"),
            "investigated_at": tried.get(name), "suggestion": sug,
            "_incomplete": name in incomplete,
        })
    return out


def _vendor_view_flags(_ctx, v) -> set:
    flags = set()
    waiting = v["suggestion"] is not None
    if v["_incomplete"]:
        flags.add("incomplete")
    if waiting:
        flags.add("waiting")
    if v["_incomplete"] and v["investigated_at"] and not waiting:
        flags.add("nothing_found")
    if v["status"] in ("deprecated", "down"):
        flags.add("closed")
    return flags


# ---------- flags: the filter keys a row matches ----------

def _norm_vendor(value) -> str:
    from app import fl_database
    return fl_database._norm_vendor(value)


def _canonical(value):
    from app import vendors_catalog
    return vendors_catalog.canonicalize(value)


def _add_vendor_attempt_flag(ctx, r, f, waiting, missing, ambiguous, inferred):
    if not waiting:
        key = str(r["id"])
        if ((missing or ambiguous) and key in ctx.attempts("vendor")
                or inferred and key in ctx.attempts("confirm_vendor")):
            f.add("nothing_found")


def _vendor_flags(ctx, r) -> set:
    f = set()
    vendor, src = r["vendor"], r["vendor_source"]
    e = ctx.sugs.get(r["id"])
    missing, ambiguous, inferred = vendor_missing(r), vendor_ambiguous(r), vendor_inferred(r)
    if missing:
        f.add("missing")
    if ambiguous:
        f.add("ambiguous")
    if inferred:
        f.add("inferred")
    waiting = bool(e and not blank(e["vendor"])
                   and not (src == "manual" and (e["vendor"] or "").lower() == (vendor or "").lower()))
    if waiting:
        f.add("waiting")
    if (r["format"] != "WAVES" and not blank(_get(r, "fl_vendor")) and not blank(vendor)
            and _norm_vendor(_canonical(r["fl_vendor"])) != _norm_vendor(vendor)):
        f.add("fl_differs")
    _add_vendor_attempt_flag(ctx, r, f, waiting, missing, ambiguous, inferred)
    if src == "manual":
        f.add("manual")
    return f


def _add_known_type_flags(r, src, fl_type, ptype, tags, f):
    if src != "manual" and _get(r, "plugin_type_basis") in ("root_default", "categories"):
        f.add("inferred")
    instrument = any(slug.startswith("instrument") for _n, slug, _s in tags)
    if ((not blank(fl_type) and fl_type != ptype)
            or (ptype == "synth" and tags and not instrument)
            or (ptype == "effect" and instrument)):
        f.add("conflicting")


def _type_flags(ctx, r) -> set:
    f = set()
    ptype, src = r["plugin_type"], r["plugin_type_source"]
    e = ctx.sugs.get(r["id"])
    missing = type_missing(r)
    tags = ctx.cats.get(r["id"], [])
    fl_type = _get(r, "fl_type")
    if missing:
        f.add("missing")
        if not blank(fl_type):
            f.add("fl_knows")
    else:
        _add_known_type_flags(r, src, fl_type, ptype, tags, f)
    waiting = bool(e and not blank(e["plugin_type"]) and e["plugin_type"] != (ptype or ""))
    if waiting:
        f.add("waiting")
    if missing and not waiting and str(r["id"]) in ctx.attempts("types"):
        f.add("nothing_found")
    if src == "manual":
        f.add("manual")
    return f


def _categories_flags(ctx, r) -> set:
    f = set()
    tags = ctx.cats.get(r["id"], [])
    e = ctx.sugs.get(r["id"])
    if not tags:
        f.add("missing")
    elif not any(src in ("moduleinfo", "curated", "manual") for _n, _s, src in tags):
        f.add("inferred")
    if any(slug.startswith("custom:") for _n, slug, _s in tags):
        f.add("nonstandard")
    waiting = bool(e and not blank(e["categories"]))
    if waiting:
        f.add("waiting")
    if not tags and not waiting and str(r["id"]) in ctx.attempts("categories"):
        f.add("nothing_found")
    if any(src == "manual" for _n, _s, src in tags):
        f.add("manual")
    return f


def link_suggestion(ctx, r):
    from app import review
    e = ctx.sugs.get(r["id"])
    return review._suggestion("links", e, r) if e is not None else None


def _links_flags(ctx, r) -> set:
    f = set()
    fields = ctx.link_fields
    missing = links_missing(r, fields)
    if missing:
        f.add("missing")
    if any(r[NONE_FLAG[x]] for x in fields):
        f.add("none_marked")
    if all(not blank(r[x]) or r[NONE_FLAG[x]] for x in fields):
        f.add("complete")
    waiting = link_suggestion(ctx, r) is not None
    if waiting:
        f.add("waiting")
    if missing and not waiting and str(r["id"]) in ctx.attempts("links"):
        f.add("nothing_found")
    if (_get(r, "vendor_status") in ("deprecated", "down")
            and ((blank(r["kvr_url"]) and not r["no_kvr"]) or (blank(r["equipboard_url"]) and not r["no_equipboard"]))):
        f.add("vendor_closed")
    return f


def _add_picture_meta_flags(ctx, r, meta, f):
    if meta["current"] and meta["provenance"] == "bundle":
        f.add("carried_over")
    if meta["owner_set"]:
        f.add("manual")
    if ctx.wants("duplicate") and meta["current"] and meta["sha1"] and meta["provenance"] != "layout":
        mine = layout_key(r)
        for other in ctx.sha_groups.get(meta["sha1"], []):
            if other["id"] == r["id"]:
                continue
            if mine is not None and layout_key(other) == mine:
                continue
            f.add("duplicate")
            break


def _pictures_flags(ctx, r) -> set:
    f = set()
    meta = ctx.meta_of(r)
    if meta is None:
        f.add("missing")
    else:
        _add_picture_meta_flags(ctx, r, meta, f)
    if r["id"] in ctx.psugs:
        f.add("waiting")
    if ctx.wants("failed"):
        result = plugin_host.picture_capture_result(r["host_path"], ctx.captures)
        if result is not None and not result["ok"]:
            f.add("failed")
    if ctx.wants("cant_open") and ctx.issue_of(r) is not None:
        f.add("cant_open")
    if ctx.wants("nothing_found"):
        search = ctx.searches.get(r["id"])
        if search is not None and not search["found"] and r["id"] not in ctx.psugs:
            f.add("nothing_found")
    return f


_FLAGGERS = {"vendor": _vendor_flags, "type": _type_flags, "categories": _categories_flags, "links": _links_flags,
             "pictures": _pictures_flags}


def row_flags(ctx: Ctx, row) -> set:
    """The filter keys this row matches (never "all": every row is in it). With `ctx.want`, only those
    that are cheap to compute for the keys asked for are guaranteed."""
    if ctx.section == "vendors":
        return _vendor_view_flags(ctx, row)
    return _FLAGGERS[ctx.section](ctx, row)


def _source_ok(ctx, r, source: str) -> bool:
    """The Pictures `Source` select."""
    if not source or source == "any":
        return True
    meta = ctx.meta_of(r)
    if meta is None:
        return False
    src, prov = meta["source"], meta["provenance"]
    if source == "captured":
        return src in ("capture", "auto-capture") and prov == "own"
    if source == "snapshot":
        return src == "vst3-snapshot"
    if source == "web":
        return src in ("web", "link")
    if source == "owner":
        return bool(meta["owner_set"])
    if source == "layout":
        return prov == "layout"
    if source == "carried":
        return prov == "bundle"
    raise ValueError(f"Unknown picture source: {source}")


def _check_sub(section: str, sub: dict) -> dict:
    sub = dict(sub or {})
    if section == "links" and (sub.get("link") or "any") not in LINK_SUBS:
        raise ValueError("link must be one of: " + ", ".join(LINK_SUBS))
    if section == "pictures" and (sub.get("source") or "any") not in PICTURE_SOURCES:
        raise ValueError("source must be one of: " + ", ".join(PICTURE_SOURCES))
    return sub


# ---------- listing ----------

def _entries(ctx: Ctx) -> list:
    """[(row, flags)] for the whole base set, narrowed by the section's secondary select (Pictures'
    Source). Links' Link select narrows inside the definitions."""
    source = ctx.sub.get("source") if ctx.section == "pictures" else None
    base = ctx.vendor_rows if ctx.section == "vendors" else ctx.rows
    out = []
    for r in base:
        if source and not _source_ok(ctx, r, source):
            continue
        out.append((r, row_flags(ctx, r)))
    return out


def _counts(ctx: Ctx, entries) -> dict:
    counts = dict.fromkeys(FILTERS[ctx.section], 0)
    for _r, flags in entries:
        for k in flags:
            if k in counts:
                counts[k] += 1
    counts["all"] = len(entries)
    if ctx.section == "pictures" and ctx.hashing_pending:
        counts["duplicate"] = None   # the one-time hash job has not finished: unknown, not 0
    return counts


def _select(entries, filter_key: str, q: str) -> list:
    return [(r, flags) for r, flags in entries
            if (filter_key == "all" or filter_key in flags) and matches(r, q)]


def default_filter(section: str, counts: dict) -> str:
    for key in DEFAULT_ORDER.get(section, ()):
        if counts.get(key):
            return key
    return "all"


def _sort(ctx, entries, sort: str) -> list:
    if sort in (None, "", "name"):
        return list(entries)       # catalog order: normalized_name, format
    if sort == "vendor":
        return sorted(entries, key=lambda e: ((_get(e[0], "vendor", "") or "").lower(), (e[0]["name"] or "").lower()))
    if sort == "format":
        return sorted(entries, key=lambda e: (_get(e[0], "format", ""), (e[0]["name"] or "").lower()))
    if sort == "waiting":
        return sorted(entries, key=lambda e: "waiting" not in e[1])
    if sort == "investigated":
        def at(e):
            return _investigated_at(ctx, e[0])
        done = sorted((e for e in entries if at(e)), key=at, reverse=True)
        return done + [e for e in entries if not at(e)]
    raise ValueError("sort must be one of: " + ", ".join(SORTS))


def _investigated_at(ctx, r):
    if ctx.section == "vendors":
        return r["investigated_at"]
    key = str(r["id"])
    if ctx.section == "vendor":
        target = "confirm_vendor" if not blank(r["vendor"]) else "vendor"
    else:
        target = AI_TARGETS[ctx.section][0]
    return ctx.attempts(target).get(key)


def list_rows(conn, section: str, filter: str | None = None, q: str = "", sub: dict | None = None,
              sort: str = "name", offset: int = 0, limit: int = 200) -> dict:
    """The list endpoint's payload: counts of every chip (over the whole base set, search ignored),
    the filtered and searched rows (one page) and their total."""
    if section not in SECTIONS:
        raise ValueError(f"Unknown section: {section}")
    sub = _check_sub(section, sub)
    ctx = context(conn, section, sub=sub)
    entries = _entries(ctx)
    counts = _counts(ctx, entries)
    filter_key = filter or default_filter(section, counts)
    if filter_key not in FILTERS[section]:
        raise ValueError(f"filter must be one of: {', '.join(FILTERS[section])}")
    chosen = _sort(ctx, _select(entries, filter_key, q), sort)
    total = len(chosen)
    page = chosen[max(0, offset):] if not limit or limit <= 0 else chosen[max(0, offset):max(0, offset) + limit]
    jobs = in_job_map(section)
    rows = [serialize(ctx, r, flags, jobs) for r, flags in page]
    return {"section": section, "filter": filter_key, "counts": counts, "total": total, "offset": max(0, offset),
            "limit": limit, "rows": rows, "sub": sub, "sort": sort or "name"}


# ---------- scope ----------

def parse_scope(scope, ids=None, filter=None, q="", secondary=None):
    """Normalises a scope to (kind, ids, filter, q, sub), kind in {ids, listed, section}. `scope` is the
    request's object ({"kind": "ids"|"filter"|"section", ...}) or one of the names one / selected /
    listed / section."""
    scope_filter = filter
    if isinstance(scope, dict):
        kind = scope.get("kind") or ("ids" if scope.get("ids") is not None else "section")
        ids = scope.get("ids", ids)
        scope_filter = scope.get("filter", scope_filter)
        q = scope.get("q", q)
        secondary = {**(secondary or {}), **(scope.get("sub") or {})}
    else:
        kind = scope
    kind = {"one": "ids", "selected": "ids", "ids": "ids", "filter": "listed", "listed": "listed",
            "section": "section"}.get(kind)
    if kind is None:
        raise ValueError("scope kind must be one of: ids, filter, section")
    if kind == "ids" and not isinstance(ids, (list, tuple)):
        raise ValueError("scope ids must be a list")
    if not isinstance(q, str) or not isinstance(secondary or {}, dict):
        raise ValueError("scope search must be text and sub must be an object")
    return kind, ids, scope_filter, q or "", dict(secondary or {})


def _resolve_selected_ids(ctx, section, ids):
    wanted = []
    for i in ids or []:
        i = str(i) if section == "vendors" else _as_int(i)
        if i is not None and i not in wanted:
            wanted.append(i)
    base = ctx.vendor_rows if section == "vendors" else ctx.rows
    order = [r["id"] for r in base]
    known = set(order)
    asked = set(wanted)
    return [i for i in order if i in asked] + [i for i in wanted if i not in known]


def resolve(conn, section: str, scope, ids=None, filter=None, q: str = "", secondary=None) -> list:
    """The ordered ids a scope means: `one` / `selected` -> the given ids (catalog order; ones the
    catalog no longer has go last, so a run can report them), `listed` -> everything the filter, search
    and secondary selects list, `section` -> every row of the section. For the Vendors view the ids are
    vendor names."""
    kind, ids, scope_filter, q, sub = parse_scope(scope, ids, filter, q, secondary)
    sub = _check_sub(section, sub)
    ctx = context(conn, section, sub=sub, want=set(FILTERS[section]) if kind == "listed" else set())
    if kind == "ids":
        return _resolve_selected_ids(ctx, section, ids)
    if kind == "section":
        base = ctx.vendor_rows if section == "vendors" else ctx.rows
        return [r["id"] for r in base]
    filter_key = scope_filter or "all"
    if filter_key not in FILTERS[section]:
        raise ValueError(f"filter must be one of: {', '.join(FILTERS[section])}")
    ctx.want = {filter_key} if filter_key != "all" else set()
    return [r["id"] for r, _f in _select(_entries(ctx), filter_key, q)]


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---------- row serialisation ----------

def _flag_list(section: str, flags: set) -> list:
    return [k for k in FILTERS[section] if k in flags]


def _add_ai_job_marks(out, targets):
    try:
        for b in ai_batch.status()["batches"]:
            if b["running"] and b["target"] in targets:
                for it in b["items"]:
                    if it["state"] in ("queued", "running"):
                        out[it["id"]] = {"kind": "ai", "job_id": b["id"], "state": it["state"]}
    except Exception:  # noqa: BLE001
        pass


def in_job_map(section: str) -> dict:
    """{item id: {kind, job_id, state}} for what is queued or running somewhere now (AI batches of
    the section's targets, the capture job, the local job), so a redraw keeps the row marks."""
    out: dict = {}
    targets = AI_TARGETS.get(section, ())
    _add_ai_job_marks(out, targets)
    for j in metadata_jobs.status()["jobs"]:
        if j["running"]:
            for it in j["items"]:
                if it["state"] in ("queued", "running"):
                    out.setdefault(it["id"], {"kind": "local", "job_id": j["id"], "state": it["state"]})
    if section == "pictures":
        queued = capture_queued_ids()
        for pid in queued:
            out.setdefault(pid, {"kind": "capture", "job_id": None, "state": "queued"})
    return out


def capture_queued_ids() -> list:
    """Plugin ids waiting in the capture job, when plugin_host can say (the job API of Metadata)."""
    fn = getattr(plugin_host, "pictures_queued_ids", None)
    if fn is None:
        return [it["id"] for it in plugin_host.pictures_status().get("items", [])
                if it.get("state") in ("queued", "running")]
    try:
        return list(fn())
    except Exception:  # noqa: BLE001
        return []


def _suggestion_block(ctx, r, flags):
    e = ctx.sugs.get(r["id"])
    value = None
    if ctx.section == "vendor" and "waiting" in flags:
        value = e["vendor"]
    elif ctx.section == "type" and "waiting" in flags:
        value = e["plugin_type"]
    elif ctx.section == "categories" and "waiting" in flags:
        value = [x for x in (e["categories"] or "").split(",") if x] or None
    elif ctx.section == "links":
        value = link_suggestion(ctx, r)
    out = {"suggestion": value, "suggestion_sources": [], "suggestion_notes": None, "suggestion_confidence": None}
    if value is not None and e is not None:
        out["suggestion_sources"] = [x for x in (e["sources"] or "").split(",") if x]
        out["suggestion_notes"] = e["notes"]
        out["suggestion_confidence"] = e["confidence"]
    return out


def _badge(table: dict, key):
    hit = table.get(key)
    return {"key": hit[0], "label": hit[1]} if hit else None


def serialize(ctx: Ctx, r, flags: set, jobs: dict | None = None) -> dict:
    """One row for the list endpoint."""
    jobs = jobs if jobs is not None else {}
    if ctx.section == "vendors":
        out = {k: v for k, v in r.items() if not k.startswith("_")}
        out["flags"] = _flag_list("vendors", flags)
        out["in_job"] = jobs.get(r["id"])
        return out
    section = ctx.section
    shared = ctx.shared_counts.get(db.disk_key(r), 1)
    out = {
        "id": r["id"], "name": r["name"], "format": r["format"], "vendor": r["vendor"],
        "vendor_source": r["vendor_source"], "vendor_note": r["vendor_note"], "host_path": r["host_path"],
        "fl_cloud": r["fl_cloud"], "fl_detected": r["fl_detected"], "fl_name": _get(r, "fl_name"),
        "fl_vendor": _get(r, "fl_vendor"), "fl_type": _get(r, "fl_type"), "status": r["status"],
        "status_reason": _get(r, "status_reason"), "bitness": r["bitness"], "size_bytes": r["size_bytes"],
        "size_shared_with": shared, "quarantined": r["host_path"] in ctx.quarantined,
        "flags": _flag_list(section, flags), "investigated_at": _investigated_at(ctx, r),
        "in_job": jobs.get(r["id"]),
    }
    out.update(_suggestion_block(ctx, r, flags))
    if section == "vendor":
        out["vendor_badge"] = _badge(VENDOR_BADGES, r["vendor_source"])
    elif section == "type":
        out.update({"plugin_type": r["plugin_type"], "plugin_type_source": r["plugin_type_source"],
                    "plugin_type_basis": _get(r, "plugin_type_basis"),
                    "type_badge": _badge(TYPE_BADGES, _get(r, "plugin_type_basis")),
                    "categories": [slug for _n, slug, _s in ctx.cats.get(r["id"], [])]})
    elif section == "categories":
        out["categories"] = [{"name": n, "slug": s, "source": src} for n, s, src in ctx.cats.get(r["id"], [])]
    elif section == "links":
        out.update({f: r[f] for f in LINK_FIELDS})
        out.update({NONE_FLAG[f]: r[NONE_FLAG[f]] for f in LINK_FIELDS})
        out["vendor_status"] = _get(r, "vendor_status")
    elif section == "pictures":
        _picture_fields(ctx, r, flags, out)
    return out


def _picture_fields(ctx, r, _flags, out) -> None:
    meta = ctx.meta_of(r)
    out.update({"store_url": r["store_url"], "kvr_url": r["kvr_url"], "plugin_type": r["plugin_type"],
                "has_picture": meta is not None, "host_issue": ctx.issue_of(r)})
    cands = ctx.psugs.get(r["id"])
    out["suggestion"] = [{k: v for k, v in s.items() if k != "file"} for s in cands] if cands else None
    out["search"] = ctx.searches.get(r["id"])
    picture = None
    if meta is not None:
        copied_name = None
        if meta["provenance"] == "layout" and meta["copied_from"]:
            sibling = ctx.key_rows.get(meta["copied_from"])
            copied_name = sibling["name"] if sibling is not None else None
        elif meta["provenance"] == "bundle":
            copied_name = waves.bundle_name(r["host_path"])
        picture = {"source": meta["source"], "provenance": meta["provenance"], "owner_set": meta["owner_set"],
                   "copied_from_name": copied_name, "stamp": meta["stamp"], "url": meta["url"],
                   "page_url": meta["page_url"], "sha1": meta["sha1"]}
    out["picture"] = picture
    key = layout_key(r)
    group = ctx.layout_groups.get(key, []) if key is not None else []
    out["layout_group"] = group if len(group) > 1 else []
    out["picture_capture"] = plugin_host.picture_capture_result(r["host_path"], ctx.captures)
    out["history"] = ctx.history_counts.get(pictures._key(r["host_path"]), 0)


# ---------- summary ----------

def _add_vendor_summary(conn, sections):
    vctx = context(conn, "vendors")
    vcounts = {"incomplete": 0, "waiting": 0}
    for v in vctx.vendor_rows:
        for k in _vendor_view_flags(vctx, v):
            if k in vcounts:
                vcounts[k] += 1
    sections["vendors"] = {"attention": vcounts["incomplete"], "waiting": vcounts["waiting"]}


def summary(conn) -> dict:
    """GET /api/metadata/summary: attention counts only (cheap: no host_issue, no capture results)."""
    rows = db.catalog_plugins(conn)
    sections: dict = {}
    for section in PLUGIN_SECTIONS:
        keys = set(ATTENTION[section]) | {"waiting"}
        ctx = context(conn, section, rows=rows, want=keys)
        counts = dict.fromkeys(keys, 0)
        for r in rows:
            for k in row_flags(ctx, r):
                if k in counts:
                    counts[k] += 1
        attention = sum(counts[k] for k in ATTENTION[section])
        sections[section] = {"attention": attention, "waiting": counts["waiting"],
                             "filters": {k: counts[k] for k in ATTENTION[section]}}
    _add_vendor_summary(conn, sections)
    total = (sections["vendor"]["attention"] + sections["type"]["filters"]["missing"]
             + sections["categories"]["attention"] + sections["links"]["attention"]
             + sections["pictures"]["filters"]["carried_over"])
    return {"metadata_total": total, "sections": sections,
            "waves_repair": {"carried_over": sections["pictures"]["filters"]["carried_over"],
                             "checked": db.get_setting(conn, "backfill_picture_provenance") == "1"}}


# ---------- eligibility ----------

class Plan:
    """What a verb would do for the asked rows: `eligible` ids, the rest in `skipped`
    ([{id, name, reason, detail}]), and the numbers the confirm dialog shows."""

    def __init__(self, section: str, verb: str, requested: list):
        self.section, self.verb, self.requested = section, verb, list(requested)
        self.eligible: list = []
        self.names: dict = {}
        self.skipped: list = []
        self.optional = {"include_manual": 0}
        self.targets: dict = {}          # AI: target -> ids
        self.layout_shared = 0

    def skip(self, item_id, name, reason, detail=None):
        self.skipped.append({"id": item_id, "name": name, "reason": reason, "detail": detail})

    def skipped_counts(self) -> list:
        counts: dict = {}
        for s in self.skipped:
            counts[s["reason"]] = counts.get(s["reason"], 0) + 1
        return [{"reason": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]

    def first_names(self, n: int = 5) -> list:
        return [self.names.get(i) or str(i) for i in self.eligible[:n]]


def _running_local_items() -> set:
    busy = set()
    for j in metadata_jobs.status()["jobs"]:
        if j["running"]:
            busy.update(it["id"] for it in j["items"] if it["state"] in ("queued", "running"))
    return busy


def _plan_recapture(out: Plan, ctx, row: dict, include_manual: bool) -> None:
    reason = _recapture_skip(ctx, row)
    if reason and reason[0] == SKIP_OWN_PICTURE:
        out.optional["include_manual"] += 1
        if include_manual:
            reason = None
    if reason:
        out.skip(row["id"], row["name"], reason[0], reason[1])
    else:
        out.eligible.append(row["id"])


def _shared_layout_count(eligible: list, rows: dict) -> int:
    groups: dict = {}
    for pid in eligible:
        k = layout_key(rows[pid])
        if k is not None:
            groups.setdefault(k, []).append(pid)
    return sum(len(g) - 1 for g in groups.values())


def plan(conn, section: str, verb: str, ids: list, options: dict | None = None) -> Plan:
    """Removes the rows `verb` can't run on (spec 4.3), each with its reason. `options`:
    include_manual (rows with the owner's own value / picture), share_layouts (Waves), agent (AI calls)."""
    options = options or {}
    if section not in SECTIONS:
        raise ValueError(f"Unknown section: {section}")
    if verb not in VERBS[section]:
        raise ValueError(f"{verb} isn't available in the {section} section")
    out = Plan(section, verb, ids)
    if verb in ("reinvestigate", "investigate"):
        _plan_ai(conn, out, options)
        return out
    ctx = context(conn, section, want=set())
    rows = ctx.by_id
    include_manual = bool(options.get("include_manual"))
    busy = _running_local_items() if verb in ("rescan", "reanalyze") else set()
    queued = set(capture_queued_ids()) if verb == "recapture" else set()
    _plan_local_rows(out, rows, busy, queued, verb, ctx, include_manual)
    if verb == "recapture" and options.get("share_layouts", True):
        out.layout_shared = _shared_layout_count(out.eligible, rows)
    return out


def _recapture_skip(ctx, r):
    """(reason, detail) when a row can't be captured, else None."""
    if r["host_path"] in ctx.quarantined:
        return SKIP_QUARANTINE, "it is in the quarantine"
    if r["status"] != "ok":
        return SKIP_FLAGGED, _get(r, "status_reason")
    issue = ctx.issue_of(r)
    if issue is not None:
        if issue["code"] == "missing":
            return SKIP_FILE_MISSING, issue["reason"]
        return SKIP_CANT_OPEN, issue["reason"]
    meta = ctx.meta_of(r)
    if meta is not None and meta["owner_set"]:
        return SKIP_OWN_PICTURE, None
    return None


def vendor_target(r) -> str:
    """Which AI question a Vendor row is: confirm the inferred/file vendor, or find the missing one."""
    return "vendor" if blank(r["vendor"]) else "confirm_vendor"


def _ai_plan_parts(out: Plan, ctx) -> tuple[dict, dict]:
    names = {}
    parts: dict = {}
    if out.section == "vendors":
        base = {v["id"]: v for v in ctx.vendor_rows}
        for i in out.requested:
            if i not in base:
                out.skip(i, None, SKIP_GONE)
                continue
            names[i] = i
            parts.setdefault("vendors", []).append(i)
    else:
        rows = ctx.by_id
        for i in out.requested:
            r = rows.get(i)
            if r is None:
                out.skip(i, None, SKIP_GONE)
                continue
            names[i] = r["name"]
            target = vendor_target(r) if out.section == "vendor" else AI_TARGETS[out.section][0]
            parts.setdefault(target, []).append(i)
    out.names.update(names)
    return names, parts


def _ai_allowed_ids(out: Plan, ctx, ids: list, names: dict) -> list:
    allowed = []
    for pid in ids:
        if _is_quarantined(ctx, pid):
            out.skip(pid, names.get(pid), SKIP_QUARANTINE)
        else:
            allowed.append(pid)
    return allowed


def _ai_redo_items(conn, out: Plan, target: str, ids: list, with_ai: bool, include_manual: bool) -> list[dict]:
    without, skipped_without = ai_batch.plan_items(conn, target, ids, with_ai, "redo", False)
    with_manual, skipped_with = ai_batch.plan_items(conn, target, ids, with_ai, "redo", True)
    out.optional["include_manual"] += max(0, len(with_manual) - len(without))
    items, skipped = (with_manual, skipped_with) if include_manual else (without, skipped_without)
    for item in skipped:
        out.skip(item["id"], item["name"], item["reason"])
    return items


def _ai_new_items(conn, out: Plan, ctx, target: str, ids: list, names: dict, with_ai: bool, include_manual: bool) -> list[dict]:
    items, _s = ai_batch.plan_items(conn, target, ids, with_ai, "new", include_manual)
    tried = ctx.attempts(target)
    found = {it["id"] for it in items}
    keep = []
    for item in items:
        if out.section != "vendors" and _answer_waiting(ctx, target, item["id"]):
            out.skip(item["id"], item["name"], SKIP_ANSWER_WAITING)
        elif str(item["id"]) in tried:
            out.skip(item["id"], item["name"], SKIP_TRIED)
        else:
            keep.append(item)
    for i in ids:
        if i not in found:
            out.skip(i, names.get(i), "nothing is missing")
    return keep


def _ai_final_ids(out: Plan, ctx, items: list[dict], claimed: set[str], bulk: bool, redo: bool) -> list:
    final = []
    for item in items:
        if str(item["id"]) in claimed:
            out.skip(item["id"], item["name"], SKIP_BUSY)
        elif bulk and redo and out.section != "vendors" and _is_quarantined(ctx, item["id"]):
            out.skip(item["id"], item["name"], SKIP_QUARANTINE)
        else:
            final.append(item["id"])
    return final


def _plan_ai(conn, out: Plan, options: dict) -> None:
    section, redo = out.section, out.verb == "reinvestigate"
    include_manual = bool(options.get("include_manual"))
    with_ai = options.get("agent", "codex") != "" or section != "pictures"
    ctx = context(conn, section, want=set())
    names, parts = _ai_plan_parts(out, ctx)
    bulk = len(out.requested) > 1
    for target, ids in parts.items():
        if bulk and redo and section != "vendors":
            ids = _ai_allowed_ids(out, ctx, ids, names)
        if not ids:
            continue
        claimed = ai_batch._claimed(target)
        if redo:
            items = _ai_redo_items(conn, out, target, ids, with_ai, include_manual)
        else:
            items = _ai_new_items(conn, out, ctx, target, ids, names, with_ai, include_manual)
        final = _ai_final_ids(out, ctx, items, claimed, bulk, redo)
        if final:
            out.targets[target] = final
    order = {i: n for n, i in enumerate(out.requested)}
    out.eligible = sorted((i for ids in out.targets.values() for i in ids), key=lambda i: order.get(i, 0))


def _is_quarantined(ctx, plugin_id) -> bool:
    r = ctx.by_id.get(plugin_id)
    return r is not None and r["host_path"] in ctx.quarantined


def _answer_waiting(ctx, target: str, plugin_id) -> bool:
    e = ctx.sugs.get(plugin_id)
    if target == "image":
        return plugin_id in ctx.psugs
    if e is None:
        return False
    column = {"vendor": "vendor", "confirm_vendor": "vendor", "types": "plugin_type", "categories": "categories"}.get(target)
    if column:
        return not blank(e[column])
    if target == "links":
        return any(not blank(e[f]) for f in LINK_FIELDS)
    return False


def eligibility(conn, section: str, verb: str, ids: list, options: dict | None = None):
    """(eligible ids, {reason: count}) -- see `plan` for the rows behind the counts."""
    p = plan(conn, section, verb, ids, options)
    return p.eligible, {x["reason"]: x["count"] for x in p.skipped_counts()}


def _plan_local_rows(out, rows, busy, queued, verb, ctx, include_manual):
    for pid in out.requested:
        r = rows.get(pid)
        if r is None:
            out.skip(pid, None, SKIP_GONE)
            continue
        out.names[pid] = r["name"]
        if pid in busy or pid in queued:
            out.skip(pid, r["name"], SKIP_BUSY)
        elif verb == "rescan" and r["host_path"] in ctx.quarantined:
            out.skip(pid, r["name"], SKIP_QUARANTINE)
        elif verb == "recapture":
            _plan_recapture(out, ctx, r, include_manual)
        else:
            out.eligible.append(pid)
