"""The actual scan pipeline, as a plain function so both the CLI (app/main.py)
and the web app (app/web.py, "Rescan now" button) can trigger it identically."""

import threading
import time
from pathlib import Path

from app import (
    categorizer,
    curated_catalog,
    db,
    dedup,
    enrichment,
    fl_database,
    full_scan,
    metadata_archive,
    report,
    scanner,
    vendor_org,
    vendors_catalog,
)
from app.config import (
    DATABASE_MD_PATH,
    DB_PATH,
    FL_PLUGIN_DB_ROOT,
    detect_pro_tools_root,
    pro_tools_installed,
)
from app.hosting import waves

# One scan at a time: a scan asked for while another runs (the Scan button during the
# folder watcher's, app/plugin_watch.py) waits for it instead of interleaving writes.
_scan_lock = threading.Lock()
last_scan_finished = 0.0  # time.monotonic() of the last scan's end (the watcher skips changes it already saw)

# Off unless the owner turns it on (Configuration > General, "Cleanup suggestions"): a copy in
# an older format or bitness is often kept on purpose, for a DAW that only loads that format.
SUGGEST_OBSOLETE_KEY = "suggest_obsolete_formats"

AAX_REVIEW_REASON = "AAX plugin and Pro Tools isn't installed (AAX only loads in Pro Tools): candidate for removal"
_OLD_AAX_REASONS = {"Pro Tools/AAX format — Pro Tools not part of this workflow, candidate for removal"}


def suggest_obsolete(conn) -> bool:
    return db.get_setting(conn, SUGGEST_OBSOLETE_KEY, "0") == "1"


def pro_tools_present(conn) -> bool:
    folder, _ = detect_pro_tools_root(db.get_setting(conn, "pro_tools_root", ""))
    return pro_tools_installed(folder)


def apply_aax_rule(conn, pro_tools: bool) -> int:
    """Remove retired AAX cleanup flags. Availability is a catalog filter, not an issue."""
    changed = 0
    for pid, status, reason in conn.execute(
            "SELECT id, status, status_reason FROM plugins WHERE format='AAX'").fetchall():
        parts = [x for x in (reason or "").split("; ")
                 if x and x != AAX_REVIEW_REASON and x not in _OLD_AAX_REASONS]
        new_status = status
        if status == "needs_review" and not parts:
            new_status = "ok"
        new_reason = "; ".join(parts) or None
        if (new_status, new_reason) != (status, reason):
            conn.execute("UPDATE plugins SET status=?, status_reason=? WHERE id=?", (new_status, new_reason, pid))
            changed += 1
    return changed


def _propose_superseded(conn) -> int:
    """Proposes (never applies) quarantine for every copy that a better format or
    a 64-bit/newer copy supersedes. The owner confirms each one in the Actions tab,
    the same as any other action. Skips Unorganizable plugins and anything that already
    has an open action."""
    rows = [r for r in db.all_plugins(conn) if not r["fl_cloud"]]
    proposed = 0
    for candidate in dedup.superseded_candidates(rows):
        plugin_id = candidate["superseded"]["id"]
        if db.active_action_for_plugin(conn, plugin_id):
            continue
        db.create_action(conn, plugin_id, "quarantine", candidate["reason"])
        proposed += 1
    return proposed


def _store_record(conn, rec: dict, fl_index: dict, fl_cloud_paths: set) -> tuple[int, bool]:
    """One scanned plugin into the catalog: FL Studio's name for it when FL knows it
    better, its FL info, the FL Cloud pin, and fresh categories. (plugin_id, whether
    FL's name replaced ours). Shared by run_scan and catalog_one."""
    fl_match = fl_database.lookup(rec["host_path"], rec["vendor"], fl_index, rec["format"])
    fl_name = fl_match["name"] if fl_match else None
    fl_type = None
    if fl_match and fl_match.get("type_code") == 1:
        fl_type = "effect"
    elif fl_match and fl_match.get("type_code") == 2:
        fl_type = "synth"
    # fl_match["name"] can be None (Waves: FL confirms the major
    # version has a working shell, but can't tell us which
    # specific bundle we're looking at — see
    # app/fl_database.py:lookup()'s WAVES branch) — a detection
    # confirmation only, never a rename source.
    name_fixed = False
    if fl_match and fl_match["name"] and fl_match["name"] != rec["name"]:
        rec["name_source"] = "fl"
        # FL Studio actually queries the plugin for its real name; our
        # static metadata reading gets this wrong for shared
        # white-label engines (e.g. every Acustica Audio "NUW"-engine
        # effect reporting the same generic name) — see AGENTS.md.
        rec["name"] = fl_match["name"]
        rec["normalized_name"] = scanner.normalize_name(fl_match["name"])
        name_fixed = True
    plugin_id = db.upsert_plugin(conn, rec)
    from app import plugin_locations
    plugin_locations.remember(conn, plugin_id, rec["host_path"])
    db.set_fl_info(conn, plugin_id, fl_match is not None, fl_name, fl_type,
                   (fl_match or {}).get("vendor"))
    # FL Cloud plugins stay cataloged but pinned (see fl_cloud_plugins in db.py).
    conn.execute("UPDATE plugins SET fl_cloud=? WHERE id=?",
                 (1 if rec["host_path"].lower() in fl_cloud_paths else 0, plugin_id))
    # Real bug fixed: this used to call set_plugin_categories() unconditionally,
    # even when the scanner found nothing this pass (rec["category_slugs"] == []).
    # set_plugin_categories() does DELETE-then-reinsert, so an empty result wiped
    # every category a later pipeline step (curated catalog, heuristic, or a
    # manual/API edit — including a full research pass) had ever set, on every
    # single rescan. Only write here when the scanner found something fresh AND
    # it wouldn't clobber a manual choice — moduleinfo.json is a live, authoritative
    # signal worth re-applying, an empty read is not evidence of "no categories."
    if rec.get("category_slugs") and not db.plugin_has_manual_categories(conn, plugin_id):
        db.set_plugin_categories(conn, plugin_id, rec["category_slugs"])
    return plugin_id, name_fixed


_unlistable_shells: set[str] = set()


def _list_waves_shells(roots, log) -> None:
    """The catalog lists each plugin a WaveShell offers (app/hosting/waves.py), so every shell of
    an installed Waves version has to have been listed. That loads the shell's plugins (~20 s),
    once per shell file."""
    from app import plugin_host
    seen = set()
    for root in roots:
        if root.format != "WAVES":
            continue
        _list_waves_root(root, seen, log)


def _list_waves_root(root, seen, log) -> None:
    for host_path, _entry in scanner.plugin_entries(root)[:1]:   # one bundle says which version this folder is
        version = waves.bundle_version(host_path)
        shell = waves.find_shell(host_path)
        if not shell or shell[1] != "VST3" or version in seen:
            continue
        seen.add(version)
        # Every VST3 shell of the version, not only the newest: a plugin may sit in an older one.
        shells = [shell[0], *(p for p, fmt in waves.candidate_shells(host_path) if fmt == "VST3" and p != shell[0])]
        for path in shells:
            if waves.cached_shell_names(path) is not None or path.lower() in _unlistable_shells:
                continue
            _cache_waves_shell_names(version, path, log)


def _cache_waves_shell_names(version, shell_path, log) -> None:
    from app import plugin_host
    log(f"Waves V{version}: listing the plugins its shell offers (first time only, about 20 seconds)")
    names = plugin_host.list_shell_names(shell_path)
    if names is None:
        _unlistable_shells.add(shell_path.lower())   # not tried again until VEXT restarts
    log(f"Waves V{version}: {len(names)} plugin(s) listed" if names is not None
        else f"Waves V{version}: its shell couldn't be listed; the bundles are cataloged as they are")


def catalog_one(conn, host_path: str) -> int:
    """One plugin back into the catalog without a full rescan (an ignored plugin
    optional FL Database tools links): it stops being ignored, the scan root holding it reads
    it the way a scan does, and it is stored the same way. Raises ValueError when
    the file is gone or isn't a plugin VEXT can read."""
    target = Path(host_path)
    if not target.exists():
        raise ValueError(f"{host_path} isn't there any more")
    roots = []
    for root in db.scan_roots_as_objects(conn):
        try:
            target.relative_to(root.host_path)
        except ValueError:
            continue
        roots.append(root)
    rec = None
    for root in sorted(roots, key=lambda r: -len(r.host_path)):   # the most specific root first
        rec = scanner._process_entry(target, root)
        if rec:
            break
    if rec is None:
        raise ValueError(f"VEXT can't read {target.name} as a plugin in any of its scan folders")
    db.remove_ignored_plugin_path(conn, host_path)
    fl_root = db.get_setting(conn, "fl_plugin_db_root", FL_PLUGIN_DB_ROOT)
    plugin_id, _ = _store_record(conn, rec, fl_database.build_index(fl_root), db.fl_cloud_host_paths(conn))
    db.sync_plugin_vendor_info(conn)
    conn.commit()
    return plugin_id


def add_new_entries(host_paths, log=lambda message: None) -> dict:
    """The folder watcher's fast path (app/plugin_watch.py): catalogs ONLY these brand-new plugin
    entries, so an install shows up in seconds instead of after a whole scan's walk over every
    folder and every plugin. `host_paths` are entries as scanner.plugin_entries lists them (real
    capitalization). It does what a scan does for a plugin it has not seen: the VST3 factory info
    (host workers, 4 at a time), the record, the FL cross-reference, the AAX rule, the analysis
    passes over just these plugins and the returning-plugin restore. It never removes, moves or
    reconciles anything: the full scan the watcher runs a moment later still does that.
    Entries it cannot catalog alone (a Waves shell, an ignored or quarantined path, a file that is
    gone, one the scanner cannot read yet because an installer is still writing it) are returned
    in `skipped` and left to that full scan. Shares the scan lock, so it never interleaves writes
    with a scan. Returns {"added": n, "ids": [...], "skipped": [...]}."""
    from app import plugin_locations, vst3_classinfo
    host_paths = list(host_paths)
    with _scan_lock:
        with db.connect(DB_PATH) as conn:
            roots = db.scan_roots_as_objects(conn)
            ignored = {p.lower() for p in db.ignored_plugin_host_paths(conn)}
            quarantined = {p.lower() for p in db.quarantined_host_paths(conn)}
            known = {p.lower() for p in db.known_plugin_host_paths(conn)}
        todo, skipped = [], []
        for host_path in host_paths:
            target = Path(host_path)
            holders = _root_for(host_path, roots)
            low = host_path.lower()
            if (not holders or not target.exists() or holders[0].format == "WAVES"
                    or low in ignored or low in quarantined):
                skipped.append(host_path)
            elif low not in known:
                todo.append((target, holders))
        # What a scan reads ahead of building any record (it can take a few seconds per plugin).
        factory = [str(t) for t, _ in todo if t.suffix.lower() == ".vst3"]
        if factory:
            vst3_classinfo.read_many(factory)
        ids = []
        with db.connect(DB_PATH) as conn:
            fl_root = db.get_setting(conn, "fl_plugin_db_root", FL_PLUGIN_DB_ROOT)
            fl_index = fl_database.build_index(fl_root)
            fl_cloud = db.fl_cloud_host_paths(conn)
            for target, holders in todo:
                rec = None
                for root in holders:   # the most specific root first, like a scan
                    rec = scanner._process_entry(target, root)
                    if rec:
                        break
                if rec is None:
                    skipped.append(str(target))
                    continue
                plugin_id, _ = _store_record(conn, rec, fl_index, fl_cloud)
                ids.append(plugin_id)
            if ids:
                apply_aax_rule(conn, pro_tools_present(conn))
                plugin_locations.recover_pictures(conn)
                analyze(conn, ids, False, roots, log)
                metadata_archive.restore_plugins(conn)
                db.sync_plugin_vendor_info(conn)
            conn.commit()
    return {"added": len(ids), "ids": ids, "skipped": skipped}


def _root_for(host_path: str, roots) -> list:
    """The enabled scan roots that hold this path, the most specific first."""
    held = []
    for root in roots:
        try:
            Path(host_path).relative_to(root.host_path)
        except ValueError:
            continue
        held.append(root)
    return sorted(held, key=lambda r: -len(r.host_path))


_RESCAN_FIELDS = ("name", "vendor", "version", "plugin_type", "categories", "status", "size_bytes", "bitness")


class Rescan:
    """Metadata > Re-scan: read some catalog plugins from disk again, the way a scan does, without a
    scan's discovery or removal (the folder watcher and Scan do those). Built once per job: the FL
    index and the scan roots are read once. `one` re-reads a plugin; `finish` runs the analysis
    passes over the ones re-read (a scan's own) and the maintenance a scan ends with. Never
    touches pictures, links, suggestions or attempts."""

    def __init__(self, conn):
        self.roots = db.scan_roots_as_objects(conn)
        fl_root = db.get_setting(conn, "fl_plugin_db_root", FL_PLUGIN_DB_ROOT)
        self.fl_index = fl_database.build_index(fl_root)
        self.fl_cloud = db.fl_cloud_host_paths(conn)
        self.quarantined = {p.lower() for p in db.quarantined_host_paths(conn)}
        self._bundles: dict[str, dict] = {}   # a Waves bundle's path -> its records by host_path

    def _skip(self, reason: str):
        from app import metadata_jobs
        raise metadata_jobs.ItemSkipped(reason)

    def _read(self, path: str):
        target = Path(path)
        if not target.exists():
            raise ValueError(f"{path} isn't there any more")
        for root in _root_for(path, self.roots):
            rec = scanner._process_entry(target, root)
            if rec:
                return rec
        raise ValueError(f"VEXT can't read {target.name} as a plugin any more")

    def _waves(self, row) -> dict:
        bundle = waves.bundle_path(row["host_path"])
        if bundle.lower() not in self._bundles:
            expanded = waves.expand_records([self._read(bundle)])
            self._bundles[bundle.lower()] = {r["host_path"].lower(): r for r in expanded}
        found = self._bundles[bundle.lower()].get(row["host_path"].lower())
        if found is None:
            raise ValueError("the Waves shell doesn't offer it any more (licence?). The next scan removes it.")
        return found

    def one(self, conn, plugin_id) -> dict:
        row = db.get_plugin(conn, plugin_id)
        if row is None:
            self._skip("it isn't in the catalog any more")
        if row["host_path"].lower() in self.quarantined:
            self._skip("it is in quarantine")
        rec = self._waves(row) if row["format"] == "WAVES" else self._read(row["host_path"])
        before = {k: row[k] for k in _RESCAN_FIELDS}
        _store_record(conn, rec, self.fl_index, self.fl_cloud)
        after = db.get_plugin(conn, plugin_id)
        return {k: (before[k], after[k]) for k in _RESCAN_FIELDS if before[k] != after[k]}

    def finish(self, conn, ids) -> dict:
        """The analysis over `ids` (a re-scan re-derives what the passes guess), what that makes moot,
        and the same upkeep a scan ends with."""
        if ids:
            analyze(conn, ids, True, self.roots)
            drop_moot_suggestions(conn, ids)
        metadata_archive.restore_vendors(conn)
        metadata_archive.archive_unused_vendors(conn)
        metadata_archive.restore_categories(conn)
        metadata_archive.archive_unused_categories(conn)
        db.prune_unused_reference(conn)
        db.sync_plugin_vendor_info(conn)
        report.write_database_md(db.all_plugins(conn), db.category_tags_by_plugin(conn), DATABASE_MD_PATH)
        return {"analyzed": len(ids or [])}


def _drop_matching_suggestion_fields(conn, pid, row, sug, category_slugs):
    dropped = 0
    slugs = set(category_slugs.get(pid, []))
    if (sug[0] or "").lower() and (sug[0] or "").lower() == (row["vendor"] or "").lower():
        conn.execute("UPDATE enrichment_suggestions SET vendor=NULL WHERE plugin_id=?", (pid,))
        dropped += 1
    if sug[1] and sug[1] == row["plugin_type"]:
        conn.execute("UPDATE enrichment_suggestions SET plugin_type=NULL WHERE plugin_id=?", (pid,))
        dropped += 1
    if sug[2] and {x for x in sug[2].split(",") if x} == slugs:
        conn.execute("UPDATE enrichment_suggestions SET categories=NULL WHERE plugin_id=?", (pid,))
        dropped += 1
    return dropped


def drop_moot_suggestions(conn, ids) -> int:
    """A suggestion that now says what the catalog already says is no longer a suggestion: forget the
    parts of it that match (vendor, type, categories) and drop it when nothing is left."""
    from app import review
    dropped = 0
    category_slugs = db.category_slugs_by_plugin(conn)
    for pid in ids:
        row = db.get_plugin(conn, pid)
        sug = conn.execute("SELECT vendor, plugin_type, categories FROM enrichment_suggestions WHERE plugin_id=?",
                           (pid,)).fetchone()
        if row is None or sug is None:
            continue
        dropped += _drop_matching_suggestion_fields(conn, pid, row, sug, category_slugs)
        review._drop_if_empty(conn, pid)
    return dropped


def refresh_analysis(conn, ids) -> dict:
    """Metadata > Re-analyze: the analysis passes over these plugins, forgetting what they guessed
    before, with no disk read and no AI."""
    result = analyze(conn, ids, True)
    drop_moot_suggestions(conn, ids)
    db.sync_plugin_vendor_info(conn)
    return result


def scan_running() -> bool:
    return _scan_lock.locked()


def analyze(conn, ids=None, refresh: bool = False, all_roots=None, log=lambda message: None) -> dict:
    """The scan's analysis passes over what is already stored: vendor name clean-up, research-backed
    overrides, the parent-folder vendor fallback, vendor website sync, curated / propagated /
    heuristic categories and the type derived from them. With `ids`, only those plugins change (the
    siblings a pass looks at are still all of them). `refresh` first forgets what the same passes
    guessed before (Metadata > Re-analyze); a scan leaves it off. Returns the counts."""
    want = None if ids is None else set(ids)
    if all_roots is None:
        all_roots = db.scan_roots_as_objects(conn)

    if refresh:
        refresh_guesses(conn, want)

    canonicalized = _canonicalize_scan_vendors(conn, want)
    log(f"Vendor name canonicalization (app/vendors_catalog.py): cleaned up {canonicalized} plugin(s) "
        f"(casing/legal-suffix duplicates like 'Soundspot' vs 'SoundSpot')")

    enrich_result = enrichment.apply(conn, want)
    log(f"Research-backed overrides (app/enrichment.py): filled vendor for {enrich_result['filled']}, "
        f"flagged {enrich_result['ambiguous']} as ambiguous (needs manual verification)")

    # General parent-folder vendor fallback — catches e.g. MeldaProduction's
    # 39 plugins (Vendor\Category\Plugin.vst3, no moduleinfo.json vendor field)
    # without a per-name NAME_OVERRIDES entry. Must run every scan: an earlier
    # one-off manual fix for exactly this case used vendor_source='inferred',
    # which isn't protected from being reset on the next rescan the way
    # 'manual' is — see AGENTS.md.
    path_vendor_filled = _fill_path_vendors(conn, want, all_roots)
    if path_vendor_filled:
        log(f"Parent-folder vendor fallback: filled vendor for {path_vendor_filled} plugin(s)")

    # Vendor website/status live once per vendor in the `vendors` table (seeded
    # from app/vendors_catalog.py, plus anything added in Reference data). Each
    # plugin just mirrors its vendor's row, so every plugin from one vendor agrees.
    db.sync_plugin_vendor_info(conn)
    log('Vendor website/status: synced from the vendor list for every plugin')

    curated_tagged = _apply_curated_scan_tags(conn, want)
    log(f"Curated catalog (app/curated_catalog.py — Waves + FL-Native): tagged {curated_tagged} plugin(s)")

    # Many "uncategorized" rows are just the VST2/CLAP sibling of an already-tagged
    # VST3 copy of the exact same (vendor-verified) plugin — copy tags across siblings
    # before falling back to a name-keyword guess.
    propagated = _propagate_scan_tags(conn, want)
    log(f"Category propagation across format-siblings: tagged {propagated} plugin(s)")

    heuristic_tagged = _apply_heuristic_scan_tags(conn, want)
    log(f"Category heuristic (app/categorizer.py): tagged {heuristic_tagged} plugin(s) with no moduleinfo.json/curated entry")

    # Type from categories: FL's own type_code only covers plugins FL's database
    # knows about, leaving ~435 as 'unknown'. Once a plugin has categories, an
    # Instrument* tag means synth and anything else means effect — same rule as
    # scanner._derive_type, but applied after curated/propagated/heuristic tagging.
    # Never touches plugin_type_source='manual' (see set_plugin_type_derived).
    type_derived = _derive_scan_types(conn, want)
    log(f"Type derived from categories: set {type_derived} plugin(s) previously 'unknown'")
    return {"enrich": enrich_result, "heuristic_tagged": heuristic_tagged, "canonicalized": canonicalized,
            "path_vendor_filled": path_vendor_filled, "curated_tagged": curated_tagged,
            "propagated": propagated, "type_derived": type_derived}


def _analysis_wants(row, want) -> bool:
    return want is None or row["id"] in want


def _derived_scan_type(row, slug_map, trusted) -> str | None:
    unknown = row["plugin_type"] in (None, "", "unknown")
    decided_by_folder = row["plugin_type_basis"] == "root_default" and row["id"] in trusted
    if not (unknown and row["id"] in slug_map) and not decided_by_folder:
        return None
    slugs = trusted[row["id"]] if decided_by_folder else slug_map[row["id"]]
    derived = "synth" if any(s.startswith("instrument") for s in slugs) else "effect"
    if unknown or derived != row["plugin_type"] or row["plugin_type_basis"] != "categories":
        return derived
    return None


def _canonicalize_scan_vendors(conn, want) -> int:
    canonicalized = 0
    for row in db.all_plugins(conn):
        if not _analysis_wants(row, want) or row["vendor_source"] == "manual":
            continue
        canon = vendors_catalog.canonicalize(row["vendor"])
        if canon and canon != row["vendor"]:
            db.set_vendor_name(conn, row["id"], canon)
            canonicalized += 1
    return canonicalized


def _fill_path_vendors(conn, want, all_roots) -> int:
    known_vendor_names = {v["name"] for v in db.list_vendors_reference(conn)}
    known_vendor_names.update(row["vendor"] for row in db.all_plugins(conn) if row["vendor"])
    path_vendor_filled = 0
    for row in db.all_plugins(conn):
        if not _analysis_wants(row, want) or row["vendor"]:
            continue
        vendor = vendor_org.vendor_from_path(row["host_path"], row["format"], known_vendor_names, all_roots)
        if vendor:
            db.fill_vendor_override(conn, row["id"], vendor, f"Installed inside its own {vendor} vendor subfolder (parent-folder fallback)")
            path_vendor_filled += 1
    return path_vendor_filled


def _apply_curated_scan_tags(conn, want) -> int:
    curated_tagged = 0
    for row in db.all_plugins(conn):
        if not _analysis_wants(row, want):
            continue
        hit = curated_catalog.lookup(row["format"], row["name"])
        if hit is None and row["format"] == "WAVES":   # a shell plugin is described like its bundle
            hit = curated_catalog.lookup("WAVES", waves.bundle_name(row["host_path"]))
        if hit is None:
            continue
        slugs, desc_es = hit
        db.set_description_es(conn, row["id"], desc_es)
        if not db.plugin_has_categories(conn, row["id"]) and not db.plugin_has_manual_categories(conn, row["id"]):
            db.set_plugin_categories(conn, row["id"], slugs, source="curated")
        curated_tagged += 1
    return curated_tagged


def _propagate_scan_tags(conn, want) -> int:
    all_rows = db.all_plugins(conn)
    by_name = dedup.group_by_name(all_rows)
    slug_map = db.category_slugs_by_plugin(conn)
    propagated = 0
    for row in all_rows:
        if not _analysis_wants(row, want) or row["id"] in slug_map or db.plugin_has_manual_categories(conn, row["id"]):
            continue
        for sib in dedup.siblings_of(row, by_name):
            if sib["id"] in slug_map:
                db.set_plugin_categories(conn, row["id"], slug_map[sib["id"]], source="propagated")
                propagated += 1
                break
    return propagated


def _apply_heuristic_scan_tags(conn, want) -> int:
    heuristic_tagged = 0
    for row in db.all_plugins(conn):
        if not _analysis_wants(row, want) or db.plugin_has_categories(conn, row["id"]):
            continue
        slugs = categorizer.categorize_name(row["name"])
        if slugs:
            db.set_plugin_categories(conn, row["id"], slugs, source="heuristic")
            heuristic_tagged += 1
    return heuristic_tagged


def _derive_scan_types(conn, want) -> int:
    slug_map = db.category_slugs_by_plugin(conn)
    trusted = db.category_slugs_by_plugin(conn, ("moduleinfo", "curated", "manual"))
    type_derived = 0
    for row in db.all_plugins(conn):
        if not _analysis_wants(row, want) or row["plugin_type_source"] == "manual":
            continue
        derived = _derived_scan_type(row, slug_map, trusted)
        if derived is not None:
            db.set_plugin_type_derived(conn, row["id"], derived)
            type_derived += 1
    return type_derived


def refresh_guesses(conn, want) -> None:
    """Re-analyze: forget what the analysis passes guessed for these plugins (None = all), so the
    passes decide again. Never touches anything the owner or a file's own metadata set."""
    where, args = ("", ()) if want is None else (f" AND id IN ({','.join('?' for _ in want)})", tuple(want))
    conn.execute("UPDATE plugins SET vendor=NULL, vendor_source=NULL, vendor_note=NULL "
                 "WHERE vendor_source='inferred'" + where, args)
    conn.execute("UPDATE plugins SET vendor_note=NULL WHERE (vendor IS NULL OR vendor='') "
                 "AND vendor_note IS NOT NULL AND vendor_note!=''" + where, args)
    conn.execute("UPDATE plugins SET plugin_type='unknown', plugin_type_basis=NULL "
                 "WHERE COALESCE(plugin_type_source, '')!='manual' AND plugin_type_basis='categories'" + where, args)
    cat_where = "" if want is None else f" AND plugin_id IN ({','.join('?' for _ in want)})"
    conn.execute("DELETE FROM plugin_categories WHERE source IN ('curated','propagated','heuristic')" + cat_where, args)


def run_scan(log=print, include_full_scan: bool = False) -> dict:
    global last_scan_finished
    with _scan_lock:
        try:
            return _run_scan(log, include_full_scan)
        finally:
            last_scan_finished = time.monotonic()


def _release_bogus_manual_names(conn) -> int:
    """A 'manual' name that was never typed by the owner (an old save re-sent the unchanged name)
    pins a wrong scan name. Evidence: one name shared by 3+ VST3 files with different file names.
    Those rows go back to scan-named, so the next scan gives them their own name."""
    names = {r[0] for r in conn.execute("SELECT name FROM plugins WHERE name_source='manual' AND format='VST3'")}
    bogus = []
    for name in names:
        files = {Path(h[0]).stem.lower() for h in conn.execute(
            "SELECT host_path FROM plugins WHERE name=? AND format='VST3'", (name,))}
        if len(files) >= 3:
            bogus.append(name)
    n = 0
    for name in bogus:
        n += conn.execute("UPDATE plugins SET name_source='scan' WHERE name=? AND name_source='manual' AND format='VST3'", (name,)).rowcount
    return n


def refresh_catalog_if_needed(log=print) -> dict | None:
    """Once per scanner.CATALOG_RULES_VERSION: an upgraded install still holds rows named by the old
    identity rules, and the folder watcher only scans when folders change. Runs one full run_scan
    (same lock as a user scan, so never concurrent with one; manual/user names stay, see db upsert),
    then stores the version. A crash or failure stores nothing, so it runs again next start.
    Returns the scan summary, or None when nothing was needed."""
    db.init_db(DB_PATH)
    with db.connect(DB_PATH) as conn:
        try:
            stored = int(db.get_setting(conn, scanner.CATALOG_RULES_SETTING, "0") or 0)
        except ValueError:
            stored = 0
        if stored >= scanner.CATALOG_RULES_VERSION:
            return None
        if not conn.execute("SELECT 1 FROM plugins LIMIT 1").fetchone():
            # A new install has nothing to correct: its first scan already uses the current rules.
            db.set_setting(conn, scanner.CATALOG_RULES_SETTING, str(scanner.CATALOG_RULES_VERSION))
            return None
    log("Updating the plugin catalog to the new detection rules")
    with db.connect(DB_PATH) as conn:
        _release_bogus_manual_names(conn)
    summary = run_scan(log=log)
    with db.connect(DB_PATH) as conn:
        db.set_setting(conn, scanner.CATALOG_RULES_SETTING, str(scanner.CATALOG_RULES_VERSION))
    log("Plugin catalog updated to the new detection rules")
    return summary


def _read_class_info(log) -> None:
    """Reads the VST3 factory info of every plugin not read yet (host workers, 4 at a time, cached by
    file signature), before the scan opens its catalog transaction: a first run can take minutes."""
    from app import vst3_classinfo
    with db.connect(DB_PATH) as conn:
        db.seed_scan_roots(conn)
        roots = db.scan_roots_as_objects(conn)
    paths = [p for root in roots for p in scanner.class_info_candidates(root) if not vst3_classinfo.is_cached(p)]
    if not paths:
        return
    step = max(1, len(paths) // 20)

    def progress(done, total):
        if done == total or done % step == 0 or done == 1:
            log(f"Reading plugin info ({done}/{total})")

    vst3_classinfo.read_many(paths, progress=progress)


def _run_scan(log, include_full_scan: bool) -> dict:
    db.init_db(DB_PATH)
    _read_class_info(log)
    with db.connect(DB_PATH) as conn:
        db.seed_categories(conn)
        db.seed_vendors(conn)
        db.seed_plugin_types(conn)

        scan_id = db.start_scan(conn)
        # Plugin ids only grow (AUTOINCREMENT never reuses one), so whatever this scan adds gets
        # an id above this: that's the "new" count (the UI shows them first, see app.js).
        max_id_before = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM sqlite_sequence WHERE name='plugins'").fetchone()[0]

        reconciled = db.reconcile_missing_quarantine(conn)
        if reconciled:
            log(f"Reconciled {reconciled} quarantine entrie(s) whose file was removed outside the app "
                f"(see the log file for detail on which)")

        oos_reconciled = db.reconcile_missing_out_of_scope(conn)
        if oos_reconciled:
            log(f"Removed {oos_reconciled} out-of-scope entrie(s) whose file was deleted directly, outside the app")

        fl_root = db.get_setting(conn, "fl_plugin_db_root", FL_PLUGIN_DB_ROOT)
        fl_index = fl_database.build_index(fl_root)
        log(f"FL Studio plugin database: {len(fl_index['by_path'])} entries for name cross-reference"
            if fl_index["by_path"] else "FL Studio plugin database not mounted/found — skipping name cross-reference")

        db.seed_scan_roots(conn)
        all_roots = db.scan_roots_as_objects(conn)
        custom_count = sum(1 for r in db.list_scan_roots(conn, enabled_only=True) if r["source"] != "builtin")
        if custom_count:
            log(f"Owner-added/edited scan paths (see the Configuration tab): {custom_count}")

        ignored_paths = db.ignored_plugin_host_paths(conn)
        ignored_count = 0
        fl_cloud_paths = db.fl_cloud_host_paths(conn)

        pro_tools = pro_tools_present(conn)
        found = 0
        flagged = 0
        fl_name_fixed = 0
        per_root = []
        seen_host_paths = set()
        from app import plugin_locations
        plugin_locations.seed(conn)
        _list_waves_shells(all_roots, log)
        scanned_roots = [(root, scanner.scan_root(root)) for root in all_roots]
        relocated = plugin_locations.reconcile(conn, [rec for _, records in scanned_roots for rec in records
                                                      if rec['host_path'].lower() not in ignored_paths])
        if relocated:
            log(f"Updated {relocated} relocated plugin(s), preserving metadata and pictures")
        found, flagged, fl_name_fixed, ignored_count = _store_scanned_roots(conn, scanned_roots, ignored_paths, fl_index, fl_cloud_paths, seen_host_paths, per_root, log)
        # A new Waves variant starts with no picture: it no longer inherits its bundle's.
        apply_aax_rule(conn, pro_tools)
        plugin_locations.recover_pictures(conn)
        if fl_name_fixed:
            log(f"FL Studio cross-reference: corrected {fl_name_fixed} plugin name(s) our own metadata got wrong")
        if ignored_count:
            log(f"Skipped {ignored_count} plugin(s) the owner marked ignored (Configuration tab's \"Ignored plugins\")")

        # Plugins currently sitting in unresolved quarantine aren't "seen" here
        # (their file is in data/quarantine/, not its original location) but
        # aren't stale either — protect them from removal (see db.py docstring).
        protected = db.quarantined_host_paths(conn)
        # Researched data of plugins about to go is kept (Database > Metadata) and given back when a
        # plugin returns: reinstalled at the same path, or moved (same name and format).
        archived = metadata_archive.archive_missing_plugins(conn, seen_host_paths | protected)
        removed = db.remove_stale_plugins(conn, seen_host_paths | protected)
        restored = metadata_archive.restore_plugins(conn)
        if archived or restored:
            log(f"Metadata: kept {archived} removed plugin(s)' researched data, restored {restored} returning plugin(s)'")
        db.sync_plugin_vendor_info(conn)
        if removed:
            log(f"Removed {removed} plugin(s) no longer found on disk "
                f"(cascades to clean up any of their pending/quarantined actions too)")

        analysis = analyze(conn, None, False, all_roots, log)
        vendor_filled = 0  # vendor names now come from AI research (AI tab), not an installer archive
        enrich_result = analysis["enrich"]
        heuristic_tagged = analysis["heuristic_tagged"]

        pruned = db.prune_now_cataloged_out_of_scope(conn)
        if pruned:
            log(f"Out of scope: removed {pruned} entrie(s) that are now properly cataloged "
                f"(e.g. after \"Add path to scope\")")

        _scan_outside_roots(conn, include_full_scan, all_roots, log)

        db.finish_scan(conn, scan_id, roots_count=len(all_roots), found_count=found, flagged_count=flagged)
        rows = db.all_plugins(conn)
        cat_map = db.category_tags_by_plugin(conn)
        still_missing_vendor = sum(1 for r in rows if not r["vendor"])
        new_plugins = sum(1 for r in rows if r["id"] > max_id_before)
        metadata_archive.restore_vendors(conn)
        metadata_archive.archive_unused_vendors(conn)
        metadata_archive.restore_categories(conn)
        metadata_archive.archive_unused_categories(conn)
        db.prune_unused_reference(conn)
        proposed_quarantine = 0
        if suggest_obsolete(conn):
            proposed_quarantine = _propose_superseded(conn)
        if proposed_quarantine:
            log(f"Proposed quarantine for {proposed_quarantine} older or lower-ranked copy(ies). Review them in the Actions tab.")

    report.write_database_md(rows, cat_map, DATABASE_MD_PATH)

    summary = {
        "found": found,
        "new": new_plugins,
        "removed": removed,
        "flagged": flagged,
        "vendor_filled_installer": vendor_filled,
        "vendor_filled_research": enrich_result["filled"],
        "vendor_ambiguous": enrich_result["ambiguous"],
        "category_heuristic_tagged": heuristic_tagged,
        "still_missing_vendor": still_missing_vendor,
        "per_root": per_root,
    }
    log(f"\nScanned {found} plugin(s), {new_plugins} new, {flagged} flagged for review.")
    log(f"Still missing vendor: {still_missing_vendor}")
    log(f"DB: {DB_PATH}")
    log(f"Report: {DATABASE_MD_PATH}")
    return summary


def _scan_outside_roots(conn, include_full_scan, all_roots, log):
    out_of_scope_found = 0
    if include_full_scan:
        log("\nFull C:\\ scan requested — this is much slower than the targeted scan above, "
            "walking the whole drive through the same Docker bind-mount bottleneck (see AGENTS.md).")
        known_paths = db.known_plugin_host_paths(conn)
        known_root_paths = {r.host_path.lower() for r in all_roots}
        ignored_folder_paths = {row["host_path"].lower() for row in db.list_ignored_scan_folders(conn)}
        for item in full_scan.scan_full_c(known_root_paths, ignored_folder_paths):
            if item["host_path"].lower() in known_paths:
                continue  # already properly cataloged — not "out of scope"
            db.upsert_out_of_scope(conn, item["host_path"], item["name"], item["format_guess"], item["size_bytes"])
            out_of_scope_found += 1
        log(f"Full C:\\ scan: found {out_of_scope_found} plugin-like file(s) outside the known scan directories")
    return out_of_scope_found


def _store_scanned_roots(conn, scanned_roots, ignored_paths, fl_index, fl_cloud_paths, seen_host_paths, per_root, log):
    found = flagged = fl_name_fixed = ignored_count = 0
    for root, records in scanned_roots:
        for rec in records:
            if rec["host_path"].lower() in ignored_paths:
                # Owner explicitly ignored this exact plugin (Browse
                # tab's "Ignore" button) — skip it entirely: not
                # upserted, not FL-cross-referenced, not counted. Not
                # adding it to seen_host_paths also means
                # remove_stale_plugins() below cleans up its catalog row
                # if one still exists from before it was ignored.
                ignored_count += 1
                continue
            _plugin_id, name_fixed = _store_record(conn, rec, fl_index, fl_cloud_paths)
            fl_name_fixed += name_fixed
            seen_host_paths.add(rec["host_path"])
            found += 1
            if rec["status"] != "ok":
                flagged += 1
        per_root.append({"format": root.format, "path": root.host_path, "count": len(records)})
        log(f"[{root.format}] {root.host_path}: {len(records)} plugin(s)")
    return found, flagged, fl_name_fixed, ignored_count
