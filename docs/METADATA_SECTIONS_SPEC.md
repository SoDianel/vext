# Actions > Metadata: five sections, filters and re-do actions (spec)

Status: implemented in the working tree of `fix/native-preset-dialog` (2026-11-10).
The section UI lives in `app/static/js/metadata.js`; shared forms and the picker remain in `app.js`.
Compatibility review endpoints remain available; the Metadata screen uses the new endpoints.
The defaults in section 12 were used. Automated fixtures exercise the backend, and
`tools/tests/test_metadata_ui.mjs` checks the real page/routes in headless Chromium with fake AI/capture.
Installed-plugin acceptance remains opt-in; no real capture or AI investigation is started by migration.
Every statement about current behavior cites `file:line`; line numbers are from that tree and will drift as
the work lands, so search for the quoted function name when one no longer matches.

Terms used throughout:

- **Row**: one catalog plugin (`plugins` row), except in the Vendor section's *Vendors* view, where a row is
  one vendor name.
- **Waves variant**: a catalog row whose `host_path` is `<bundle>.bundle\<shell plugin name>`
  (`app/hosting/waves.py:76-89`). A **layout group** is the set of variants of one bundle path whose names
  differ only by the layout suffix (`waves._split`, `app/hosting/waves.py:133-137`: " Stereo", " Mono",
  " Mono/Stereo", " 5.0/5.1", ...). Example: `C1 comp Mono`, `C1 comp Stereo`, `C1 comp Mono/Stereo`.
- **Disk key** of a row: `waves.bundle_path(host_path).lower()` for `format == 'WAVES'`, else
  `host_path.lower()`.
- **Picture key**: `sha1(host_path.lower())[:16]`, the file `IMAGES_DIR/<key>.png`
  (`app/plugin_host.py:240-243`, duplicated in `app/fl_reorganize.py:171-179`).
- **Owner-chosen picture**: one the owner explicitly set (Playground "Set as plugin picture", Apply of a
  candidate, a pasted link, a crop). Defined by the new `picture_meta.owner_set` column (section 5.6).

---

## 1. Summary and goals / non-goals

### Goals

1. Replace the seven Metadata chips (`app/static/index.html:352-361`) with **five sections**: Vendor, Type,
   Categories, Links, Pictures. Missing / Inferred / Ambiguous stop being separate lists and become
   **filters** inside a section, next to other filters that the data model supports (section 3).
2. Add four **re-do verbs**, each usable on **one row, the selected rows, everything listed (filter +
   search), or everything in the section**:
   - **Re-scan**: read the plugin file(s) from disk again, no AI, then re-analyze those rows.
   - **Re-analyze**: recompute locally derived data (vendor overrides and folder fallback, curated /
     propagated / heuristic categories, derived type, picture provenance), no disk read of plugins, no AI.
   - **Re-investigate**: ask the AI (and, for pictures, VEXT's own page reader) again, including for rows
     that already have a value. Produces suggestions only.
   - **Re-capture** (Pictures only): take the picture of the plugin's window again (or its VST3 snapshot)
     and replace the current picture, with a backup.
3. Fix the **Waves pictures defect**: every variant was given its bundle's single picture
   (`app/scan_service.py:274-278`, `app/plugin_locations.py:38-51`). Mark those pictures as *carried over*,
   stop creating them, and give a one-time repair (re-capture them, or remove them) per plugin, selected
   or all.
4. Fix the **Waves size defect**: only the first variant of a bundle carries `size_bytes`
   (`app/hosting/waves.py:211-213, 240`). Every variant shows its bundle's size; totals count each bundle
   once.
5. Keep the product principles: propose-then-apply, manual edits never overwritten unless the owner says so,
   AI cost stated in every confirmation, background jobs polled, English UI, theme variables, no focus
   stealing, and job state that survives a restart.

### Non-goals

- No change to how a full scan discovers, adds or removes plugins (`scan_service.run_scan`), other than
  (a) no more copying of a bundle's picture to its variants and (b) the extraction of its analysis passes
  into a reusable function with identical results (section 5.4).
- No new AI prompts beyond small hints (Waves bundle name). No change to `codex_research` answer schemas.
- No link health checking (HEAD requests to stored links). See Open question Q7.
- No change to FL Studio's database unless the owner presses a button (thumbnail refresh is offered, never
  automatic).
- Not touching the Pending / Cleanup / Organize groups.

---

## 2. Current-state audit

### 2.1 Navigation and counts

- Actions has four groups; Metadata is `ACTION_GROUPS[3]` (`app/static/app.js:632`). Its sub-tabs are
  `METADATA_CHIPS = ['vendor','inferred','ambiguous','type','categories','links','picture']`
  (`app/static/app.js:633`), remembered in `localStorage['pa-metadata-chip']` (`app.js:638, 644-645`), and
  opened with `navigate('actions', {group:'metadata', chip})` (`app.js:640-676`). The Dashboard links into
  them with the same `chip` param (`app/static/js/dashboard.js:83-88`); so does the plugin sheet
  (`app.js:1899-1901`).
- Chip markup: `app/static/index.html:351-424` (one `.metadata-pane[data-chip]` per chip, each with
  `#review-<tab>-toolbar` and `#review-<tab>-list`; Pictures also has `#pic-capture`; Vendor also has the
  `#review-vendor-sites` subsection, `index.html:367-376`).
- Counts: `loadStats()` (`app.js:1009-1048`) reads `/api/stats` and `/api/review-summary`; each
  `[data-count]` element shows `c[key]`. The Metadata group count is the sum of every chip except picture
  (`app.js:1030-1032`). **Defect**: `vendor` (no vendor) already includes the ambiguous rows (both are
  `not r["vendor"]`, `app/review.py:57-58` vs `app/web.py:223`), so ambiguous plugins are counted twice in
  the Metadata badge and the sidebar badge (`app.js:1041-1043`).
- `/api/review-summary` (`app/review.py:233-251`) computes `{total, pending}` per kind with `_is_member`
  (`review.py:53-66`) plus `vendor_sites`.

### 2.2 Lists and their membership rules

`REVIEW` config (`app.js:4481-4488`) maps each tab to a review kind and an ai_batch target:

| Tab | Kind (`/api/review/{kind}`) | Membership (`review._is_member`, `review.py:53-66`) | AI target |
|---|---|---|---|
| vendor | `vendor` | `not vendor` (includes ambiguous) | `vendor` |
| inferred | `inferred_vendor` | `vendor_source == 'inferred' and vendor` | `confirm_vendor` |
| ambiguous | `/api/ambiguous` (`web.py:2047-2051`) | `not vendor and vendor_note` | none (only "Fix vendor", `app.js:2451-2469`) |
| type | `type` | `not plugin_type or plugin_type == 'unknown'` | `types` |
| categories | `categories` | no `plugin_categories` row | `categories` |
| links | `links` | any link empty and its `no_*` flag 0 | `links` |
| picture | `picture` (`_picture_list`, `review.py:168-192`) | `status == 'ok'` and no picture file | `image` |

All lists start from `db.catalog_plugins` (`app/db.py:1336-1341`: every row, AAX hidden unless Pro Tools is
present). Quarantined rows are still in `plugins` and are listed. Ignored plugins are not in `plugins` at all
(`scan_service.py:255-263`), so they never appear.

Each list row (`reviewRowHtml`, `app.js:4606-4649`; `pictureRowHtml`, `app.js:4994-5039`) shows name,
format, vendor line, path, the waiting suggestion (`reviewSuggestionHtml`, `app.js:4579-4604`), an
"Investigated <date>: nothing more found" line from `investigation_attempts`, and buttons (Apply / Discard /
Confirm / Set type / Edit / Enter manually / Investigate / Details / the row menu). Search is client-side over
`name vendor host_path` (`reviewVisibleRows`, `app.js:4690-4695`). The Pictures list adds a `pic-show`
select (`PIC_SHOW`, `app.js:4917-4923`: All / Pictures found / Can't open here / Capture failed / Can be
captured).

Selection (added this week): `reviewPicked[tab]` Sets (`app.js:4495-4497`), checkbox per row (`pickBox`),
"Select listed" toggles every visible row (`selectListed`, `app.js:4788-4795`), "Investigate selected (N)"
(`investigateSelected`, `app.js:4771-4786`). Rows that leave the list on reload leave the selection
(`app.js:4733-4734`). No shift-range or keyboard selection.

### 2.3 Jobs

- **AI batches** (`app/ai_batch.py`): targets `metadata, links, categories, types, vendors, vendor,
  confirm_vendor, image` (`ai_batch.py:41`). Up to `MAX_BATCHES = 6` at once (`:38`), each with its own Stop
  via `ai_agents.CancelScope` (`:173, 334-341`); an item already queued in a running batch of the same target
  is left out of a new one (`_claimed`, `:272-279`). Selection: `needing_items` = `_WHERE[target]` (what the
  target is missing) `+ _UNANSWERED` (no waiting answer) (`:54-107, 116-128`); `selected_items(ids)`
  (`:143-156`) returns, for explicit ids, **only the ids that are still missing**
  (`needing_items(..., include_answered=True)`), and for a group run the missing ones not yet attempted.
  State is in memory only (`_batches`, `:184`; docstring `:24-25`). Status is polled via `GET /api/ai/batch`
  (`web.py:2606-2608`) by `refreshBatch` every 1.2 s while running (`app.js:5624-5642`), painted per target
  (`batchTargets`/`paintBatch`/`paintBatchRows`, `app.js:5548-5619`).
- **Capture job** (`app/plugin_host.py:1737-2195`): one global job (`_pictures`), `PICTURE_JOBS = 2` lanes
  (`:1732`), never two plugins of one vendor key at once and every Waves plugin shares the key `"waves"`
  (`_vendor_key`, `:1791-1796`), fastest-loading first (`_picture_order`, `:1799-1810`). A VST3 bundle's own
  snapshot is used instead of opening it when it ships exactly one (`vst3_snapshot`, `:1826-1853`;
  `_use_snapshot`, `:1856-1880`; `_picture_one`, `:2071-2073`). Starting while a job runs returns the running
  job and silently ignores the new request (`pictures_start`, `:2099-2101`). Results persist in
  `cache/hosting/picture-capture.json` (`_record_picture`, `:1767-1781`); job progress does not. Endpoints:
  `POST/GET/DELETE /api/pictures/capture` (`web.py:1428-1461`). The backend already supports
  `only_missing: false` ("every one of them again, replacing their pictures", `web.py:1342-1344`), but the
  UI always sends `only_missing: true` (`startCapture`, `app.js:5280-5304`), and with `only_missing: true`
  rows that already have a picture are dropped even when their ids are given (`web.py:1440-1445`).
- The capture worker writes **straight onto the plugin's picture file** (`_capture_one`: `target =
  image_path(...)`, `--capture target`, `plugin_host.py:1962, 1970-1974`); the snapshot path does the same
  (`:1870-1874`). There is no backup of the picture being replaced.

### 2.4 Apply, discard, manual edits

- `POST /api/review/{kind}/apply|discard` (`review.py:296-355`) act only on rows that are **still members**
  of that list (`_targets`, `review.py:261-272`). A suggestion for a plugin that has meanwhile left the list
  (the owner typed the value, a scan filled it) can never be applied or discarded from the UI and lingers in
  `enrichment_suggestions` forever.
- Applying goes through `db.update_plugin_manual` (`db.py:530-575`), which marks `vendor_source='manual'` /
  `plugin_type_source='manual'` / `name_source='manual'`, or `db.set_plugin_categories_manual`
  (`db.py:577-578`, source `'manual'`). Scans protect those (`upsert_plugin` CASE clauses,
  `db.py:713-726`; category passes skip manual, `scan_service.py:126, 353, 366`). Links have no source
  column; scans never write links (only `metadata_archive.restore_plugins` refills them).
- Picture Apply (`pictures.apply_suggestion`, `app/pictures.py:546-571`) **refuses to replace an existing
  picture** unless the candidate's origin is the owner's own link (`review.py:287-288`,
  `pictures.py:558-559`). So a plugin with a wrong carried-over picture cannot get a web picture through
  Apply at all.
- `upsert_enrichment_suggestion` keeps an earlier value for any field the new answer leaves empty
  (`db.py:1102-1115`), so asking the same question again never clears the previous answer.

### 2.5 Pictures and Waves

- Waves bundles become one row per shell plugin (`waves.expand_records`, `app/hosting/waves.py:209-241`,
  called by `scanner.scan_root`, `app/scanner.py:296-298`). Only the first variant gets `size_bytes`
  (`waves.py:240`), all others 0.
- After storing records, the scan copies the bundle's old picture to every variant that has none
  (`scan_service.py:274-278` -> `plugin_locations.copy_picture`, `plugin_locations.py:38-51`). The copy uses
  `shutil.copy2` (mtime preserved) and duplicates the bundle's `picture_meta` row if it had one. When the
  bundle's picture had no `picture_meta` row, the copies have none either, so `pictures.picture_info`
  reports them as `source: 'capture'` (`pictures.py:204-215`): indistinguishable from a picture the owner
  captured by hand.
- `picture_meta` (`db.py:1625-1633`) records only `source` (`web` / `auto-capture`; no row = capture), URLs,
  mtime. There is no provenance, no owner flag, no hash.
- FL Database thumbnails: VEXT writes `<stem>.png` + hidden `.nfo` beside each `.fst`, marked with
  `VEXT-Picture = "<picture key>:<mtime_ns>@<height>"` (`fl_reorganize.py:59-72, 146-168, 209`). `place()`
  refreshes a VEXT-marked thumbnail when the source picture's key or mtime changed and backs up any other
  thumbnail before replacing it (`_Pictures`, `fl_reorganize.py:187-242`). Thumbnails are only written by
  explicit FL Database actions (`fix_pictures`, `fix_all_pictures`, apply, add-detected;
  `fl_reorganize.py:671-765`, `web.py:3195-3230`). `inventory()` counts `can_add_picture` (VEXT has a
  picture and the thumbnail is not VEXT's, `fl_reorganize.py:618`) but has no notion of a VEXT thumbnail
  that is now stale or whose VEXT picture was removed. Waves `.fst` entries are matched to the variant row
  by shell version + name (`fl_records.match`, `app/fl_records.py:111-125`), so each FL Waves thumbnail
  shows that variant's (today: carried-over) picture.
- Deleting a picture (`DELETE /api/plugins/{id}/image`, `web.py:1242-1245`) removes the file and its
  variants with no backup.

### 2.6 Other facts the design relies on

- Waves rows: `vendor='Waves Audio'`, `vendor_source='default'`, `version` = the "Plug-Ins Vxx" folder name,
  no categories from disk (`scanner._process_waves_bundle`, `scanner.py:159-172`); type = the Waves root's
  default `effect` (`app/config.py:223`; `scanner._derive_type`, `scanner.py:50-56`); categories and Spanish
  description come from `curated_catalog.WAVES` by bundle name (`scan_service.py:344-356`,
  `curated_catalog.py:605-610`); FL's lookup only confirms the Waves version and reports vendor `"Waves"`
  (`fl_database.py:200-214`); a variant is never proposed for quarantine (`dedup.py:151-152`). A variant
  opens through its WaveShell by its own name (`plugin_host.launch_target`, `plugin_host.py:1275-1281`), so
  per-variant capture works today.
- FL native roots default to `effect` / `synth` by their Effects / Generators folder (`config.py:192, 194`).
- `plugin_type` is derived from categories only when unknown and never on manual rows
  (`scan_service.py:390-403`, `db.set_plugin_type_derived`, `db.py:1230-1235`). There is no record of *why* a
  type is what it is.
- FL's own vendor guess (`ps_file_vendorname_0`) is read into the FL index (`fl_database.py:167`) but not
  stored on the plugin.
- `investigation_attempts(target, item_key, attempted_at)` (`db.py:1561-1567`) marks what a group run skips.
- The folder watcher snapshots `IMAGES_DIR` recursively for `.png` changes and bumps its sequence number
  (`plugin_watch._resources`, `plugin_watch.py:228-249`): anything VEXT writes under `IMAGES_DIR` triggers a
  UI refresh. Scans are serialized by `scan_service._scan_lock` (`scan_service.py:33, 193-199`); the watcher's
  automatic scan uses the same `run_scan` (`plugin_watch.py:169-185`).
- **Latent bug**: in `ai_batch._research_one` the database write after a successful AI answer
  (`ai_batch.py:252-257`) is outside the `try`; if the plugin was deleted meanwhile (a scan), the FK insert
  raises inside the thread pool and the item stays `running` forever.
- **Inconsistency**: AI selection uses `status = 'ok'` and does not hide AAX (`ai_batch.py:43-44`), while the
  lists show flagged rows and hide AAX without Pro Tools. A flagged row's "Investigate" silently queues 0
  items ("Nothing is missing for this investigation.", `ai_batch.py:310-312`).

### 2.7 Gaps against the request

| Requested | Today |
|---|---|
| Five sections | Seven chips, Ambiguous is a separate read-only list, vendor sites hide inside Missing vendor |
| Filters per section (missing / inferred / ambiguous / others) | One fixed rule per list; only Pictures has a sub-filter |
| Re-scan one / selected / all | Only the full Scan; `catalog_one` exists but un-ignores and is not exposed per row (`scan_service.py:159-186`) |
| Re-analyze | Only as part of a full scan, and its passes only fill blanks |
| Re-investigate rows that have a value | Impossible: `selected_items(ids)` drops ids that aren't missing (`ai_batch.py:146-148`) |
| Re-capture rows that have a picture | Impossible from the UI (`only_missing: true` always, `app.js:5282`); Apply refuses to replace (`pictures.py:558-559`) |
| Identify and redo inherited Waves pictures | Not identifiable (no provenance); no bulk replace path |
| "Everything listed" without sending thousands of ids | Every action sends explicit ids |
| Survive restarts | AI batch and capture job progress are memory only |

---

## 3. Information architecture

### 3.1 Layout

Metadata keeps its place as the fourth Actions group. Inside it:

1. **Section switcher** (segmented control, `.segmented`, `role="tablist"`): Vendor, Type, Categories,
   Links, Pictures. Each shows its *attention count* (definitions per section below) in a `.seg-count`, plus a
   small dot when suggestions are waiting.
2. **Filter chips** (`.chip-row`, `role="tablist"`, one active): the section's filters with their counts.
3. **Toolbar**: search, section-specific secondary selects, selection controls, the four verb menu buttons
   (only those that apply), Apply / Discard waiting, "Investigate N new with AI".
4. **Activity strip**: every running or recently finished job that concerns this section (AI batches,
   capture job, local jobs), each with progress and Stop.
5. **List**.

The Vendor section has a second-level segmented control **Plugins | Vendors** (3.3.6). The existing
"Vendor websites and status" list becomes the *Vendors* view: it is about vendors, not plugins, and needs its
own rows, filters and actions; keeping it under Vendor keeps the mental model ("everything about who makes
it").

### 3.2 Common rules for every plugin section

- **Base set** `B`: `db.catalog_plugins(conn)` (AAX hidden without Pro Tools, as today). Quarantined rows stay
  in `B` with a "In quarantine" badge (they are cataloged); flagged rows (`status != 'ok'`) stay with their
  status badge.
- **Search** `q`: case-insensitive substring of `f"{name} {vendor or ''} {host_path}"`, identical to
  `reviewVisibleRows` today (`app.js:4691-4694`). The server implements the same function
  (`metadata_sections.matches(row, q)`) so that scope `listed` resolves to exactly the rows the owner sees.
- **Default sort**: `normalized_name, format` (the `all_plugins` order, `db.py:1347`). A Sort select offers:
  Name (default), Vendor, Format, Last investigated (newest first, never-investigated last), Waiting first.
- **Default filter** per section: the first filter in the section's *default order* whose count is > 0, else
  `all`. The owner's last pick per section is remembered (`localStorage['pa-meta-filter-<section>']`) and
  wins while its count is > 0.
- Filters are mutually exclusive as *views*, but a row may match several filters (a row can be Inferred and
  have a suggestion waiting). Chip counts count rows matching that filter. Attention counts are defined so a
  row is never counted twice within a section.
- Notation in the tables: `E` = the plugin's `enrichment_suggestions` row (may be absent);
  `A(t)` = `investigation_attempts` row for target `t` and this plugin id; `blank(x)` =
  `COALESCE(x,'') = ''`.

### 3.3 Section definitions

#### 3.3.1 Vendor (Plugins view)

Row: one plugin. Shows: name, format, FL Cloud badge, current vendor with a **source badge**
(`vendor_source`: moduleinfo/binary -> "From the file"; installer -> "From the installer"; default ->
"Set by format" (Waves, FL native); inferred -> "Inferred" + `vendor_note`; manual -> "Your edit"; NULL /
'scan' -> none), FL's vendor when known and different (new `fl_vendor`, 5.6), path, waiting suggestion,
last investigation line, row error.

| Filter (key) | Definition | Notes |
|---|---|---|
| Missing (`missing`) | `blank(vendor) AND blank(vendor_note)` | No longer includes ambiguous rows |
| Ambiguous (`ambiguous`) | `blank(vendor) AND NOT blank(vendor_note)` | Set only by `enrichment.AMBIGUOUS` via `db.mark_vendor_ambiguous` (`enrichment.py:123-141, 171-173`; `db.py:1326-1333`) |
| Inferred (`inferred`) | `NOT blank(vendor) AND vendor_source = 'inferred'` | Same as `review._is_member('inferred_vendor')` |
| Suggestion waiting (`waiting`) | `E` exists `AND NOT blank(E.vendor) AND NOT (vendor_source = 'manual' AND lower(E.vendor) = lower(vendor))` | Includes "AI confirms" answers on inferred rows |
| FL disagrees (`fl_differs`) | `format != 'WAVES' AND NOT blank(fl_vendor) AND NOT blank(vendor) AND norm(canonicalize(fl_vendor)) != norm(vendor)` | `norm` = `fl_database._norm_vendor` (`fl_database.py:195-196`); `canonicalize` = `vendors_catalog.canonicalize` (`vendors_catalog.py:61-64`). Count is 0 until the first scan after migration fills `fl_vendor` |
| Nothing found (`nothing_found`) | row in Missing ∪ Ambiguous with `A('vendor')`, or in Inferred with `A('confirm_vendor')`, and not in Waiting | |
| Your edits (`manual`) | `vendor_source = 'manual'` | |
| All (`all`) | `B` | |

Default order: missing, ambiguous, inferred, waiting, fl_differs. Attention count:
`|missing| + |ambiguous| + |inferred|` (disjoint by definition).

Missing rows whose `fl_vendor` is known show "FL Studio says: <X>" and a **Use <X>** button (manual edit,
same path as Enter manually). The toolbar offers **Use FL Studio's vendor (N)** for the listed Missing rows
that have one (one confirm, no AI).

#### 3.3.2 Vendor (Vendors view)

Row: one vendor name from the same union as `_WHERE['vendors']` (`ai_batch.py:83-92`): names in `vendors`
plus vendors of ok plugins. Shows what `vendorSiteRowHtml` shows today (`app.js:5414-5445`): links, status,
plugin count, waiting answer, last investigation.

| Filter | Definition |
|---|---|
| Incomplete (`incomplete`) | the `_WHERE['vendors']` condition (no status, or a link neither set nor marked none) |
| Waiting (`waiting`) | a `vendor_suggestions` row exists |
| Nothing found (`nothing_found`) | Incomplete, `A('vendors')` exists for the name, not Waiting |
| Closed (`closed`) | `vendors.status IN ('deprecated','down')` |
| All (`all`) | the whole union |

Default order: waiting, incomplete. Not part of the section's attention count (vendors are not plugins);
its own count shows on the "Vendors" toggle. Verbs: Re-investigate only (target `vendors`).

#### 3.3.3 Type

Row: one plugin. Shows the current type with a **basis badge** from the new `plugin_type_basis` (5.6):
moduleinfo -> "From the file"; fl_folder -> "From FL's folder"; root_default -> "Folder default" (inferred);
categories -> "From its categories" (inferred); manual -> "Your choice". Plus `fl_type` when known.

| Filter | Definition |
|---|---|
| Missing (`missing`) | `blank(plugin_type) OR plugin_type = 'unknown'` |
| Inferred (`inferred`) | not Missing `AND plugin_type_source != 'manual' AND plugin_type_basis IN ('root_default','categories')` |
| Conflicting (`conflicting`) | not Missing `AND ( (NOT blank(fl_type) AND fl_type != plugin_type) OR (plugin_type = 'synth' AND has categories AND no slug LIKE 'instrument%') OR (plugin_type = 'effect' AND any slug LIKE 'instrument%') )` |
| FL knows (`fl_knows`) | Missing `AND NOT blank(fl_type)` |
| Suggestion waiting (`waiting`) | `NOT blank(E.plugin_type) AND E.plugin_type != COALESCE(plugin_type,'')` |
| Nothing found (`nothing_found`) | Missing, `A('types')`, not Waiting |
| Your choices (`manual`) | `plugin_type_source = 'manual'` |
| All (`all`) | `B` |

Default order: missing, conflicting, waiting, inferred. Attention: `|missing| + |conflicting|` (disjoint:
conflicting requires a known type). The toolbar offers **Use FL Studio's type (N)** for listed rows with
`fl_type` that are Missing or Conflicting (one confirm, manual edit like the per-row "Set type", no AI). The
per-row "Set type: <fl_type> / Effect / Synth" buttons stay (`app.js:4622-4626`).

#### 3.3.4 Categories

Row: one plugin. Shows its categories with their source (moduleinfo "From the file", curated "VEXT
catalog", propagated "From another format", heuristic "Guessed from the name", manual "Your choice"); the
existing `.tag.heuristic` style marks guesses.

| Filter | Definition |
|---|---|
| Missing (`missing`) | no `plugin_categories` row |
| Inferred (`inferred`) | has categories AND none with `source IN ('moduleinfo','curated','manual')` (all are `heuristic`/`propagated`) |
| Non-standard (`nonstandard`) | any category slug `LIKE 'custom:%'` (vendor-made strings, `db.py:588-598`) |
| Suggestion waiting (`waiting`) | `NOT blank(E.categories)` |
| Nothing found (`nothing_found`) | Missing, `A('categories')`, not Waiting |
| Your choices (`manual`) | any category with `source = 'manual'` |
| All (`all`) | `B` |

Default order: missing, waiting, inferred. Attention: `|missing|` (unchanged meaning). Type/category
conflicts are shown in Type only, to avoid counting one problem in two sections.

#### 3.3.5 Links

Row: one plugin. Shows `linkChips` (`app.js:4547-4553`). Secondary select **Link: Any / Store / KVR /
Equipboard** (`L`), default Any; it narrows Missing, None marked and Complete.

| Filter | Definition (for each field f in L with flag n(f)) |
|---|---|
| Missing (`missing`) | any f: `blank(f) AND n(f) = 0` |
| Marked none (`none_marked`) | any f: `n(f) = 1` |
| Suggestion waiting (`waiting`) | `review._suggestion('links', E, row)` is non-null (`review.py:72-78`), or the row has relook differences (5.5.4) |
| Nothing found (`nothing_found`) | Missing, `A('links')`, not Waiting |
| Vendor closed (`vendor_closed`) | `vendor_status IN ('deprecated','down') AND (blank(kvr_url) AND no_kvr=0 OR blank(equipboard_url) AND no_equipboard=0)` |
| Complete (`complete`) | every f in L: `NOT blank(f) OR n(f) = 1` |
| All (`all`) | `B` |

There is no Inferred / Ambiguous filter for Links: links have no source column and scans never infer
them (2.4), so there is nothing to tell apart. Default order: missing, waiting. Attention: `|missing|` with
L = Any.

#### 3.3.6 Pictures

Row: one plugin. Shows the current thumbnail (or "No picture"), a **provenance badge** (5.6: own capture
"Captured", snapshot "VST3 snapshot", web "From <host>", owner "Your choice", layout "Same window as
<sibling>", bundle "Carried over from the bundle"), capture flags (can't open / last capture failed), waiting
candidates (`pictureCandidatesHtml`, `app.js:4961-4992`), last web search (`app.js:5000-5010`).

| Filter | Definition |
|---|---|
| Missing (`missing`) | no picture file (`pictures.has_picture`) |
| Carried over (`carried_over`) | picture exists AND `picture_meta.provenance = 'bundle'` and the meta row is current (mtime check of `picture_info`, `pictures.py:213`) |
| Duplicate (`duplicate`) | picture exists AND its `picture_meta.sha1` equals another catalog plugin's AND that plugin is not in the same layout group AND provenance != 'layout' |
| Pictures found (`waiting`) | a `picture_suggestions` row exists |
| Capture failed (`failed`) | `plugin_host.picture_capture_result(host_path)` is `{ok: false}` |
| Can't open here (`cant_open`) | `plugin_host.host_issue(row)` is not None |
| Nothing found online (`nothing_found`) | `picture_searches.found = 0` AND no `picture_suggestions` |
| Your choices (`manual`) | `picture_meta.owner_set = 1` |
| All (`all`) | `B` |

Secondary select **Source: Any / Captured / VST3 snapshot / From the web / Your choice / Shared layout /
Carried over** narrows any filter by `picture_meta.source`/`provenance`.

Default order: carried_over, missing, waiting. Attention: `|missing| + |carried_over|` (disjoint). The
Duplicate count needs `sha1` for every picture; until the one-time hash job finishes (5.7.3) the chip shows
"Duplicate …" with a spinner and count `null`.

### 3.4 Counts

- Section switcher counts and the Metadata group count come from a new `GET /api/metadata/summary`
  (5.2.1). Metadata group count = Vendor attention + Type `missing` + Categories attention + Links attention +
  Pictures `carried_over`. This fixes the ambiguous double count and keeps "a missing picture is cosmetic"
  (`app.js:1030-1031`) while counting carried-over pictures, which are wrong data. See Q1.
- Filter chip counts come with the list (`GET /api/metadata/{section}`), computed over `B` ignoring `q`
  (the search narrows the list, not the chip counts, as today the "N listed" badge does).
- Dashboard health keys (`web.py:290-300`) stay; `missing_vendor` uses the new Missing definition (no
  ambiguous) so the Dashboard and the chip agree.

---

## 4. Actions matrix

### 4.1 Verbs

| Verb | Applies to | What it does | AI | Disk |
|---|---|---|---|---|
| Re-scan | Vendor, Type, Categories | Reads each plugin file again exactly as a scan does (`scanner._process_entry` + `_store_record`), then Re-analyze on the same rows | No | Reads plugins |
| Re-analyze | Vendor, Type, Categories, Pictures | Recomputes derived data in *refresh* mode (5.4) for the rows; in Pictures: recomputes provenance, hashes and duplicates (5.7.3) | No | No plugin reads |
| Re-investigate | all five sections and the Vendors view | Runs the section's AI target again for the rows, including rows that already have a value; result = suggestion | Yes (Pictures: pages first, AI when needed or on redo) | Network |
| Re-capture | Pictures | Opens the plugin (or uses its VST3 snapshot) and replaces the picture, backing up the old one | No | Opens plugins |

Links have no Re-scan / Re-analyze: no link is read from a file or derived. Pictures have no Re-scan: the
only file-borne picture is the VST3 snapshot, which Re-capture already uses.

### 4.2 Scopes

| Scope | UI | Request `scope` |
|---|---|---|
| One row | row button or row menu | `{"kind":"ids","ids":[id]}` |
| Selected | verb menu "Selected (N)" | `{"kind":"ids","ids":[...]}` (selection is at most the listed rows) |
| Everything listed | verb menu "Everything listed (N)" | `{"kind":"filter","filter":"<key>","q":"<search>","sub":{...}}` |
| Everything in the section | verb menu "Everything in <Section> (N)" | `{"kind":"section"}` |

`sub` carries the secondary selects (`{"link":"kvr"}`, `{"source":"web"}`). The Vendors view uses the same
shapes with vendor names as ids.

### 4.3 Eligibility and skip rules (all verbs)

Every run first resolves the scope to rows, then removes ineligible rows, each with a reason the preview and
the result report as counts. Rules:

| Rule | Re-scan | Re-analyze | Re-investigate | Re-capture |
|---|---|---|---|---|
| Quarantined | skip "in quarantine" | run (data only) | skip in bulk; allowed for one row | skip "in quarantine" (host_issue code) |
| Flagged (`status != 'ok'`) | run (re-reading may clear the flag) | run | skip "flagged in the catalog" (AI targets use `status='ok'`, `ai_batch.py:43-44`) | skip (host_issue `flagged`) |
| Manual value for the section's field | run; manual value kept by `upsert_plugin` | run; manual value kept | **skip unless "Include my own edits" is ticked** (default off); a single row asks to confirm instead | owner-chosen picture: skip unless "Include pictures you chose" is ticked; a single row asks to confirm |
| Waves variant | per bundle (5.4.2) | yes | Vendor: skip "Waves plugins are always Waves Audio"; others yes | yes, layout sharing (7.4) |
| `vendor_source = 'default'` (Waves, FL native default) | yes | yes | Vendor: skip "vendor set by its format" | n/a |
| Already queued/running in a job of the same kind | skip "already in progress" (AI: `_claimed`, `ai_batch.py:272-279`) | same | same | same (enqueue dedups) |
| File missing on disk | fail "not found: the next scan removes it" | n/a | allowed | skip (host_issue `missing`) |
| Can't open here | n/a | n/a | n/a | skip with the host_issue reason |

### 4.4 Per section and verb

"Preserved" lists what the verb never changes. All four verbs leave `link_group`, secondary vendors, FL
Cloud marks and the metadata archive alone.

#### Vendor section

| Verb | Recomputed | Preserved | Pending suggestions | Attempts |
|---|---|---|---|---|
| Re-scan | name (unless `name_source='manual'`), vendor + `vendor_source` (unless manual), `vendor_note` reset then recomputed, version, size, status, bitness, FL info incl. `fl_vendor`, moduleinfo categories (unless manual), then Re-analyze | manual name/vendor/type, links, pictures, description | kept; a vendor suggestion now equal to the vendor is dropped (5.4.4) | untouched |
| Re-analyze | inferred and ambiguous vendors (cleared, then `enrichment.apply` + folder fallback), canonicalization, vendor info sync | file-read vendors (moduleinfo/binary/installer/default), manual | as above | untouched |
| Re-investigate | suggestion only: target `vendor` for rows without a vendor, `confirm_vendor` for rows with one (two batches when both occur) | everything on the plugin | the vendor column of `E` is cleared before the new answer is stored (5.5.2) | recorded per item |
| Re-capture | n/a | | | |

#### Type section

| Verb | Recomputed | Preserved | Suggestions / attempts |
|---|---|---|---|
| Re-scan | `plugin_type` from moduleinfo categories / root default (unless manual), `plugin_type_basis`, `fl_type`, then Re-analyze | manual types | equal suggestion dropped; attempts untouched |
| Re-analyze | non-manual types with basis `categories` reset and re-derived; basis `root_default` replaced by a category-derived type when the categories are trusted (moduleinfo/curated/manual) (5.4.3) | basis `moduleinfo`, `fl_folder`, manual | same |
| Re-investigate | suggestion (`types`) | | `E.plugin_type` cleared first; attempt recorded |

#### Categories section

| Verb | Recomputed | Preserved | Suggestions / attempts |
|---|---|---|---|
| Re-scan | moduleinfo categories (only when the file reports some and the plugin has no manual categories, `scan_service.py:126`), then Re-analyze | manual categories | equal suggestion dropped |
| Re-analyze | categories with source `curated`/`propagated`/`heuristic` deleted, then curated -> propagated -> heuristic re-run; Spanish description from the curated catalog | `moduleinfo`, `manual` categories | same |
| Re-investigate | suggestion (`categories`) | | `E.categories` cleared first |

#### Links section

| Verb | Recomputed | Preserved | Suggestions / attempts |
|---|---|---|---|
| Re-investigate | suggestion (`links`, relook mode for rows whose links are set: 5.5.4) | every stored link and none mark until Apply; Apply only fills missing ones unless "Replace changed links" is ticked | link columns and `links_checked` of `E` cleared first |

#### Pictures section

| Verb | Recomputed | Preserved | Suggestions / attempts |
|---|---|---|---|
| Re-analyze ("Check pictures") | `picture_meta.sha1`, provenance detection (carried over), duplicates | picture files | untouched |
| Re-investigate ("Find online again") | candidates: `pictures.investigate` with `ask_ai=True` (pages are still read first) | current picture until Apply | candidates replaced only when the new run keeps some (`pictures.py:1185-1186`); attempt recorded (`:1212`) |
| Re-capture | the picture file (backup first), `picture_meta` (source, provenance `own`, `owner_set=0`, sha1), layout siblings when sharing is on | owner-chosen pictures unless included | waiting candidates kept (the owner may still prefer one) |

### 4.5 AI cost and confirmation copy

The confirm dialog is a new `confirmScopeDialog` (6.6) showing the resolved count and skips from
`POST /api/metadata/preview`. Copy (N = eligible rows, S = skipped, reasons listed under "Skipped"):

- Re-scan: "Re-scan N plugins from disk? VEXT reads each plugin file again, then re-analyzes it. No AI.
  Your own edits are kept. Skipped: S (…)."
- Re-analyze: "Re-analyze N plugins? VEXT recomputes what it guessed itself (inferred vendors, guessed
  categories, derived types). Nothing is read from the plugins and no AI is used. Your own edits are kept."
- Re-investigate (non-picture): "Investigate N plugins again with AI? That is N AI calls, also for plugins
  that already have a <field> or were tried before. Each answer waits here for your review. Nothing is
  applied until you confirm it." Checkbox: "Include my own edits (M more, M AI calls)".
- Re-investigate (Pictures): "Look for pictures of N plugins again? VEXT reads each one's store and KVR
  pages itself (no AI cost), then asks the AI too: at most N AI calls. Pictures wait here for your choice."
  Checkbox: "Include pictures you chose (M more)".
- Re-capture: "Capture N plugins again? VEXT opens each one to take its picture (a VST3 snapshot when the
  plugin ships one) and replaces its current picture. The pictures replaced are kept as backups (Undo on
  each row). FL-NATIVE and AAX entries cannot be opened or captured. Windows may flash on screen." Checkboxes:
  "Include pictures you chose (M more)", Waves only: "Use one capture for the Mono and Stereo versions of a
  Waves plugin (saves about K captures)" (default on).
- One-row versions use the plugin's name and singular wording; one row with a manual value says "This
  plugin's <field> is your own edit. Investigate anyway? 1 AI call. Your edit stays until you apply an
  answer."

---

## 5. Backend design

### 5.1 New module `app/metadata_sections.py`

Single source of truth for sections, filters, scopes, eligibility. Pure functions over one connection:

```python
SECTIONS = ("vendor", "vendors", "type", "categories", "links", "pictures")  # "vendors" = the Vendors view
FILTERS: dict[str, tuple[str, ...]]          # section -> filter keys in chip order
DEFAULT_ORDER: dict[str, tuple[str, ...]]
VERBS = {"vendor": ("rescan","reanalyze","reinvestigate"), "type": (...), "categories": (...),
         "links": ("reinvestigate",), "pictures": ("reanalyze","reinvestigate","recapture"),
         "vendors": ("reinvestigate",)}

def context(conn, section) -> Ctx          # everything a section needs, read once
def row_flags(ctx, row) -> set[str]        # the filter keys a row matches
def matches(row, q) -> bool                # the search rule of 3.2
def list_rows(conn, section, filter, q, sub) -> dict   # rows + counts (5.2.2)
def resolve(conn, section, scope, sub) -> list         # ids / vendor names for a scope
def eligibility(conn, section, verb, ids, options) -> tuple[list, dict[str, int]]  # eligible, skipped by reason
def summary(conn) -> dict                  # 5.2.1
```

`Ctx` holds: catalog rows, category tags (`db.category_tags_by_plugin`), `E` rows, attempts per target,
picture index, `picture_meta` rows, picture suggestions/search summaries, quarantined paths, picture capture
results, shell-names cache, and memoized `waves.find_shell` per `(bundle_version)` (the glob in
`waves.find_shell`, `waves.py:111-130`, is otherwise repeated for every Waves row by `host_issue`,
`plugin_host.py:1440-1441`). `host_issue` and capture results are computed only for the Pictures section.

`review.py` keeps its endpoints during the transition (5.9) but its `_is_member` must be redefined in terms of
`row_flags` so counts agree (`vendor` -> Vendor `missing`; this is the only behavior change of the old
endpoints).

### 5.2 Endpoints

All JSON. Errors: 400 bad input, 404 unknown id, 409 conflict (job limits, nothing eligible).

#### 5.2.1 `GET /api/metadata/summary`

```json
{
  "metadata_total": 57,
  "sections": {
    "vendor":     {"attention": 12, "waiting": 2, "filters": {"missing": 8, "ambiguous": 3, "inferred": 1}},
    "type":       {"attention": 4,  "waiting": 0, "filters": {"missing": 3, "conflicting": 1}},
    "categories": {"attention": 30, "waiting": 5, "filters": {"missing": 30}},
    "links":      {"attention": 210,"waiting": 9, "filters": {"missing": 210}},
    "pictures":   {"attention": 95, "waiting": 4, "filters": {"missing": 60, "carried_over": 35}},
    "vendors":    {"attention": 14, "waiting": 1}
  },
  "waves_repair": {"carried_over": 35, "checked": true}
}
```

Only attention filters are counted here (cheap: no host_issue). Target: under 150 ms for 1 200 rows.
`loadStats` calls it instead of `/api/review-summary`.

#### 5.2.2 `GET /api/metadata/{section}?filter=missing&q=&link=any&source=any&sort=name`

```json
{
  "section": "vendor",
  "filter": "missing",
  "counts": {"missing": 8, "ambiguous": 3, "inferred": 1, "waiting": 2, "fl_differs": 0,
             "nothing_found": 5, "manual": 40, "all": 812},
  "total": 8,
  "rows": [ { "id": 41, "name": "...", "format": "VST3", "vendor": null, "vendor_source": null,
              "vendor_note": null, "host_path": "...", "fl_cloud": 0, "fl_vendor": "Acme",
              "status": "ok", "quarantined": false, "flags": ["missing"],
              "suggestion": null, "suggestion_sources": [], "suggestion_notes": null,
              "suggestion_confidence": null, "investigated_at": "2026-11-02T...",
              "in_job": null } ]
}
```

`q` is applied server-side too (so the response can be used directly), but the client keeps filtering
instantly while typing (same `matches`). Section-specific row fields:

- type: `plugin_type, plugin_type_source, plugin_type_basis, fl_type, categories: [slug...]`.
- categories: `categories: [{name, slug, source}]`.
- links: the three URLs, three `no_*`, `vendor_status`, `suggestion: {found, none, changed}`.
- pictures: everything `_picture_list` returns today (`review.py:182-191`) plus `has_picture`,
  `picture: {source, provenance, owner_set, copied_from_name, stamp}`, `layout_group: [ids]`,
  `picture_capture`, `history: n` (backups available).
- vendors: the shape of `/api/review/vendor_sites` items (`review.py:117-131`) plus `flags`.

`in_job`: `{kind: 'ai'|'capture'|'local', job_id, state}` when the row is queued/running somewhere (so a
redraw keeps the row marks without waiting for the next poll).

#### 5.2.3 `POST /api/metadata/preview`

Request: `{"section":"pictures","verb":"recapture","scope":{...},"sub":{},"options":{...}}`.
Response:

```json
{"count": 140, "eligible": 131, "ai_calls_max": 0,
 "skipped": [{"reason": "can't open here", "count": 6}, {"reason": "picture you chose", "count": 3}],
 "optional": {"include_manual": 3},
 "waves": {"layout_shared": 22},
 "names": ["C1 comp Stereo", "..."]}
```

`names`: first 5 eligible names, for the dialog. `optional.include_manual`: how many more rows the
"Include my own edits / pictures you chose" box would add.

#### 5.2.4 `POST /api/metadata/run`

Request: same body as preview plus `"agent": "codex"` for re-investigate (`""` allowed for pictures = no
AI, as `BatchStart.agent`, `web.py:2560`). Response:

```json
{"ok": true, "jobs": [{"kind": "ai", "id": "b7", "target": "vendor", "queued": 5},
                      {"kind": "ai", "id": "b8", "target": "confirm_vendor", "queued": 1}],
 "skipped": [{"reason": "...", "count": 2}]}
```

Dispatch:

| verb | backend |
|---|---|
| `rescan` | `metadata_jobs.start("rescan", section, ids)` |
| `reanalyze` | `metadata_jobs.start("reanalyze", section, ids)` (Pictures: `"picture_check"`) |
| `reinvestigate` | `ai_batch.start(..., ids=ids, mode="redo")` per target (Vendor may split into `vendor` + `confirm_vendor`) |
| `recapture` | `plugin_host.pictures_start(...)` or `pictures_enqueue(...)` with `replace=True` (7.3) |

409 when nothing is eligible ("Nothing to do: …" with the top skip reason), when 6 AI batches already run
(existing message, `ai_batch.py:304-305`), or when a local job runs (5.3).

#### 5.2.5 `GET /api/metadata/activity`

```json
{"ai": { ...ai_batch.status()... },
 "capture": { ...plugin_host.pictures_status(), "queued_ids": [..] },
 "local": [{"id": "m3", "verb": "rescan", "section": "vendor", "state": "running",
            "total": 40, "counts": {"queued": 10, "running": 1, "done": 28, "failed": 1, "skipped": 0},
            "waiting_for_scan": false, "items": [{"id": 41, "state": "done", "error": null,
            "changed": ["vendor", "plugin_type"]}], "started_at": "...", "finished_at": null}],
 "interrupted": [{"id": "m2", "kind": "ai", "verb": "reinvestigate", "section": "links", "target": "links",
                  "agent": "codex", "remaining": 37, "created_at": "..."}]}
```

The new UI polls this one endpoint (1.2 s while anything runs, as `refreshBatch` does) instead of
`/api/ai/batch` + `/api/pictures/capture`. The old endpoints stay.

#### 5.2.6 Job control

- `POST /api/metadata/jobs/{id}/stop`: local job stop (AI batches keep `/api/ai/batch/stop`; capture keeps
  `DELETE /api/pictures/capture`).
- `POST /api/metadata/jobs/{id}/resume` `{agent?}`: re-runs the remaining items of an interrupted job as a
  new job (same verb/target/options). Returns the run response.
- `DELETE /api/metadata/jobs/{id}`: dismisses an interrupted or finished job record.

#### 5.2.7 Apply and discard (membership-independent)

`POST /api/metadata/{section}/apply`

```json
{"scope": {"kind": "ids", "ids": [41, 42]}, "overwrite_manual": false,
 "replace_links": false, "siblings": true, "choices": {"41": 9001}}
```

- Applies the waiting suggestion of each row in scope that has one, whether or not the row is still
  "missing" (fixes 2.4). Same write paths as `review_apply` (`review.py:296-331`): `update_plugin_manual`,
  `set_plugin_categories_manual`, vendor reference upsert, `_drop_if_empty`, `sync_plugin_vendor_info`.
- `overwrite_manual=false`: a row whose field is a manual value different from the suggestion is skipped
  with reason "your own edit" (vendor: `vendor_source='manual'`; type: `plugin_type_source='manual'`;
  categories: any manual category).
- Links: fills `found` for empty fields and `none` marks (as today); `replace_links=true` also writes
  `changed` links (relook). `siblings=true` (Waves only): also fills the same found links / none marks on
  the other variants of the same bundle path that have neither (5.5.4, section 8).
- Pictures: `choices` as today (`ReviewIds.choices`, `review.py:256-258`); replace rules in 7.6.
- Response `{"ok": true, "applied": n, "skipped": [{"id", "reason"}]}`.

`POST /api/metadata/{section}/discard` `{"scope": ...}`: same column clearing as `review_discard`
(`review.py:334-355`), membership-independent. Pictures: `pictures.discard_suggestions`.

#### 5.2.8 Shortcuts without AI

- `POST /api/metadata/vendor/use-fl` `{"scope"}`: for eligible rows (Missing, `fl_vendor` set, not manual):
  `update_plugin_manual(vendor=canonicalize(fl_vendor))`. Response `{applied, skipped}`.
- `POST /api/metadata/type/use-fl` `{"scope"}`: rows Missing or Conflicting with `fl_type`, not manual:
  `update_plugin_manual(plugin_type=fl_type)`.

#### 5.2.9 Pictures

- `GET /api/pictures/{plugin_id}/history` -> `[{id, replaced_at, source, provenance, owner_set, width,
  height, reason}]` newest first.
- `GET /api/pictures/history/{history_id}/image?variant=thumb` -> the backup PNG (thumb variant made on
  demand like `pictures.thumb_path`).
- `POST /api/pictures/{plugin_id}/undo` `{"history_id": null}` (null = newest): restores that backup; the
  current picture is itself backed up first (so Undo is undoable). Response `{stamp}`.
- `POST /api/pictures/waves-repair` `{"action": "detect"|"remove"|"recapture", "ids": null}` (7.8).
- `DELETE /api/plugins/{id}/image` (existing, `web.py:1242-1245`): now backs up first (reason `delete`).

#### 5.2.10 FL thumbnails

- `GET /api/fl-database/stale?ids=...` -> `{"stale": [{plugin_id, fst, reason: "changed"|"removed"}]}`.
- `POST /api/fl-database/refresh-thumbnails` `{"plugin_ids": [...]}` -> `{"updated", "removed", "kept",
  "backup"}` (7.7).

### 5.3 Job model

#### Kinds and limits

| Kind | Runner | Concurrency | Start while busy |
|---|---|---|---|
| AI (`reinvestigate`, `investigate`) | `ai_batch` (unchanged engine) | up to `MAX_BATCHES = 6`, per-batch concurrency setting 1-8 | new batch (409 at the cap); items already claimed are left out |
| Capture (`recapture`, capture missing) | `plugin_host` capture job | one job, `PICTURE_JOBS = 2` lanes, one plugin per vendor key | **enqueue**: new eligible rows are appended to the running job (7.3) |
| Local (`rescan`, `reanalyze`, `picture_check`, `waves_repair`) | new `app/metadata_jobs.py` | one at a time | 409 "A re-scan is running. Wait for it or stop it." |

Local jobs run on a daemon thread, acquire `scan_service._scan_lock` (blocking; while waiting the job reports
`waiting_for_scan: true`, shown as "Waiting for the scan in progress…"), process items in order, commit every
25 items (so a long job does not hold one write transaction), and honor a Stop event between items. While a
local job holds the lock, the folder watcher's automatic scan waits (`plugin_watch._auto_scan` ->
`run_scan` takes the same lock), which is the existing serialization rule.

#### Persistence (`metadata_jobs` table)

```sql
CREATE TABLE IF NOT EXISTS metadata_jobs (
    id          TEXT PRIMARY KEY,      -- 'b12' (AI), 'c4' (capture), 'm3' (local)
    kind        TEXT NOT NULL,         -- ai / capture / local
    verb        TEXT NOT NULL,         -- reinvestigate / investigate / recapture / capture / rescan / reanalyze / picture_check / waves_repair
    section     TEXT,
    target      TEXT,                  -- ai_batch target, when kind = ai
    agent       TEXT,
    options     TEXT NOT NULL DEFAULT '{}',   -- JSON: include_manual, ask_ai, share_layouts, mode, ...
    items       TEXT NOT NULL,         -- JSON [{id, state, error}] in order
    state       TEXT NOT NULL,         -- running / done / stopped / interrupted
    created_at  TEXT NOT NULL,
    finished_at TEXT
);
```

- Written when a job starts; item states written on change, throttled to at most every 2 s per job, and on
  finish. AI: hooks in `ai_batch.start` (after `_batches[batch.id] = batch`), `_set` (throttled flush),
  `_run`'s `finally`. Capture: `pictures_start`/`pictures_enqueue`, per finished plugin, end of `run()`.
  Local: `metadata_jobs` itself.
- On backend start (`db.init_db` caller in `web.py` startup): `UPDATE metadata_jobs SET state='interrupted'
  WHERE state='running'`. Nothing resumes on its own (AI costs money, capture opens windows).
- Kept: the last 20 finished/stopped jobs; interrupted ones until resumed or dismissed.
- The in-memory registries stay the source of live status; the table is for restart and for "interrupted".
- `ai_batch.KEEP_FINISHED` and `_forget_old` (`ai_batch.py:282-288`) are unchanged.

#### Idempotency

Re-scan and re-analyze are idempotent per row (running twice gives the same row). Re-investigate is not
(new AI call each time); the `_claimed` rule prevents duplicate queueing. Re-capture enqueue dedups by
plugin id. The run endpoint has no client token; a double click is absorbed by the claim/dedup rules and the
UI disabling the menu while the request is in flight.

### 5.4 Re-scan and re-analyze implementation (`app/scan_service.py`)

#### 5.4.1 Extract the analysis passes: `analyze(conn, ids=None, refresh=False, all_roots=None) -> dict`

Move `_run_scan`'s passes after `sync_plugin_vendor_info` (`scan_service.py:302-403`) into `analyze`, in the
same order: canonicalization, `enrichment.apply`, parent-folder vendor fallback, vendor info sync, curated
catalog, sibling propagation, heuristic, type from categories. Each pass loops over `db.all_plugins(conn)` as
today but acts only on rows whose id is in `ids` (when given); sibling lookups still see all rows.
`_run_scan` calls `analyze(conn, None, False, all_roots)` and logs the returned counts with the existing
messages. **Acceptance: a full scan produces byte-identical `plugins` and `plugin_categories` contents
before and after the extraction** (test 10.1).

`enrichment.apply(conn)` (`enrichment.py:152-175`) and `vendor_org.vendor_from_path` gain an optional `ids`
filter.

#### 5.4.2 `rescan_rows(conn, ids, on_item) -> dict`

1. Load rows by id. Build `fl_index` once (`fl_database.build_index`, as `catalog_one`,
   `scan_service.py:182-183`), `fl_cloud_paths`, enabled scan roots, quarantined paths.
2. Non-Waves row: skip if quarantined; fail "not found…" if `host_path` doesn't exist; find the most
   specific enabled root containing it (the loop of `catalog_one`, `scan_service.py:167-178`, factored into
   `_root_for(path, roots)`); `rec = scanner._process_entry(Path(host_path), root)`; fail "VEXT can't read it
   as a plugin any more" when None; `_store_record(conn, rec, fl_index, fl_cloud_paths)`.
   It does **not** call `db.remove_ignored_plugin_path` (that is `catalog_one`'s job only).
3. Waves rows: group by `waves.bundle_path`. Per bundle: `rec = _process_entry(bundle, root)`;
   `expanded = waves.expand_records([rec])` (default `cached_shell_names`); index by `host_path.lower()`;
   each requested variant found -> `_store_record`; not found -> fail "the Waves shell doesn't offer it any
   more (licence?). The next scan removes it." A bundle row (shell not listed) is stored as is.
4. `analyze(conn, ids, refresh=True)`, then the end-of-scan reference maintenance for consistency
   (`metadata_archive.restore_vendors`, `archive_unused_vendors`, `restore_categories`,
   `archive_unused_categories`, `db.prune_unused_reference`; `scan_service.py:424-428`),
   `db.sync_plugin_vendor_info`, and `report.write_database_md` (`scan_service.py:435`).
5. Per item `on_item(id, state, changed_fields)` where `changed_fields` is the diff of the row's
   section-relevant columns before/after (for the result list: "vendor: — -> Acme").

Never touches: pictures, links and none marks, descriptions other than the curated one, `link_group`,
suggestions (except 5.4.4), attempts, rows not in `ids`, the `scans` table.

#### 5.4.3 Refresh mode (re-analyze) per pass, for rows in `ids`

| Pass | Refresh-mode preparation |
|---|---|
| Vendor | rows with `vendor_source='inferred'`: `vendor=NULL, vendor_source=NULL, vendor_note=NULL`; rows with `blank(vendor) AND NOT blank(vendor_note)`: `vendor_note=NULL`. Then canonicalize (non-manual), `enrichment.apply`, folder fallback, sync. A previously inferred vendor that no rule produces any more ends up Missing (correct: the rule was removed from code) |
| Categories | `DELETE FROM plugin_categories WHERE plugin_id IN ids AND source IN ('curated','propagated','heuristic')`; then curated, propagated, heuristic as in the scan |
| Type | rows with `plugin_type_source != 'manual' AND plugin_type_basis = 'categories'`: `plugin_type='unknown'`; then derive from categories. New rule in **both** modes: a non-manual row with basis `root_default` whose categories include at least one with source `moduleinfo`/`curated`/`manual` is re-derived from those categories (basis `categories`). Heuristic/propagated categories never override a folder default (e.g. Waves "Bass Rider" would become a synth through the heuristic `\bbass\b`, `categorizer.py:42`) |

`plugin_type_basis` bookkeeping: scanner sets it (5.6); `set_plugin_type_derived` gets a `basis='categories'`
argument; `update_plugin_manual` sets `'manual'` with `plugin_type`.

#### 5.4.4 Suggestions made moot

After `rescan_rows`/`analyze(refresh=True)`: for rows in `ids`, null `E.vendor` when equal (case-insensitive)
to the new vendor, `E.plugin_type` when equal to the new type, `E.categories` when its slug set equals the
plugin's; then `review._drop_if_empty`. Nothing else in `E` changes.

### 5.5 AI re-investigation (`app/ai_batch.py`)

#### 5.5.1 Redo selection

`start(..., mode="missing"|"redo")` and `selected_items(conn, target, ids, with_ai, mode)`:

- `mode="missing"` (default, every existing call): unchanged.
- `mode="redo"` (requires `ids`): `_REDO_SQL[target]` = `_PLUGIN_SELECT + " AND p.id IN (…)"` (vendors:
  the name union filtered by name) with `_ORDER`; no `_WHERE` condition, no `_UNANSWERED`, no
  `_missing_picture` filter. Ids are passed as a temp table (`CREATE TEMP TABLE _ids(id)`), not a giant `IN`
  list.
- Both modes: drop rows not in `catalog_plugins` (AAX without Pro Tools) to match the lists.

`_Batch.mode` is stored and shown in status (`"mode": "redo"`), so the UI can label "Re-investigating".

#### 5.5.2 Clearing the question before a redo answer is stored

In `_research_one`, when `batch.mode == "redo"`, before `upsert_enrichment_suggestion` (`ai_batch.py:254-256`)
set the target's columns to empty: `vendor`/`confirm_vendor` -> `vendor, vendor_url, vendor_status,
vendor_status_note`; `types` -> `plugin_type`; `categories` -> `categories = ''`; `links` -> the three links and
`links_checked = 0`; `metadata` -> all of them. This makes a redo answer replace, instead of merge with, the
previous one (`db.py:1102-1115`). Vendors target: `upsert_vendor_suggestion` already replaces
(`db.py:1706-1709`).

#### 5.5.3 Robustness fix

Wrap the database writes in `_research_one` (`ai_batch.py:222-224, 254-257`) in `try/except sqlite3.Error`
-> `state="failed", error="The plugin left the catalog meanwhile (a scan removed it)."` when the plugin id no
longer exists, else the error text. Fixes the stuck-`running` item (2.6).

#### 5.5.4 Links relook

For `links` in redo mode on a row whose links are partly or fully set, the prompt is unchanged (it asks for
all three links); the stored answer may now contain a URL for a field the plugin already has.
`review._suggestion('links')` (`review.py:72-78`) gains `changed = {f: sug[f] for f in LINK_FIELDS if r[f]
and sug[f] and norm_url(sug[f]) != norm_url(r[f])}` (`norm_url` = `pictures._norm_url`, `pictures.py:960`),
returned as `{"found", "none", "changed"}`. A none-marked field for which the AI now found a URL is reported
under `changed` too. Apply writes `changed` only with `replace_links=true`.

#### 5.5.5 Waves hints

`run_focused`'s prompt (`codex_research.py:240-249`) receives an extra line when `format == 'WAVES'`:
`Waves product (bundle): {bundle_name}. Plug-in: {variant name}.` (from `waves.bundle_name` /
`waves.plugin_name`). Same for `run_image_search`'s prompt. No schema change.

### 5.6 Data model changes and migration

All additions use the existing `_add_missing_columns` / `_ensure_*` pattern in `db._migrate`
(`db.py:226-231, 305-328`). Backfills are idempotent and guarded by a `settings` key each.

| Change | Definition | Backfill |
|---|---|---|
| `plugins.plugin_type_basis` | `TEXT` (NULL / moduleinfo / fl_folder / root_default / categories / manual) | `settings['backfill_type_basis']`: `manual` where `plugin_type_source='manual'`; `moduleinfo` where `NOT blank(categories)` (the raw moduleinfo string, `scanner.py:230`) and type known; `fl_folder` where `format='FL-NATIVE'` and type known; `categories` where type known, `blank(categories)` and the plugin has `plugin_categories` and its root default is unknown; else `root_default` when type known; NULL when unknown |
| `plugins.fl_vendor` | `TEXT`, FL's `ps_file_vendorname_0` | filled by the next scan or re-scan (`set_fl_info` gains `fl_vendor`, called from `_store_record`, `scan_service.py:114`) |
| `picture_meta.provenance` | `TEXT NOT NULL DEFAULT 'own'` (own / bundle / layout) | step P1 below |
| `picture_meta.copied_from` | `TEXT` (picture key of the source) | P1 |
| `picture_meta.owner_set` | `INTEGER NOT NULL DEFAULT 0` | P1 |
| `picture_meta.sha1` | `TEXT` (hex of the PNG bytes) | P2 (background) |
| `picture_meta.source` values | add `vst3-snapshot`, `link` to `web` / `auto-capture` / `capture` | new writes only |
| `picture_history` table | below | none |
| `metadata_jobs` table | 5.3 | none |
| Waves `size_bytes` | every variant = bundle size (section 8) | `settings['backfill_waves_size']`: for each Waves variant with `size_bytes` 0/NULL, set it to `MAX(size_bytes)` of the rows with the same `waves.bundle_path` (Python loop, ~180 rows) |

```sql
CREATE TABLE IF NOT EXISTS picture_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL,          -- picture key (survives plugin row deletion)
    plugin_id   INTEGER,                -- informative; no FK (the backup outlives the row)
    file        TEXT NOT NULL,          -- backups/pictures/<key>/<UTC yyyymmddThhmmssZ>.png
    source      TEXT, provenance TEXT, owner_set INTEGER, sha1 TEXT, url TEXT, page_url TEXT,
    width       INTEGER, height INTEGER, bytes INTEGER,
    reason      TEXT NOT NULL,          -- capture / snapshot / apply / undo / delete / repair
    replaced_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_picture_history_key ON picture_history(key, replaced_at);
```

Backups live in `PROJECT_ROOT/backups/pictures/`, **not under `IMAGES_DIR`** (the watcher scans
`IMAGES_DIR` recursively, `plugin_watch.py:235`, and `metadata_archive._picture_files` globs it,
`metadata_archive.py:275-279`). Keep the newest 5 per key; older files and rows are pruned on insert.

**P1, picture provenance (synchronous, in `_migrate`, guarded by `settings['backfill_picture_provenance']`)**

For every catalog row with a picture file:

1. Waves variant `v` with bundle path `b`: let `kb = key(b)`, `kv = key(v)`. If `IMAGES_DIR/kb.png` exists
   and has the same size as `kv.png`, compare bytes; equal -> `provenance='bundle', copied_from=kb,
   owner_set=0` (keep any copied `source/url`).
2. Waves variants of one bundle path whose files are byte-identical while their layout bases differ, and
   `kb.png` no longer exists (the owner cleared orphan pictures in Database > Metadata,
   `metadata_archive.clear`, `:426-429`): all of them -> `provenance='bundle', copied_from=kb`. Compare by
   size first; hash only same-size files (≤ ~180 files).
3. Rows without a `picture_meta` row (today "capture"): if `picture-capture.json` has an ok entry for the
   path (`plugin_host._picture_results`) -> insert `source='auto-capture', owner_set=0`; else insert
   `source='capture', owner_set=1` (it was a hand capture: protect it).
4. Existing `source='web'` rows not marked in steps 1-2 -> `owner_set=1` (they were applied by the owner);
   `auto-capture` rows -> `owner_set=0`.

Every inserted/updated meta row carries the file's current mtime so `picture_info`'s match
(`pictures.py:213`) holds. Cost: one scandir plus at most a few hundred file compares.

**P2, hashes (background, once)**: a `picture_check` local job queued at startup when any current
`picture_meta` row has `sha1 IS NULL`; hashes files in name order, 50 per commit. Afterwards every write path
that sets a picture sets `sha1`.

**Rollback**: all changes are additive. Older builds ignore the new columns and tables. Backups are plain
files. Reverting the scan change (re-adding the copy loop) would recreate carried-over pictures; don't.

### 5.7 Picture write paths (all go through one helper)

New `pictures.set_picture(conn, host_path, png_path_or_bytes, *, source, provenance='own', owner_set,
copied_from=None, url=None, page_url=None, reason)`:

1. If a picture exists: copy it to backups + `picture_history` row (with its current meta), then
   `delete_with_variants` (`pictures.py:171-177`).
2. Write the new file atomically (tmp + `os.replace`), ensure the integer stamp changes (same trick as
   `crop_picture`, `pictures.py:637-640`).
3. Upsert `picture_meta` (source, url, page_url, mtime, provenance, copied_from, owner_set, sha1).

Callers rewired: `apply_suggestion` (owner_set 1, source `web` or `link` by origin), `crop_picture`
(owner_set 1, keeps provenance `own`), `plugin_host._use_snapshot` (source `vst3-snapshot`, owner_set 0),
the capture job's success path (7.3), manual `POST /host/capture` (`web.py:1200-1212`, owner_set 1),
`plugin_locations.copy_picture` (copies the meta row **including** the new columns; a relocate keeps
provenance), layout sharing (7.4), undo (restores the history row's meta). `record_source` stays as a thin
wrapper for compatibility.

### 5.8 Changes to existing functions (index)

| File / function | Change |
|---|---|
| `scan_service._run_scan` | remove the Waves picture copy (`scan_service.py:274-278`); call `analyze()` |
| `scan_service` | add `analyze`, `rescan_rows`, `_root_for` |
| `scanner._process_entry` | add `plugin_type_basis` to the record: `moduleinfo` when categories came from moduleinfo, `fl_folder` for FL-NATIVE, `root_default` when `default_type != 'unknown'`, else NULL |
| `db.upsert_plugin` | write `plugin_type_basis` unless `plugin_type_source='manual'` (same CASE pattern) |
| `db.set_fl_info` / `_store_record` | store `fl_vendor` |
| `db.update_plugin_manual` | `plugin_type` also sets `plugin_type_basis='manual'` |
| `waves.expand_records` | every variant gets `rec["size_bytes"]` (section 8) |
| `ai_batch` | `mode`, redo SQL, column clearing, write robustness, persistence hooks, catalog visibility |
| `review.py` | `_is_member` via `metadata_sections.row_flags`; `_suggestion('links')` adds `changed` |
| `pictures.apply_suggestion` | replace rules (7.6), via `set_picture` |
| `plugin_host` capture | temp target + swap, `replace`, enqueue, snapshot rule, layout sharing (7.3-7.5) |
| `plugin_locations.copy_picture` | copy new meta columns |
| `fl_reorganize` | `stale_thumbnails`, `refresh_for_plugins`, inventory `stale_vext` count (7.7) |
| `storage.ITEMS` | add `{"key": "picture-backups", "kind": "backup", "label": "Replaced plugin pictures", "detail": "Pictures VEXT replaced (re-capture, a picture you applied, a removed picture). Undo on a plugin uses them. Deleting them can't be undone."}` and its target `PROJECT_ROOT/backups/pictures` (`storage.py:29-45, 82-106`) |
| `metadata_archive.listing` | unchanged; `picture_history` files are outside `IMAGES_DIR` |
| `web.py` | new endpoints 5.2; size sums (section 8); `DELETE /image` backup |

### 5.9 API compatibility during the transition

- New endpoints are additive. Until the frontend switch (phase F1), the old UI keeps using
  `/api/review/*`, `/api/review-summary`, `/api/ambiguous`, `/api/ai/batch*`, `/api/pictures/capture`.
- `/api/ai/batch/start` gains optional `mode` (default `"missing"`): old callers unchanged.
- `/api/pictures/capture` gains optional `replace` (default false) and `share_layouts` (default true): old
  callers unchanged (`only_missing: true` still filters).
- `review._is_member('vendor')` changes to exclude ambiguous rows (needed for the double count); the old UI's
  Missing vendor list then no longer shows ambiguous plugins, which it still shows under Ambiguous vendor.
- After the frontend switch, remove `/api/ambiguous` and the old review list endpoints in the cleanup
  phase (F6); keep `/api/review/vendor_sites`, `/api/pictures/candidates/{id}`, `/api/pictures/index`,
  `/api/pictures/suggestions/*` (still used by the picker and cards).

---

## 6. Frontend design

### 6.1 Wireframe (Vendor section, Plugins view, Missing filter)

```
Actions   [Pending 2] [Cleanup 5] [Organize 0] [Metadata 57]
------------------------------------------------------------------------------------------
[ Vendor 12 • ] [ Type 4 ] [ Categories 30 • ] [ Links 210 • ] [ Pictures 95 ]      (segmented)
( Plugins | Vendors 14 )                                                            (Vendor only)
[Missing 8] [Ambiguous 3] [Inferred 1] [Waiting 2] [FL disagrees 0] [Nothing found 5]
[Your edits 40] [All 812]                                                           (chip row)
hint: "Plugins with no vendor. … Its answer waits here until you apply it."
[ Search this list…          ] [Sort: Name v]
[☐ 3 selected · Clear] [Re-scan v] [Re-analyze v] [Re-investigate v]
[Use FL Studio's vendor (2)] [Investigate 5 new with AI] [25 at a time v] [Apply waiting (2)] [Discard waiting]
┌ Activity ───────────────────────────────────────────────────────────────────────────┐
│ Re-investigating vendors · 3 of 5 finished · 2 researching          [Stop]            │
│ Re-scan · waiting for the scan in progress…                         [Stop]            │
└───────────────────────────────────────────────────────────────────────────────────────┘
☐ ● Plug A  VST3 — unknown vendor   FL Studio says: Acme  [Use Acme]
    C:\Program Files\Common Files\VST3\Plug A.vst3
    Investigated 02/11/2026: nothing more found.
                       [Enter manually] [Investigate again] [Details] [⋯]
…
[Show 200 more]  (when more than 200 rows are listed)
```

Pictures section adds the **Waves repair banner** above the filters while `carried_over > 0` (7.8) and the
capture block becomes part of the activity strip.

### 6.2 State and code structure (`app/static/app.js`)

Replace `METADATA_CHIPS`/`metadataChip` (`app.js:633, 638-676`) with:

```js
const METADATA_SECTIONS = ['vendor', 'type', 'categories', 'links', 'pictures'];
let metaSection = storedPick('pa-meta-section', METADATA_SECTIONS, 'vendor');
let vendorView = storedPick('pa-meta-vendor-view', ['plugins', 'vendors'], 'plugins');
const metaFilter = {};    // section -> filter key (also localStorage 'pa-meta-filter-<section>')
const metaSub = {};       // section -> {link, source, sort}
const metaData = {};      // section -> last GET /api/metadata/{section} response
const metaPicked = {};    // section -> Set of ids (replaces reviewPicked)
const META = {            // replaces REVIEW (app.js:4481-4488)
  vendor:     { target: 'vendor', verbs: ['rescan','reanalyze','reinvestigate'], row: vendorRowHtml, empty: {...} },
  type:       { target: 'types', ... }, categories: { target: 'categories', ... },
  links:      { target: 'links', verbs: ['reinvestigate'], ... },
  pictures:   { target: 'image', verbs: ['reanalyze','reinvestigate','recapture'], row: pictureRowHtml, ... },
  vendors:    { target: 'vendors', verbs: ['reinvestigate'], row: vendorSiteRowHtml, ... },
};
```

Navigation contract: `navigate('actions', {group:'metadata', section, filter})`. Legacy `chip` values map:
`vendor -> vendor/missing`, `inferred -> vendor/inferred`, `ambiguous -> vendor/ambiguous`,
`type -> type/missing`, `categories -> categories/missing`, `links -> links/missing`,
`picture -> pictures/missing`; the stored `pa-metadata-chip` is migrated once the same way. Update
`dashboard.js:83-88` and `app.js:1899-1901` to the new params (the legacy mapping keeps old links working).

Functions:

| New | Replaces / reuses |
|---|---|
| `loadMetadata(section)` -> GET list, prune selection, render toolbar + list + activity | `loadReview` (`app.js:4726-4739`), `loadAmbiguous` (`app.js:2451-2469`), `loadVendorSites` (`app.js:5447-5461`) |
| `renderMetaSwitcher()`, `renderMetaFilters(section)` | the chip markup (`index.html:352-361`) |
| `renderMetaToolbar(section)` | `renderReviewToolbar`, `renderPictureToolbar`, vendor sites toolbar |
| `renderMetaList(section)` (200-row pages) | `renderReviewList` (`app.js:4697-4707`) |
| `vendorRowHtml`, `typeRowHtml`, `categoriesRowHtml`, `linksRowHtml` | split from `reviewRowHtml` (`app.js:4606-4649`), reusing `reviewSuggestionHtml`, `manualFormHtml`, `linkChips`, `linkInputsHtml`, `storeIcon`, `flCloudBadge`, `rowMenuBtn` |
| `pictureRowHtml` (extended: thumbnail, provenance badge, Undo, Re-capture) | `pictureRowHtml` (`app.js:4994-5039`), reusing `pictureCandidatesHtml`, `openPicturePicker`, `pictureTier`, `chosenCandidate`, `picChoice` |
| `vendorSiteRowHtml` | reused as is (`app.js:5414-5445`) |
| `verbMenu(section, verb)`, `runVerb(section, verb, scopeKind, ids?)` | `investigateSelected`, `investigateChunk` (kept as "Investigate N new"), capture block buttons (`app.js:5358-5379`) |
| `confirmScopeDialog(opts)` | `confirmDialog` for these flows (`app.js:131-159` stays for others) |
| `pollActivity()`, `paintActivity(status)` | `refreshBatch` + `loadCaptureStatus` timers; reuses `batchTargets`, `paintBatchRows` (rows keep `data-row-target`/`data-row-id`) |
| `metaRowAction(section, act, btn)` | `reviewRowAction` + `pictureRowAction` (`app.js:4813-4844, 5056-5103`) |
| selection helpers `pickRow`, `pickRange`, `selectListed`, `clearPicked` | `pickBox`, `selectionControls`, `updateSelectionControls`, `selectListed` (`app.js:4495-4518, 4788-4795`) |

`loadStats` (`app.js:1009-1048`) reads `/api/metadata/summary` for the Metadata counts (`[data-count]`
elements of the switcher), keeping `/api/stats` for the rest.

### 6.3 Toolbar per section

| Section | Toolbar (in order) |
|---|---|
| Vendor / Plugins | Search, Sort, selection, Re-scan, Re-analyze, Re-investigate, Use FL Studio's vendor (N), Investigate N new with AI + chunk select, Confirm all as they are (Inferred filter only, `review_confirm_inferred`, `review.py:358-373`), Apply waiting (N), Discard waiting |
| Vendor / Vendors | Search, selection, Re-investigate, Investigate N new + chunk, Apply all (N) (`/api/investigations/apply-all`) |
| Type | Search, Sort, selection, Re-scan, Re-analyze, Re-investigate, Use FL Studio's type (N), Investigate N new + chunk, Apply waiting, Discard waiting |
| Categories | Search, Sort, selection, Re-scan, Re-analyze, Re-investigate, Investigate N new + chunk, Apply waiting, Discard waiting |
| Links | Search, Link select, Sort, selection, Re-investigate, Investigate N new + chunk, Apply waiting, Discard waiting |
| Pictures | Search, Source select, Sort, selection, Check pictures (Re-analyze), Find online again (Re-investigate), Re-capture, Capture missing (N) (today's "Capture all that can open"), Find N new online + chunk, Apply chosen pictures (N) |

"Investigate N new with AI" keeps today's semantics (`investigateChunk`, `app.js:4756-4769`: listed rows
without a suggestion and not tried, chunked by the remembered group size). The verb menus are the redo
path.

### 6.4 Verb menu

A `<button aria-haspopup="menu" aria-expanded>` labelled with the verb opens a small menu (`role="menu"`,
reuse `.cm-*` styles from `css/contextmenu.css`):

```
Re-investigate
  Selected (3)                       (disabled when none selected)
  Everything listed (57)
  Everything in Vendor (812)
```

Each item calls `POST /api/metadata/preview`, then `confirmScopeDialog`, then `POST /api/metadata/run`.
Disabled states: menu disabled while a run/preview request is in flight; Re-scan/Re-analyze disabled while a
local job runs (tooltip "A re-scan is running"); Re-capture shows "(adds to the capture in progress)" while
the capture job runs.

Per row: the existing row buttons (Investigate again / Find online again / Capture -> renamed Re-capture when
a picture exists) plus the row ⋯ menu (`VEXT.contextMenu.openForPlugin`) gets section items through a new
`opts.extra` array (`contextmenu.js:179-192` gains: `extra: [{label, icon, run, disabled}]` rendered after a
separator): "Re-scan this plugin", "Re-analyze this plugin", and in Pictures "Undo last picture change".

### 6.5 Selection model

- Selection is a Set of ids per section (and per Vendor view), always a subset of the listed rows: a reload,
  filter change or search change removes ids no longer listed (as `app.js:4733-4734` does today).
- Click a checkbox: toggle, set the anchor. **Shift+click**: set every listed row between the anchor and this
  row (in the current sort) to the anchor's new state. **Space** on a focused row toggles it;
  **Shift+Arrow Up/Down** extends; **Ctrl+A** while focus is in the list selects every listed row (also
  unrendered ones beyond the 200 shown); **Esc** clears.
- Toolbar shows "☐ N selected · Clear" with a tri-state master checkbox (none / some / all listed);
  clicking it selects all listed or clears.
- Rows are focusable (`tabindex="0"` on the card, roving focus with Up/Down).

### 6.6 `confirmScopeDialog`

```
Re-investigate 5 plugins with AI?
That is 5 AI calls, also for plugins that already have a vendor or were tried before. Each answer
waits here for your review. Nothing is applied until you confirm it.
Skipped: 2 Waves plugins (always Waves Audio) · 1 in quarantine
☐ Include my own edits (3 more, 3 AI calls)              -> live-updates the count and the AI calls
First: Plug A, Plug B, Plug C, …
                                                        [Cancel] [Investigate 5]
```

The primary button names the action and the count. The agent picker (`pickAgent`, `app.js:4339-`) runs
after this dialog, as today. Esc / backdrop cancel. Focus starts on the primary button.

### 6.7 Activity strip

One line per job concerning the section (AI batches of its targets, the capture job in Pictures, local jobs
of the section): label ("Re-investigating vendors", "Capturing pictures", "Re-scan"), progress bar
(`.batch-progress`), summary line (`batchSummaryLine`, `app.js:5528-5532`, generalized), Stop. A finished job
stays as "Finished …: 12 done, 1 failed [Details] [Dismiss]" until dismissed or a new job of that kind
starts; Details expands the failed items with reasons and per-item changes ("vendor: — -> Acme"). Interrupted
jobs: "Interrupted by a restart: 37 not done. [Resume] [Dismiss]" (Resume shows the confirm again with AI
cost). After a Pictures job that replaced pictures with stale FL thumbnails:
"12 FL Studio thumbnails show the older picture. [Update them]" (7.7). Row marks keep using
`paintBatchRows` (`app.js:5592-5619`) and the capture marks (`applyCaptureStatus`, `app.js:5243-5256`).
`aria-live="polite"` on the summary lines.

### 6.8 Empty, loading, error states

- Loading: keep current rows and show a spinner in the filter chip being loaded (no "Loading…" flash once data
  exists, as `loadReview` does at `app.js:4729`).
- Empty per filter: Vendor/missing "Every plugin has a vendor."; ambiguous "Nothing ambiguous."; inferred "No
  inferred vendors left to confirm."; waiting "No answers waiting."; Type/conflicting "No type disagrees with
  FL Studio or with its categories."; Pictures/carried_over "No Waves plugin shows its bundle's picture any
  more."; search with no match: "No plugin matches that search."; generic "Nothing here."
- Errors: `handleActionError` toasts (existing); the list keeps the previous data; a failed preview keeps the
  menu closed with the error toast.

### 6.9 Accessibility and responsiveness

- Switcher and chips: `role="tablist"`/`role="tab"`, `aria-selected`, arrow-key movement between tabs, counts
  in the accessible name ("Missing, 8 plugins").
- Verb menus: `aria-haspopup="menu"`, `aria-expanded`, arrow keys, Esc returns focus to the button.
- Checkboxes keep `aria-label="Select <name>"` (`app.js:4497`); the master checkbox has `aria-checked="mixed"`
  for some.
- Provenance and state badges carry text, never color alone.
- Narrow windows (< 720 px): the switcher and chip rows scroll horizontally (`overflow-x: auto`, no wrap);
  the toolbar wraps (`.review-toolbar` is already `flex-wrap: wrap`, `style.css:1308`); verb buttons collapse
  into one "Re-do ▾" menu with the four verbs as sub-groups.
- Colors only via existing CSS variables (`--ok-soft`, `--warn`, `--danger-soft`, `--fg-3`, …); no new
  hard-coded colors. New CSS goes in `style.css` next to `.review-toolbar` (`style.css:1308-1322`).

### 6.10 `index.html`

Replace `index.html:351-424` with one container:

```html
<div class="actions-group" data-group="metadata">
  <div class="segmented" id="metadata-sections" role="tablist" aria-label="Metadata sections">…5 buttons with data-section and .seg-count[data-count]…</div>
  <div class="segmented small" id="metadata-vendor-view" role="tablist" hidden>…Plugins | Vendors…</div>
  <div id="metadata-banner"></div>
  <div class="chip-row" id="metadata-filters" role="tablist" aria-label="Filters"></div>
  <p class="hint" id="metadata-hint"></p>
  <div class="review-toolbar" id="metadata-toolbar"></div>
  <div class="metadata-activity" id="metadata-activity" aria-live="polite"></div>
  <div class="card-list" id="metadata-list"></div>
  <div class="view-toggle" data-view-for="actions"></div>
</div>
```

The section hints reuse today's texts (`index.html:364, 380, 386, 391, 397, 403-408, 414-420`), adjusted per
filter (e.g. Inferred keeps `index.html:380`).

---

## 7. Pictures deep-dive

### 7.1 Picture states

| State | How identified | Shown as | Bulk re-capture / find | Counted |
|---|---|---|---|---|
| None | no file | "No picture" | yes | Missing |
| Own, automatic | meta `source IN ('auto-capture','vst3-snapshot')`, `owner_set=0` | "Captured" / "VST3 snapshot" | yes | |
| Own, owner-chosen | `owner_set=1` (hand capture, applied candidate, link, crop, legacy rows of P1.3/P1.4) | "Your choice" | only with "Include pictures you chose" | Your choices |
| Shared layout | `provenance='layout'`, `copied_from` = sibling key | "Same window as C1 comp Stereo" | yes (replaced when its source is re-captured, or individually) | |
| Carried over | `provenance='bundle'` | "Carried over from the bundle" (warning tone) | yes, first in order | Carried over (attention) |

A meta row whose mtime doesn't match the file (`picture_info`, `pictures.py:213`) means something replaced the
file outside VEXT's paths: treated as own, `owner_set=1` (conservative).

### 7.2 Inheritance stops

- Remove the copy in `_run_scan` (`scan_service.py:274-278`) and the `waves_variants` list
  (`scan_service.py:244, 267-268`). New variants start with no picture (Missing).
- `plugin_locations.copy_picture` stays for relocations (`relocate`, `recover_pictures`): those copy a
  plugin's *own* picture to its new path and keep its provenance.
- The old bundle row's picture (`key(bundle path)`) remains an orphan file listed by Database > Metadata as
  "image only" (`metadata_archive.py:335-339`); it is the evidence used by P1 and by Undo of a removal, so the
  repair never deletes it.

### 7.3 Re-capture job changes (`app/plugin_host.py`)

1. **Capture to a temp file, swap on success.** `_capture_one` passes `--capture <cache/pictures/capture-tmp/
   <key>.<pid>.png>` instead of `image_path` (`plugin_host.py:1962, 1970-1974`); `_use_snapshot` decodes into
   the same temp dir (`:1870-1874`). On `ok`, the lane calls `pictures.set_picture(..., source='auto-capture'
   | 'vst3-snapshot', owner_set=0, reason='capture'|'snapshot')`. On failure the temp file is deleted and the
   current picture is untouched (today a partial write could only happen on success, but a replace must never
   leave a plugin without its old picture). The temp dir is outside `IMAGES_DIR` (watcher,
   `plugin_watch.py:235`).
2. **`replace` flag.** `pictures_start(rows, ..., replace=False)`; the web layer with `replace=True` stops
   filtering out rows that have a picture (`web.py:1440-1445` becomes `if body.only_missing and not
   body.replace`). The new run endpoint always passes explicit eligible rows with `replace=True`.
3. **Enqueue.** Make `pending`, `busy_vendors` and `turn` job-level state (today locals of `pictures_start`,
   `plugin_host.py:2107-2109`). `pictures_enqueue(rows)` appends rows not already pending/running/done in this
   job, increments `_pictures["total"]`, and `notify_all`s; if no job runs it starts one. If the job is
   cancelling, enqueue raises -> 409 "The capture is stopping; try again in a moment."
4. **Order.** Within a job: carried-over first, then missing, then the rest; inside each group
   `_picture_order` (known load time) as today (`plugin_host.py:1799-1810`). Waves stays one at a time
   (vendor key `"waves"`), interleaved with other vendors in the second lane.
5. **Snapshot rule.** The VST3 snapshot is used first (as today) unless the current picture's source is
   already `vst3-snapshot` (the owner is asking for a real window capture), in which case
   `_capture_one` runs directly.
6. **Catalog-only formats**: FL-NATIVE and AAX cannot be opened or captured and are ineligible.
   The official FL Studio VSTi remains eligible through normal VST2/VST3 hosting.
7. **Can't open**: rows with `host_issue` are not eligible (4.3); a capture that fails keeps the old picture
   and records the failure (`_record_picture`), shown in the Capture failed filter with "Find online".
8. **Persistence**: the job row in `metadata_jobs` (5.3) with item states; `picture-capture.json` keeps
   per-plugin results as today.

### 7.4 Waves layout sharing

When `share_layouts` is on (default), a capture job queues **one representative per layout group** among the
eligible rows: the first by `waves._LAYOUT_ORDER` (`waves.py:140`: Stereo, Mono/Stereo, none, Mono). After the
representative's success, each eligible sibling in the group gets a copy via `set_picture(...,
provenance='layout', copied_from=<rep key>, source=<rep source>, owner_set=0, reason='capture')`. A sibling
with an owner-chosen picture is never overwritten by sharing (even when "Include pictures you chose" is
ticked: sharing is not an explicit request for that plugin). A sibling the owner asks for explicitly (one
row, or selected without its representative) is captured itself. If the representative fails, the next
sibling in layout order becomes the representative (the job tries the group until one succeeds or all fail).
The preview reports `waves.layout_shared` (captures saved).

Rationale: the Mono and Stereo components of one Waves plugin open the same editor, so one capture is
correct for all of them; different plugins of one bundle (C1 comp vs C1 gate) are never grouped (`_split`
removes only the layout suffix). See Q3.

### 7.5 Concurrency limits

- One capture job, 2 lanes (`PICTURE_JOBS`), never two plugins of one vendor key (Waves: never two Waves).
  ~180 Waves variants with sharing on ≈ 90 captures, serialized; at ~10-20 s per Waves load+draw that is
  15-30 minutes. The confirm says "Waves plugins are captured one at a time: about M minutes for them" (M
  from known `load_s` in host-status, else 15 s each).
- AI image investigations (`image` target) may run while capturing; a capture that succeeds does not discard
  waiting candidates.
- A full scan during a capture: rows may disappear; the lane already holds the row (host_path), the
  `set_picture` call writes by host_path and the meta is keyed by picture key, so nothing breaks; the item is
  reported done.

### 7.6 Apply of a web candidate (replace rules)

`apply_suggestion(conn, suggestion_id, replace)`:

| Current picture | Apply |
|---|---|
| none | sets it |
| carried over, shared layout, own automatic (`owner_set=0`) | **replaces it** (backup first); no extra confirm: the owner explicitly chose this candidate |
| owner-chosen (`owner_set=1`) | replaces only with `replace=true`; the UI asks "Replace the picture you chose for <name>? The current one is kept as a backup (Undo)." |
| owner's link candidate (`origin='link'`) | replaces (today's rule, `review.py:287-288`) |

The picker's hint "Apply never replaces one" (`app.js:5129`) changes to describe these rules.

### 7.7 FL Studio thumbnails

- A VEXT thumbnail is **stale** when its mark's key is a catalog plugin's picture key and either that
  picture's `mtime_ns` differs from the mark's, or the plugin has no picture any more. Parse
  `_VEXT_MARK_KEY` (`fl_reorganize.py:72`): `"<key>:<mtime_ns>@<height>"`, legacy marks without `@`.
- `fl_reorganize.stale_thumbnails(conn, plugin_ids=None) -> [{plugin_id, fst, reason}]`: walks the browse
  tree like `fix_all_pictures` (`fl_reorganize.py:740-757`) with `_plugin_for_fst`.
- `fl_reorganize.refresh_for_plugins(conn, plugin_ids) -> {updated, removed, kept, backup}`: for each matched
  `.fst`: VEXT picture exists -> `_Pictures(root, True, replace=False, height=<the existing thumbnail's
  height from its mark, else its pixel height if in THUMB_SIZES, else 256>).place(...)` (refreshes only
  VEXT-marked thumbnails; FL's or the owner's are kept, `fl_reorganize.py:219-222`); VEXT picture gone and
  the thumbnail is VEXT-marked -> back it up (`_back_up`, `:232-242`), delete it and remove the `Bitmap` line
  from the `.nfo`. Never touches unmarked thumbnails.
- `inventory()` adds `stale_vext` to its counts and an issue "VEXT's picture changed since (Update)" per
  entry (`fl_reorganize.py:524-578, 613-621`), so the FL Database tab shows it too.
- Trigger: never automatic. After any picture job (capture, repair, apply from the list), the activity strip
  calls `GET /api/fl-database/stale?ids=<plugins changed>` and offers "Update them". The `can_add_picture`
  count (`fl_reorganize.py:618`) keeps its meaning.

### 7.8 One-time "Waves pictures" repair

Shown as a banner in Pictures while `summary.waves_repair.carried_over > 0`:

```
35 Waves plugins show their bundle's picture: it was copied to each of them when Waves plugins
started being listed one per shell plugin. They are marked "Carried over".
[Re-capture them (35)] [Review them] [Remove these pictures…]
```

- **Re-capture them**: `run` with verb `recapture`, scope = filter `carried_over`, `share_layouts` on. After
  the job, carried-over pictures that could not be replaced stay (marked) and the banner changes to "8
  couldn't be captured. [Find them online] [Remove these pictures…]".
- **Review them**: switches to the Carried over filter.
- **Remove these pictures…**: confirm "Remove the carried-over picture of N Waves plugins? They will show
  no picture until they are captured or found online. Each one is kept as a backup (Undo on its row)." ->
  `POST /api/pictures/waves-repair {action:'remove'}` (local job `waves_repair`): `set_picture`-style backup,
  `delete_with_variants`, meta row deleted. Then offers the FL thumbnail update (7.7, reason `removed`).
- **Detect** runs automatically as P1 and again from "Check pictures" (Re-analyze). No dismiss button: the
  banner disappears when the count is 0.

### 7.9 Manual pictures are never lost

Every path that replaces or removes a picture goes through `set_picture` / the backup step (5.7), including
`DELETE /api/plugins/{id}/image`. Undo is per plugin (row and plugin sheet: "Undo picture change" while
`history > 0`, showing the previous thumbnail in a tooltip). Backups appear in Configuration > Storage as
"Replaced plugin pictures" (`kind: backup`, permanent-delete warning, `storage.py:5-8`).

---

## 8. Waves specifics

### 8.1 Size semantics (defect 1)

Decision: **every Waves variant shows its bundle's size; every total counts each bundle (disk key) once.**
Justification: the size of a plugin answers "how much disk does this plugin need", which for a variant is the
whole bundle it loads; totals answer "how much disk does the library use", where a bundle must count once.
Today's "first variant carries it" answers the second question by corrupting the first (a random variant
shows 30 MB, its siblings 0 B).

Changes:

| Place | Today | Change |
|---|---|---|
| `waves.expand_records` (`waves.py:211-213, 240`) | `size_bytes` only on `i == 0` | every variant `rec["size_bytes"]`; docstring updated |
| new `db.disk_key(row)` / `db.unique_size(rows)` | — | `waves.bundle_path(host_path).lower()` for WAVES else `host_path.lower()`; sum of `size_bytes` over distinct disk keys (max per key) |
| `/api/dashboard` `total_size_bytes` (`web.py:279`) | sum of rows | `unique_size(rows)` |
| `/api/dashboard` `tally(..., with_size)` (`web.py:255-263`) for by_format, by_vendor (`:282, 287-288`) | sum per group | per group `unique_size(group rows)` |
| `/api/dashboard` `quarantine_size_bytes` (`web.py:304`) | sum | `unique_size` (Waves variants are never quarantined, `dedup.py:151-152`, but the rule is general) |
| `_unified` `group_size_bytes` (`web.py:417`) | sum of copies | `unique_size(members)` (not used by the frontend today; kept correct) |
| `/api/plugins`, `/api/plugins/{id}` rows | — | add `size_shared_with: n` (rows sharing the disk key, 1 for normal plugins) |
| Browse size cell (`app.js:1323`) | `fmtSize(size_bytes)` | same value; when `size_shared_with > 1`: title "Shared by the N plugins of the C1 bundle" and a subtle "shared" suffix in Table view |
| Plugin sheet Size (`app.js:1411, 1506`) | size | "30.2 MB (the C1 bundle, shared by 3 plugins)" |
| `report.write_database_md` (`report.py:67`) | per row | same value, with " (shared)" when shared; a footnote line with the unique total |
| Browse sort by size (`index.html:195, 216`; `sortRows`, `app.js:1229-1238`) | per-row value | unchanged (now meaningful) |
| `dashboard.js` (`:205, 227-228, 255-264, 362, 417-423`) | uses server sums | no change; "about X per plugin" stays total/count |

Migration: the size backfill of 5.6 fixes existing rows immediately; the next scan writes the same values.

### 8.2 Other Waves differences in Metadata

| Area | Waves behavior | Spec |
|---|---|---|
| Vendor | always `Waves Audio`, `vendor_source='default'` | never Missing/Inferred; Re-investigate skips them; FL disagrees ignores WAVES (FL says "Waves", `fl_database.py:213`) |
| Type | root default `effect` for every Waves plugin (`config.py:223`), basis `root_default` -> Inferred | Re-analyze / scan derive from curated categories when they include an instrument slug (5.4.3), so Waves instruments become `synth` |
| Categories | curated by bundle name (`scan_service.py:347-348`) | Re-analyze re-applies them; AI categories per variant |
| Links | stored per variant; the product page is usually per bundle | prompt hint (5.5.5); Apply's "Also fill the other N plugins of this bundle" (`siblings`, default on for WAVES, 5.2.7) |
| Pictures | layout sharing (7.4); carried-over repair (7.8); Waves captured one at a time | |
| Re-scan | per bundle; needs the cached shell names (`waves.cached_shell_names`, `waves.py:198-206`) | a variant missing from the expanded list fails with the licence hint; if the shell isn't listed yet, the bundle row is stored as is |
| FL thumbnails | matched by shell version + name (`fl_records.py:119-125`) | refresh per variant (7.7) |

---

## 9. Edge cases, failure modes, performance, concurrency

### 9.1 Edge cases

- **Row deleted while queued** (a scan removed it): AI -> failed "left the catalog" (5.5.3); capture -> done
  (writes by host_path; orphan picture shows in Database > Metadata); local -> skipped "no longer in the
  catalog".
- **Manual edit while an AI redo runs**: the answer is stored; Apply then sees `vendor_source='manual'` and
  skips unless `overwrite_manual`.
- **Owner applies a suggestion while a redo for the same row is running**: the redo clears the column when
  its answer arrives (5.5.2) and stores the new answer; the row shows it as Waiting again (expected: the owner
  asked again).
- **Shell names cache invalid** (Waves update): `cached_shell_names` keys on size+mtime
  (`waves.py:198-206`), so a re-scan after an update stores bundle rows until `waves_watch` lists the shell
  again and requests a scan (`waves_watch.py:56-79`).
- **AAX without Pro Tools**: never listed, never selected (5.5.1).
- **Picture file replaced by hand outside VEXT**: meta mtime mismatch -> treated as owner-chosen (7.1).
- **Two copies of one plugin (VST2 + VST3)**: separate rows; the Duplicate picture filter will list them
  if their pictures are identical and they are not Waves layout siblings. That is intended (one may be a
  copy the owner made); the badge says "Same picture as <name> (VST2)".
- **Undo after the plugin was relocated**: history is keyed by picture key; `relocate` copies the picture to
  the new key (`plugin_locations.py:54-65`) but not the history. `picture_history` lookups use the plugin's
  current key, then keys from `plugin_locations` for the same plugin id (aliases), newest first.
- **Disk full / unwritable backup dir**: `set_picture` raises before deleting anything; the item fails with
  "Couldn't keep a backup of the current picture: <error>". Never replace without a backup.

### 9.2 Performance budget (1 000 plugins + 180 Waves)

| Operation | Budget | How |
|---|---|---|
| `GET /api/metadata/summary` | < 150 ms | one `catalog_plugins`, one categories map, one suggestions read, one picture index, meta rows; no host_issue |
| `GET /api/metadata/{section}` (non-Pictures) | < 250 ms | as above for one section |
| `GET /api/metadata/pictures` | < 600 ms | `host_issue` with memoized `find_shell` per version and the shell-names cache read once; capture results read once |
| List rendering | first paint < 100 ms | 200 rows per page; selection is data-level |
| Re-analyze all | < 5 s | SQL + in-memory passes, no plugin reads |
| Re-scan all | similar to a full scan's read phase (`dir_size_bytes` per bundle) | background job, progress per item |
| P1 migration | < 3 s | scandir + size compare + few byte compares |
| P2 hashes | background, ~1 GB of PNG at most | 50 per commit, after startup |
| Polling | 1 request / 1.2 s while jobs run | single `/api/metadata/activity` |

### 9.3 Concurrency with scans and watchers

- Local jobs and full scans share `scan_service._scan_lock`: never interleaved.
- `plugin_watch` detects changes of `IMAGES_DIR` `.png` files and only bumps its sequence (UI refresh,
  `plugin_watch.py:252-256`); capture writes cause such bumps, which is fine. Backups and temp captures are
  outside `IMAGES_DIR`.
- `waves_watch` may request a scan while a capture of Waves plugins runs: the scan waits for any local job,
  not for the capture; rows can be replaced by the scan (same host_path keeps the id via `upsert_plugin`
  `ON CONFLICT(host_path)`), so captures keep working.
- AI batches write only `enrichment_suggestions`, `vendor_suggestions`, picture suggestion tables and
  attempts; they run alongside everything (SQLite `timeout=30`, `db.py:178`).

---

## 10. Test plan

Python tests are standalone scripts per file (`tools/README.md`: "Run one Python test file per process"),
using a temp `VEXT_ROOT` set before importing `app.config` and pytest fixtures where existing files do
(`tools/tests/test_ai_batches.py:1-25`, `test_picture_capture.py:1-25`).

### 10.1 New and extended Python tests

`tools/tests/test_metadata_sections.py` (new)
- Each filter definition of section 3 on a seeded catalog (one row per case), including: ambiguous rows are
  not Missing; Inferred vendor; FL disagrees ignores WAVES and canonicalizes; Type conflicting (FL and
  categories); Categories inferred only for heuristic/propagated; Links with the Link select; Pictures
  carried over / duplicate / layout excluded.
- Attention counts never double count; `metadata_total` equals the sum rule of 3.4.
- `matches(row, q)` equals the JS rule (same fixtures as the UI check 10.2).
- `resolve` for ids / filter+q / section; `eligibility` skip reasons (quarantine, flagged, manual, Waves vendor,
  default vendor, already claimed).

`tools/tests/test_rescan_analyze.py` (new)
- `analyze(None, False)` extraction: run the old `_run_scan` passes and the new ones on the same fixture DB,
  compare `plugins` and `plugin_categories` dumps (golden equality).
- `rescan_rows` on a fake VST3 bundle: vendor/version/size updated; manual vendor/type/name kept; links,
  pictures, suggestions (except equal ones), attempts untouched; missing file -> failed reason; quarantined ->
  skipped; does not un-ignore.
- Waves: fake bundle + `names_of` cache; re-scan updates variants; a variant missing from the listing fails
  with the licence hint.
- Refresh mode: inferred vendor cleared and recomputed; heuristic categories recomputed, manual/moduleinfo
  kept; root_default type replaced by a curated instrument category; heuristic "Bass" does not override.
- Suggestions made moot are dropped (5.4.4).

`tools/tests/test_ai_batches.py` (extend)
- `mode="redo"` selects ids that already have a value; `missing` unchanged.
- Redo clears the target's columns before storing (an empty field in the new answer does not keep the old one).
- A plugin deleted mid-batch ends `failed`, not `running`.
- AAX without Pro Tools never selected.
- Persistence: a running batch's row in `metadata_jobs`; simulated restart marks it interrupted; resume queues
  only the remaining ids.

`tools/tests/test_picture_capture.py` (extend)
- Capture writes to the temp path; on success the old picture is backed up and replaced; on failure the old
  picture is unchanged.
- `replace=True` captures rows that have a picture; `only_missing` default unchanged.
- Enqueue into a running job: dedup, total grows, order (carried over first).
- Snapshot skipped when the current source is `vst3-snapshot`.
- Layout sharing: representative order, siblings get `provenance='layout'`, owner-chosen sibling untouched,
  fallback representative after a failure.

`tools/tests/test_waves_and_support_libs.py` (extend)
- `expand_records` gives every variant the bundle size; `unique_size` counts a bundle once; dashboard totals
  use it.
- The scan no longer copies a bundle's picture to variants.
- P1 backfill: byte-identical copies marked `bundle`; a variant captured since (different bytes) stays `own`;
  missing `kb.png` fallback by identical bytes across different layout bases; a lone row without meta and
  with an ok capture result -> `auto-capture`, else `owner_set=1`.

`tools/tests/test_picture_history.py` (new)
- `set_picture` backs up, records history, keeps 5 per key; Undo restores and is undoable; `DELETE /image`
  backs up; backup failure prevents replace.
- `apply_suggestion` replace rules of 7.6.

`tools/tests/test_fl_database.py` (extend)
- `stale_thumbnails` for changed and removed pictures; `refresh_for_plugins` updates VEXT-marked thumbnails at
  their own height, removes ones whose picture is gone (with backup and `.nfo` Bitmap line removal), never
  touches unmarked ones; inventory `stale_vext` count.

API tests (FastAPI `TestClient`, in `test_metadata_sections.py`): summary/list shapes; preview counts equal
run counts; apply membership-independent with `overwrite_manual` false/true; `use-fl` endpoints; 409 cases.

### 10.2 UI checks (headless Chromium over CDP)

No jsdom in the repo; drive the real page against a backend started with a temp `VEXT_ROOT` seeded by a
fixture script (the same seeding as 10.1), with fake AI agent and capture (monkeypatched backend), in headless
Chromium via the DevTools protocol. Scenarios:

1. Section switcher shows five sections with attention counts equal to `/api/metadata/summary`; Metadata group
   count equals `metadata_total`; legacy `navigate('actions',{chip:'ambiguous'})` opens Vendor > Ambiguous.
2. Each filter chip count equals the list length with an empty search; the default filter rule picks the first
   non-empty one; the last pick is remembered across a reload.
3. Search narrows the list instantly; "Everything listed" preview count equals the visible row count.
4. Selection: click, Shift+click range, Ctrl+A in the list, Esc, master checkbox tri-state; changing the filter
  prunes the selection.
5. Re-investigate Selected: confirm text shows N AI calls and skip reasons; "Include my own edits" updates the
  count; after the fake agent answers, rows show suggestions and the activity strip shows Finished.
6. Apply waiting on a row whose field is a manual edit asks before replacing.
7. Re-scan Everything listed: activity shows "Waiting for the scan in progress" when a scan holds the lock,
  then progress; changed fields appear in Details.
8. Pictures: Waves banner visible with seeded carried-over pictures; Re-capture them -> fake capture
  succeeds for representatives, siblings show "Same window as …"; Undo on a row restores the previous
  thumbnail; FL "Update them" offer appears and calls the refresh endpoint.
9. Restart the backend during a fake AI batch: the strip shows Interrupted with Resume; Resume asks again.
10. Narrow viewport (600 px): chip rows scroll, verbs collapse into "Re-do ▾"; dark and light themes have no
   hard-coded colors (computed styles use variables).
11. Keyboard only: tab through switcher (arrows), chips, toolbar, verb menu (arrows, Esc), rows (Up/Down,
   Space).

---

## 11. Implementation plan

Each task is one focused change with its tests. "M" = mechanical (suitable for a cheaper model given this
spec), "J" = needs judgment. Dependencies in brackets.

### Backend

| # | Task | Files / functions | Type | Deps |
|---|---|---|---|---|
| B1 | Schema: new columns and tables (`plugin_type_basis`, `fl_vendor`, `picture_meta` columns, `picture_history`, `metadata_jobs`) in `_migrate` | `app/db.py` `_PLUGIN_COLUMNS_ADDED_LATER`, `_ensure_picture_tables`, new `_ensure_metadata_jobs_table` | M | — |
| B2 | Waves sizes: `expand_records`, size backfill, `disk_key`/`unique_size`, dashboard/unified/quarantine sums, `size_shared_with`, report | `app/hosting/waves.py`, `app/db.py`, `app/web.py` `dashboard`, `_unified`, `list_plugins`, `get_plugin`, `app/report.py` | M | B1 |
| B3 | `pictures.set_picture` + backups + history + Undo/history endpoints + `DELETE /image` backup + Storage item | `app/pictures.py`, `app/web.py`, `app/storage.py` | J | B1 |
| B4 | Rewire picture writers to `set_picture` (apply, crop, manual capture, snapshot, `_picture_saved`, `copy_picture` meta columns); apply replace rules 7.6 | `app/pictures.py`, `app/review.py` `_apply_pictures`, `app/web.py` `host_capture`, `app/plugin_locations.py` | J | B3 |
| B5 | Stop Waves inheritance in the scan; P1 provenance backfill; P2 hash job hook | `app/scan_service.py:244, 267-268, 274-278`, `app/db.py` (backfill fn), `app/metadata_jobs.py` (picture_check) | J | B1, B3, B7 |
| B6 | Extract `analyze()` with golden test; add `plugin_type_basis` bookkeeping (scanner, upsert, derived, manual) and the trusted-categories type rule; `fl_vendor` in `set_fl_info` | `app/scan_service.py`, `app/scanner.py`, `app/db.py`, `app/enrichment.py`, `app/vendor_org.py` | J | B1 |
| B7 | `app/metadata_jobs.py`: local job registry, scan lock, persistence, restart → interrupted, stop/resume/dismiss | new module, `app/web.py` startup | J | B1 |
| B8 | `rescan_rows`, refresh mode, moot-suggestion drop | `app/scan_service.py` | J | B6, B7 |
| B9 | `ai_batch` redo mode, column clearing, write robustness, catalog visibility, persistence hooks; `BatchStart.mode`; Waves prompt hint | `app/ai_batch.py`, `app/web.py`, `app/codex_research.py` | J | B7 |
| B10 | Capture job: temp+swap, `replace`, enqueue, order, snapshot rule, layout sharing, persistence | `app/plugin_host.py`, `app/web.py` `pictures_capture` | J | B3, B4, B7 |
| B11 | `app/metadata_sections.py`: filters, counts, rows, resolve, eligibility; `review._is_member` delegation; links `changed` | new module, `app/review.py` | J | B1, B6 |
| B12 | Endpoints: summary, list, preview, run, activity, apply/discard, use-fl | `app/web.py` (or a new router module `app/metadata_api.py` included like `review.router`) | M (given B11) | B8-B11 |
| B13 | FL thumbnails: `stale_thumbnails`, `refresh_for_plugins`, inventory `stale_vext`, endpoints | `app/fl_reorganize.py`, `app/web.py` | J | B3 |
| B14 | Waves repair endpoint (`detect`/`remove`/`recapture`) | `app/web.py`, `app/metadata_jobs.py` | M | B5, B10, B12 |

### Frontend

| # | Task | Files / functions | Type | Deps |
|---|---|---|---|---|
| F1 | Markup + state + navigation: sections, vendor view toggle, filter chips, legacy `chip` mapping, `loadStats` via summary, dashboard links | `app/static/index.html:351-424`, `app.js:632-676, 1009-1048`, `js/dashboard.js:83-88` | M | B12 |
| F2 | Lists: `loadMetadata`, per-section row renderers (split `reviewRowHtml`), Vendors view (reuse vendor sites), pagination, empty states, hints | `app.js` (review block `4478-4907`, vendor sites `5381-5525`) | J | F1 |
| F3 | Selection model (range, keyboard, master checkbox) | `app.js` | M | F2 |
| F4 | Verb menus, `confirmScopeDialog`, preview/run, row ⋯ extras (`contextmenu.js` `opts.extra`), Use-FL buttons, Apply/Discard via new endpoints | `app.js`, `js/contextmenu.js`, `style.css` | J | F3, B12 |
| F5 | Activity strip: single poll, AI/capture/local lines, interrupted/resume, finished details, FL thumbnail offer | `app.js` (`refreshBatch`, `loadCaptureStatus`, `renderCaptureBlock` → replaced) | J | F4, B13 |
| F6 | Pictures section: thumbnails, provenance badges, Undo, Re-capture/Find again, Waves banner, picker hint text; remove old chips/panes, `loadAmbiguous`, old review endpoints usage; then remove `/api/ambiguous` and unused review list endpoints | `app.js`, `index.html`, `style.css`, `app/web.py`, `app/review.py` | J | F5, B14 |
| F7 | Plugin sheet: size shared text, Undo picture change, picture source text | `app.js:1411, 1506, 1827-1886` | M | B2, B3 |

### Tests and docs

| # | Task | Type | Deps |
|---|---|---|---|
| T1 | Python tests of 10.1, written with each backend task | M/J | per task |
| T2 | CDP UI scenarios of 10.2 | J | F6 |
| D1 | CHANGELOG entry; update the Metadata hints in `index.html`; mention backups in `docs/SAFETY.md` ("Pictures VEXT replaces are backed up") | M | F6 |

Order: B1 → (B2, B3, B6, B7 in parallel) → B4, B8, B9 → B5, B10, B11 → B12, B13 → B14 → F1 → F2 → F3 → F4 →
F5 → F6 → F7 → T2 → D1. The backend can ship before the frontend switch (5.9): old UI keeps working, sizes
and inheritance fixes are visible immediately.

Rollout: one PR per group (B1-B5 "data and pictures", B6-B12 "jobs and endpoints", F1-F7 "UI"), each on a
topic branch, rebase-merged (repo workflow). Every task ends with the repo's backup + build step
(`tools/build/build_release.ps1`). Migration runs on first start of the new build; it is additive (5.6), so
rolling back to an older build loses only the new features (carried-over pictures stay marked in a table the
old build ignores; backups stay on disk).

---

## 12. Open questions (each with the default to use)

| # | Question | Default |
|---|---|---|
| Q1 | Should the Metadata group count (and sidebar badge) include anything from Pictures? | Include only **carried-over** pictures (wrong data), not missing ones (cosmetic, as today) |
| Q2 | Should Inferred categories (all guessed by heuristic/propagation) count as attention? | No: only Missing counts, as today |
| Q3 | Waves layout sharing (one capture for Mono/Stereo/Mono-Stereo of one plugin): on by default? | On, with the checkbox in the confirm; any sibling can still be captured on its own |
| Q4 | Carried-over pictures that cannot be re-captured: keep them (marked) or remove them automatically? | Keep them marked; the banner offers "Remove these pictures…" explicitly |
| Q5 | Should a full scan also apply the new "trusted categories override the folder default type" rule, or only Re-analyze? | Both (it fixes Waves and other instruments typed `effect` by their folder); heuristic categories never override |
| Q6 | Re-investigate Everything in a section can mean hundreds of AI calls. Cap it? | No cap; the confirm states the exact number of AI calls and the batch can be stopped. The "Investigate N new" button keeps its chunk size |
| Q7 | Add a link health check (dead store/KVR links) as a Links filter? | Not in this work; later as a no-AI local job |
| Q8 | Retention of picture backups | Newest 5 per plugin, clearable in Configuration > Storage |
| Q9 | Should FL thumbnails be refreshed automatically after a picture change? | No; offered with one click (SAFETY: explicit changes to FL's database) |
| Q10 | Flagged plugins: allow Re-investigate? | No (consistent with today's `status='ok'` AI rule); they are listed with the skip reason |
| Q11 | Quarantined plugins: list them? | Yes, with a badge; bulk verbs skip them; one-row Re-investigate allowed |
| Q12 | Should the Vendors view's links apply to vendors with an owner-entered website (`vendors.source='manual'`) without asking? | Same as today: `apply_vendor_suggestion` keeps existing links and only fills/marks missing ones (`db.py:1742-1749`); no extra confirm |
