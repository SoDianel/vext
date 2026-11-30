"""Optional tools for FL Studio's plugin database.

Only Installed/Effects and Installed/Generators scan records are sources.
New is never read, consumed, or modified. Organization keeps Vendor/Category
folders and thumbnail sizes. Plugin matching always follows the .nfo binary
field, never a display-name or a manual VEXT-to-FL link.
"""

import ctypes
import hashlib
import json
import os
import re
import shutil
import sqlite3
from app import fl_records
import stat
import time
from pathlib import Path

from app import db as dbmod
from app import fl_database
from app.config import DATA_DIR, FL_PLUGIN_DB_ROOT, IMAGES_DIR
from app.file_txn import FileTransaction
from app.fl_database import _FL_PATH, _WAVESHELL_RE, _bundle_root, _parent_folder
from app.scanner import normalize_name

PRESET_GLOB = "*.fst"


_INVALID_FOLDER_CHARS = '\\/:*?"<>|'
_WAVES_VENDOR = "Waves Audio"
_SECTIONS = ("Effects", "Generators")
_SCOPES = ("full",)
# Installed/<section>/<format> folders, in the order a duplicate stem is taken
# from for a complete reorganization: CLAP > VST3 > VST2 (this app's format
# priority), then FL's own; New last (its entries mirror these folders).
_FORMAT_FOLDER_PRIORITY = ("clap", "vst3", "vst", "fruity")


def _append_revision_stamps(conn, folder, stamps):
    if folder.is_dir():
        for path in sorted(folder.rglob('*')):
            if path.suffix.lower() in ('.nfo', '.fst', '.png') and path.is_file():
                if folder == _installed_root(conn) and any(p.lower() == 'new' for p in path.relative_to(folder).parts[:-1]):
                    continue
                stat = path.stat()
                stamps.append((str(path), stat.st_size, stat.st_mtime_ns))


def revision(conn):
    root = _plugin_db_root(conn)
    stamps = []
    for folder in (root / 'Effects', root / 'Generators', _installed_root(conn), Path(IMAGES_DIR)):
        _append_revision_stamps(conn, folder, stamps)
    metadata = [(r['id'], r['host_path'], r['vendor']) for r in dbmod.all_plugins(conn)]
    categories = dbmod.category_tags_by_plugin(conn)
    return hashlib.sha256(json.dumps([stamps, metadata, categories], sort_keys=True).encode()).hexdigest()


def _safe_folder_name(name: str) -> str:
    cleaned = "".join(c for c in name if c not in _INVALID_FOLDER_CHARS).strip().rstrip('. ')
    return cleaned or "Unknown"


# ---------- thumbnails: <stem>.png + <stem>.nfo ("Bitmap=<stem>.png"), both hidden ----------
# FL's browse tree shows a picture for a plugin when a hidden <stem>.nfo next
# to its .fst holds one line, "Bitmap=<stem>.png", and that hidden .png is
# there too (confirmed on this machine: Effects/accusonus/ERA 6 De-Breath.nfo
# is 26 bytes, exactly "Bitmap=ERA 6 De-Breath.png", no newline). VEXT writes
# its own pictures the same way, 256 px tall (the owner's size), and marks
# them in a PNG text chunk so a later run can tell its own thumbnails (safe to
# refresh) from any other (kept unless the owner asks to replace them).

# The three sizes FL's browser is standardized on (height in px -> name). The
# width follows each picture's aspect ratio. One size is chosen globally in the UI.
THUMB_SIZES = {256: "Large", 128: "Medium", 64: "Compact"}
THUMB_HEIGHT = 256  # default height
_VEXT_MARK_KEY = "VEXT-Picture"   # value: "<source mtime>@<height>" (a legacy mark has no "@")
_HIDDEN = stat.FILE_ATTRIBUTE_HIDDEN if hasattr(stat, "FILE_ATTRIBUTE_HIDDEN") else 0x2
_READONLY = 0x1
_NORMAL = 0x80


def _attrs(path: Path) -> int | None:
    try:
        return os.stat(path).st_file_attributes  # Windows only
    except (OSError, AttributeError):
        return None


def _is_hidden(path: Path) -> bool:
    a = _attrs(path)
    return bool(a and a & _HIDDEN)


def _set_hidden(path: Path, hidden: bool) -> None:
    a = _attrs(path)
    if a is None:
        return
    new = (a | _HIDDEN) if hidden else (a & ~(_HIDDEN | _READONLY))
    ctypes.windll.kernel32.SetFileAttributesW(str(path), new or _NORMAL)


def _write_hidden(path: Path, data: bytes) -> None:
    """Windows refuses to overwrite a hidden file (CreateFile with CREATE_ALWAYS
    fails with access denied unless the caller asks for the same attribute), so
    the attribute comes off first and goes back on after."""
    if path.exists():
        _set_hidden(path, False)
    path.write_bytes(data)
    _set_hidden(path, True)


def _read_nfo_fields(nfo_path: Path) -> list[tuple[str, str]]:
    try:
        text = nfo_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out.append((key.strip(), value.strip()))
    return out


def _bitmap_of(nfo_path: Path) -> str | None:
    return next((v for k, v in _read_nfo_fields(nfo_path) if k.lower() == "bitmap" and v), None)


def _write_bitmap_nfo(nfo_path: Path, png_name: str) -> None:
    """Points the .nfo at png_name, keeping any other line it already has
    (a plugin .nfo in the browse tree is normally only the Bitmap line)."""
    fields = [(k, v) for k, v in _read_nfo_fields(nfo_path) if k.lower() != "bitmap"] if nfo_path.exists() else []
    fields.append(("Bitmap", png_name))
    _write_hidden(nfo_path, "\r\n".join(f"{k}={v}" for k, v in fields).encode("utf-8"))


def _png_info(png_path: Path) -> tuple[tuple[int, int] | None, str | None]:
    """(size, mark): mark is the source stamp VEXT wrote into one of its own
    thumbnails, None for any other picture (FL's, the owner's). (None, None)
    for an unreadable file."""
    try:
        from PIL import Image

        with Image.open(png_path) as im:
            return im.size, (getattr(im, "text", None) or im.info).get(_VEXT_MARK_KEY)
    except (OSError, ValueError):  # unreadable or not an image
        return None, None


def _mark_for(stamp: str, height: int) -> str:
    """The VEXT mark a thumbnail carries: the source's mtime and the height it was made at."""
    return f"{stamp}@{height}"


def _thumbnail_bytes(src: str, stamp: str, height: int) -> bytes:
    """src resized to `height` px tall (one of THUMB_SIZES), width following the aspect ratio."""
    import io

    from PIL import Image, PngImagePlugin

    with Image.open(src) as im:
        im.load()
        w, h = im.size
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA")
        width = max(1, round(w * height / h))
        small = im.resize((width, height), Image.Resampling.LANCZOS)
    info = PngImagePlugin.PngInfo()
    info.add_text(_VEXT_MARK_KEY, _mark_for(stamp, height))
    buf = io.BytesIO()
    small.save(buf, "PNG", pnginfo=info, optimize=True)
    return buf.getvalue()


def picture_for_host_path(host_path: str) -> str | None:
    """VEXT's own saved picture for a plugin (same key as
    plugin_host.image_path(), not imported from there to keep this module free
    of the plugin host), or None when it has none."""
    import hashlib

    key = hashlib.sha1(host_path.lower().encode("utf-8"), usedforsecurity=False).hexdigest()[:16]
    path = IMAGES_DIR / f"{key}.png"
    return str(path) if path.is_file() else None


# ---------- native thumbnails: private originals of FL's own plugins ----------
# Only FL Studio's native plugins (their .nfo binary path is the %FLPath% template,
# the same marker app/fl_database.py reads) keep their original FL thumbnail. Before
# VEXT first overwrites one, the picture is copied once to VEXT's private data folder
# (never next to FL's files), keyed by the preset bytes so it follows the .fst when a
# later organization moves it. Nothing else is kept: other plugins' thumbnails are
# replaced in place (the transaction journal holds them only while the run is open).

NATIVE_ORIGINALS_DIR = DATA_DIR / "originals" / "native"


def _is_native_fst(fst: Path) -> bool:
    """True when the .nfo's binary path is FL's own plugin template (%FLPath%\\...)."""
    nfo = fst.with_suffix(".nfo")
    if not nfo.is_file():
        return False
    return any(k.lower() == "ps_file_filename_0" and "%flpath%" in v.lower()
               for k, v in _read_nfo_fields(nfo))


def native_original_path(fst: Path, nfo: Path | None = None) -> Path:
    """Where the private copy of a native plugin's thumbnail lives. Keyed by the plugin's binary path
    (its .nfo's ps_file_filename_0, read from `nfo` or beside `fst`) and the preset name, so it follows
    the .fst when a later organization moves it, and two plugins never share one."""
    nfo = nfo or Path(fst).with_suffix(".nfo")
    binary = next((v for k, v in _read_nfo_fields(nfo) if k.lower() == "ps_file_filename_0"), "") \
        if nfo.is_file() else ""
    identity = f"{binary.casefold()}|{Path(fst).stem.casefold()}"
    digest = hashlib.sha1(identity.encode("utf-8"), usedforsecurity=False).hexdigest()
    return NATIVE_ORIGINALS_DIR / f"{digest[:16]}.png"


def preserve_native_thumbnail(fst: Path, png: Path) -> Path | None:
    """Copies a native plugin's thumbnail to the private originals folder once (the first copy wins).
    Returns the private copy, or None when the entry is not a native plugin's or has no picture."""
    if not png.is_file() or not _is_native_fst(fst):
        return None
    target = native_original_path(fst)
    if target.is_file():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        shutil.copy2(png, temp)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    return target


def _sha1_of(path: Path) -> str | None:
    try:
        return hashlib.sha1(path.read_bytes(), usedforsecurity=False).hexdigest()
    except OSError:
        return None


def _still_native_picture(original: Path, png: Path) -> bool:
    """True when the thumbnail on disk is still FL's picture (the private original) or a resize VEXT made
    of it. A picture the owner put there since is not ours to re-derive from the original."""
    current = _sha1_of(png)
    last = original.with_suffix(".resized")
    return current is not None and current in {_sha1_of(original), last.read_text().strip() if last.is_file() else None}


def _remember_resize(original: Path, data: bytes) -> None:
    """Notes the sha1 of the resize VEXT just wrote, so the next resize still knows it is derived."""
    marker = original.with_suffix(".resized")
    temp = marker.with_name(f".{marker.name}.{os.getpid()}.tmp")
    temp.write_text(hashlib.sha1(data, usedforsecurity=False).hexdigest(), encoding="utf-8")
    os.replace(temp, marker)


_WAVES_VARIANT_RE = re.compile(
    r"\s+(?:mono|stereo|mono/stereo|m/s|ms|m2s|s2m|lcr|5\.0|5\.1|6\.0|6\.1|7\.0|7\.1|7\.0\.2|7\.1\.2|"
    r"surround|quad|ambisonics)$", re.IGNORECASE)


class _Pictures:
    """One run's thumbnail writing. `place(fst, picture)` puts VEXT's picture
    beside a filed .fst. A thumbnail VEXT made earlier is refreshed when the
    picture changed; any other one is kept unless `replace`, in which case a native
    plugin's original is first copied to VEXT's private originals folder
    (DATA_DIR/originals/native/), never next to FL's files. Every write is recorded in `txn`."""

    def __init__(self, root: Path, enabled: bool, replace: bool, height: int = THUMB_HEIGHT,
                 txn: FileTransaction | None = None):
        self.root, self.enabled, self.replace, self.height = root, enabled, replace, height
        self.txn = txn
        self.counts = {"added": 0, "updated": 0, "kept": 0, "current": 0, "missing": 0}
        self._bytes: dict[str, bytes] = {}
        self._done: set[str] = set()

    def _save(self, path: Path) -> None:
        if self.txn is not None:
            self.txn.save(path)

    def place(self, fst: Path, picture: str | None) -> None:
        if not self.enabled or str(fst).lower() in self._done:
            return
        self._done.add(str(fst).lower())
        png, nfo = fst.with_suffix(".png"), fst.with_suffix(".nfo")
        if not picture:
            self.counts["missing"] += 1
            self._restore_native(fst, png, nfo)
            return
        stamp = f"{Path(picture).stem}:{Path(picture).stat().st_mtime_ns}"
        updating = False
        if png.exists():
            status = self._existing_thumbnail(fst, png, nfo, stamp)
            if status in ("current", "kept"):
                self.counts[status] += 1
                return
            updating = True
        data = self._bytes.get(picture)
        if data is None:
            data = self._bytes[picture] = _thumbnail_bytes(picture, stamp, self.height)
        self._save(png)
        _write_hidden(png, data)
        self._save(nfo)
        _write_bitmap_nfo(nfo, png.name)
        self.counts["updated" if updating else "added"] += 1

    def _restore_native(self, fst, png, nfo) -> None:
        """A plugin without a VEXT picture keeps FL's look: if a previous run
        saved the native thumbnail privately, put it back."""
        original = native_original_path(fst)
        if png.exists() or not original.is_file():
            return
        self._save(png)
        _write_hidden(png, original.read_bytes())
        self._save(nfo)
        _write_bitmap_nfo(nfo, png.name)

    def _existing_thumbnail(self, fst, png, nfo, stamp) -> str:
        _, mark = _png_info(png)
        # Include source identity: different images can have the same modification time.
        if mark == _mark_for(stamp, self.height):
            if _bitmap_of(nfo) != png.name:
                self._save(nfo)
                _write_bitmap_nfo(nfo, png.name)
            return "current"
        if mark is None:
            if not self.replace:
                return "kept"
            preserve_native_thumbnail(fst, png)
        return "write"


def _installed_root(conn) -> Path:
    return Path(dbmod.get_setting(conn, "fl_plugin_db_root", FL_PLUGIN_DB_ROOT))


def _plugin_db_root(conn) -> Path:
    """The browsable tree's root ("Plugin database", parent of "Installed") —
    Effects/<Vendor-or-Category> destinations are built under here."""
    return _installed_root(conn).parent


def _build_path_index(conn):
    return fl_records.context(conn), {}


def _compute_destinations(row, plugin_id: int, mode: str, section: str, cat_map: dict) -> list[str]:
    """Shared by New\\-entry planning and the existing-tree reconcile pass —
    both need the exact same answer to "where should this plugin's .fst live
    right now, given today's VEXT data," so this is the one place
    that answer is computed."""
    destinations = []
    if mode == "vendor" and row["vendor"]:
        destinations.append(f"{section}/{_safe_folder_name(row['vendor'])}")
    elif mode == "category":
        for cat_name, _slug, _source in cat_map.get(plugin_id, []):
            destinations.append(f"{section}/{_safe_folder_name(cat_name)}")
    return destinations


def _source_nfos(conn, section: str, _scope: str):
    records = fl_records.installed(conn, section)
    rank = {n: i for i, n in enumerate(_FORMAT_FOLDER_PRIORITY)}
    records.sort(key=lambda r: (rank.get(r['nfo'].parent.name.lower(), len(rank)), str(r['nfo']).lower()))
    chosen = {}
    for record in records:
        chosen.setdefault(record['nfo'].stem.lower(), (record['nfo'], False))
    return sorted(chosen.values(), key=lambda t: t[0].stem.lower()), []


def _plan_section(conn, section: str, mode: str, by_path: dict[str, int], by_filename: dict[str, list[int]],
                   cat_map: dict, overrides: dict[str, str], scope: str = "full",
                   waves: list[tuple[str, int]] | None = None) -> tuple[list[dict], list[Path]]:
    """Plan the section from Installed binary records; never consume scan sources."""
    sources, consume_only = _source_nfos(conn, section, scope)
    entries = []
    links = {}

    def _root_bound(key, fst_path, nfo_path, ps_name, plugin_id, matched, reason):
        override_value = overrides.get(key)
        if override_value:
            return {
                "key": key, "nfo_path": nfo_path, "fst_path": fst_path, "ps_name": ps_name,
                "plugin_id": plugin_id, "matched": matched,
                "destinations": [f"{section}/{_safe_folder_name(override_value)}"],
                "from_override": True, "override_value": override_value,
                "renamed_from": None, "reason": None,
            }
        return {
            "key": key, "nfo_path": nfo_path, "fst_path": fst_path, "ps_name": ps_name,
            "plugin_id": plugin_id, "matched": matched, "destinations": [],
            "from_override": False, "override_value": None,
            "renamed_from": None, "reason": reason,
        }

    def _picture(plugin_id):
        row = dbmod.get_plugin(conn, plugin_id) if plugin_id else None
        return picture_for_host_path(row["host_path"]) if row else None

    for nfo_path, from_new in sources:
        entry = _plan_entry(conn, section, mode, nfo_path, by_path, by_filename, cat_map, waves, _root_bound,
                            links)
        entry["from_new"] = from_new
        entry["picture"] = _picture(entry.pop("picture_plugin_id", None) or entry["plugin_id"])
        entries.append(entry)
    return entries, consume_only


def _plan_entry(conn, section, mode, nfo_path, by_path, _by_filename, cat_map, _waves, _root_bound, _links):
    record = by_path['by_nfo'].get(str(nfo_path).casefold())
    key = nfo_path.stem
    if record is None:
        return _root_bound(key, nfo_path.with_suffix('.fst'), nfo_path, key, None, False,
                           'No Installed scan record with ps_file_filename_0')
    row = fl_records.match(conn, record, by_path)
    pid = row['id'] if row else None
    destinations = _compute_destinations(row, pid, mode, section, cat_map) if row else []
    if row is None and mode == 'vendor':
        vendor = record['fields'].get('ps_file_vendorname_0')
        if vendor:
            destinations = [f'{section}/{_safe_folder_name(vendor)}']
    entry = _root_bound(key, record['fst'], nfo_path, record['name'], pid, row is not None,
                        'Not present in VEXT' if row is None else f'No {mode} assigned')
    if destinations:
        entry.update(destinations=destinations, reason=None)
    entry['renamed_from'] = None
    entry['binary_path'] = record['filename']
    return entry


def propose(conn, mode: str, overrides: dict[str, dict[str, str]] | None = None, scope: str = "full") -> dict:
    """Read-only plan from Installed scan records. Returns
    {section: {"entries": [...], "consume_only": [...]}}.

    `mode` is "vendor" or "category" (exclusive — see
    _plan_section()'s docstring for why). `overrides` is keyed by section
    first (`{"Effects": {key: value, ...}, "Generators": {...}}`) — entry
    keys are only unique *within* a section (the .nfo's own filename stem),
    not globally, so a flat cross-section dict could misapply an override
    meant for one section's plugin to a same-named entry in the other.
    See _plan_section()'s docstring for the entry shape. Paths are Path
    objects; callers that need JSON (web.py) convert them to strings."""
    if mode not in ("vendor", "category"):
        raise ValueError(f"mode must be 'vendor' or 'category', got {mode!r}")
    if scope != 'full':
        raise ValueError('Only Installed scan records are supported')
    overrides = overrides or {}
    by_path, by_filename = _build_path_index(conn)
    cat_map = dbmod.category_tags_by_plugin(conn)
    waves = []
    out = {}
    for section in _SECTIONS:
        entries, consume_only = _plan_section(conn, section, mode, by_path, by_filename, cat_map,
                                              overrides.get(section, {}), scope, waves)
        out[section] = {"entries": entries, "consume_only": consume_only}
    return out


def list_options(conn) -> dict:
    """Vendor/category names for the UI's root-bound combobox — the same
    reference lists the Reference data tab itself manages, so a name picked
    here is guaranteed to already exist as a real vendor/category elsewhere
    in the app."""
    return {
        "vendor": [r["name"] for r in dbmod.list_vendors_reference(conn)],
        "category": [r["name"] for r in dbmod.list_categories_reference(conn)],
    }


def _build_name_index(conn):
    # Legacy argument name retained internally; this is a binary-record index.
    return fl_records.context(conn)


def _scan_existing_fst(section_dir: Path) -> dict[str, list[Path]]:
    """Lowercased .fst stem -> every path it's currently found at, relative
    to section_dir (there can legitimately be more than one in category
    mode — the same plugin filed under each of its categories). Covers the
    whole section — the plain root and every subfolder — via rglob."""
    result: dict[str, list[Path]] = {}
    if not section_dir.is_dir():
        return result
    for fst_path in sorted(section_dir.rglob(PRESET_GLOB)):
        rel = fst_path.relative_to(section_dir)
        result.setdefault(fst_path.stem.lower(), []).append(rel)
    return result


_THUMBNAIL_DIR_NAME = "Thumbnail"


_LOCK_RETRY_DELAYS = (0.3, 0.6, 1.2, 2.5)  # seconds — total ~4.6s before giving up


def apply(conn, mode: str, overrides=None, sections=None, dangerous_wipe=False,
          save_backup=True, scope='full', pictures=True, replace_thumbnails=False,
          thumb_height=THUMB_HEIGHT, unorganizable=None):
    """File only scanned records. Every change happens in place inside one
    FileTransaction; changed entries and thumbnails are kept only in its private
    journal until the run succeeds, so no backup folder appears in FL's tree."""
    if dangerous_wipe:
        raise ValueError('Wipe and rebuild is no longer supported')
    if thumb_height not in THUMB_SIZES:
        raise ValueError('Invalid thumbnail size')
    plan = propose(conn, mode, overrides, scope)
    root = _plugin_db_root(conn)
    index = fl_records.context(conn)
    sections = [s for s in (sections or _SECTIONS) if s in _SECTIONS]
    summary = {}
    with FileTransaction("fl-organize") as txn:
        pics = _Pictures(root, pictures, replace_thumbnails, thumb_height, txn=txn)
        for section in sections:
            section_dir = root / section
            before = dict(pics.counts)
            applied = moved = skipped = 0
            applied, moved, skipped = _apply_section_entries(conn, plan, section, index, root, pics,
                                                              section_dir, txn)
            summary[section] = {'applied': applied, 'moved': moved, 'skipped': skipped,
                'unmatched': sum(not e['matched'] for e in plan[section]['entries']),
                'renamed': 0, 'assigned': 0, 'consumed': 0, 'unorganizable': 0,
                'new_folder_removed': False, 'backup': None,
                'pictures': {k: pics.counts[k] - before[k] for k in pics.counts} if pictures else None,
                'thumbnail_backup': None}
    return summary


def _plugin_for_fst(conn, fst, index):
    record = fl_records.for_fst(conn, fst, index=index)
    return fl_records.match(conn, record, index) if record else None


def _picture_pass(conn, section_dir: Path, name_index: dict[str, int], _waves: list[tuple[str, int]],
                  pics: _Pictures) -> None:
    """A complete run's last step: every recognized .fst in the section gets
    VEXT's picture, filed this run or not."""
    if not pics.enabled or not section_dir.is_dir():
        return
    for fst in sorted(section_dir.rglob(PRESET_GLOB)):
        row = _plugin_for_fst(conn, fst, name_index)
        if row is not None:
            pics.place(fst, picture_for_host_path(row["host_path"]))


# ---------- the browse-tree check: .fst / .nfo / .png, and VEXT vs FL ----------

_FL_FORMATS = ("VST2", "VST3", "CLAP", "FL-NATIVE", "WAVES")  # what FL Studio can load (not AAX)


def _mark_stamp_and_height(mark: str) -> tuple[str, int | None]:
    """("<picture key>:<mtime_ns>", height) of a VEXT mark; a legacy mark has no "@<height>"."""
    stamp, _sep, height = mark.partition("@")
    return stamp, int(height) if height.isdigit() else None


def _stale_reason(mark: str | None, row) -> str | None:
    """Why a VEXT-made thumbnail (carrying `mark`) no longer shows the plugin's picture: "changed"
    (the picture was replaced since: another key or modification time) or "removed" (the plugin has no
    picture any more). None when it is current, isn't VEXT's, or its plugin is unknown."""
    if not mark or row is None:
        return None
    picture = picture_for_host_path(row["host_path"])
    if picture is None:
        return "removed"
    current = f"{Path(picture).stem}:{Path(picture).stat().st_mtime_ns}"
    return None if _mark_stamp_and_height(mark)[0] == current else "changed"


def _entry_check(conn, section: str, section_dir: Path, fst: Path, name_index, _waves) -> dict:
    """One browse-tree .fst with its .nfo and picture, and what's wrong with them."""
    issues = []
    nfo, picture, size, source, mark = _entry_picture(fst, issues)
    record = fl_records.for_fst(conn, fst, index=name_index)
    row = fl_records.match(conn, record, name_index) if record else None
    vext_picture = picture_for_host_path(row["host_path"]) if row else None
    stale, can_standardize = _entry_picture_status(mark, row, source, size, issues)
    linked = False
    ignored = False
    folder = fst.parent.relative_to(section_dir).as_posix()
    return {
        "section": section, "folder": "" if folder == "." else folder, "name": fst.stem,
        "key": fst.stem.lower(), "fst": str(fst), "nfo": nfo.exists(),
        "picture": str(picture) if picture else None,
        "size": list(size) if size else None, "size_name": THUMB_SIZES.get(size[1]) if size else None,
        "source": source, "can_standardize": can_standardize, "linked": linked, "ignored": ignored,
        "plugin_id": row["id"] if row else None, "plugin_name": row["name"] if row else None,
        "binary_path": record['filename'] if record else None,
        "vendor": row["vendor"] if row else None, "vext_picture": bool(vext_picture),
        "stale": stale, "issues": issues,
    }


def _entry_picture(fst, issues) -> tuple:
    nfo, png = fst.with_suffix(".nfo"), fst.with_suffix(".png")
    bitmap = _bitmap_of(nfo) if nfo.exists() else None
    picture = png if png.exists() else None
    picture = _check_entry_bitmap(fst, nfo, png, bitmap, picture, issues)
    size = None
    source = None
    mark = None
    if picture is None:
        issues.append("no picture")
    else:
        if not _is_hidden(picture):
            issues.append(".png isn't hidden")
        size, mark = _png_info(picture)
        if size is None:
            issues.append("picture can't be read")
        source = "vext" if mark else "other"
    return nfo, picture, size, source, mark


def _entry_picture_status(mark, row, source, size, issues) -> tuple:
    stale = _stale_reason(mark, row) if source == "vext" else None
    if stale == "changed":
        issues.append("VEXT's picture changed since (Update)")
    elif stale == "removed":
        issues.append("VEXT's picture was removed since (Update)")
    # Any of the three standard heights is fine, whatever the global choice. Only a
    # height that is none of them is a problem: Resize (the same image) or Fix
    # picture (VEXT's) makes it standard.
    can_standardize = bool(size and size[1] not in THUMB_SIZES)
    if can_standardize:
        issues.append(f"picture is {size[1]} px tall: not a standard size (Resize it)")
    return stale, can_standardize


def inventory(conn):
    root = _plugin_db_root(conn)
    index = fl_records.context(conn)
    entries, orphans = [], []
    for section in _SECTIONS:
        section_dir = root / section
        if section_dir.is_dir():
            entries.extend(_entry_check(conn, section, section_dir, fst, index, [])
                           for fst in sorted(section_dir.rglob(PRESET_GLOB)))
    filed = {e['plugin_id'] for e in entries if e['plugin_id']}
    installed_entries, detected = [], set()
    vst2_folders = [r.host_path for r in dbmod.scan_roots_as_objects(conn) if r.format == 'VST2']
    _installed_inventory(conn, index, vst2_folders, detected, installed_entries)
    quarantined = {p.lower() for p in dbmod.quarantined_host_paths(conn)}
    not_in_fl = [{'id': r['id'], 'name': r['name'], 'vendor': r['vendor'], 'format': r['format'],
                  'host_path': r['host_path']} for r in dbmod.catalog_plugins(conn)
                 if r['format'] in _FL_FORMATS and r['id'] not in detected and r['host_path'].lower() not in quarantined]
    not_filed = [{'id': r['plugin_id'], 'name': r['name'], 'fl_name': r['name'], 'vendor': r['vendor'],
                  'fl_nfo': r['nfo'], 'can_add': r['can_add']} for r in installed_entries
                 if r['plugin_id'] and r['plugin_id'] not in filed]
    return {'root': str(root), 'entries': entries, 'orphans': orphans, 'not_in_fl': not_in_fl,
            'not_filed': not_filed, 'installed_entries': installed_entries,
            'not_in_vext': [r for r in installed_entries if not r['in_vext']],
            'counts': {'fst': len(entries), 'installed': len(installed_entries),
                'not_in_vext': sum(not r['in_vext'] for r in installed_entries),
                'with_issues': sum(bool(e['issues']) for e in entries),
                'no_picture': sum(not e['picture'] for e in entries),
                'vext_pictures': sum(e['source'] == 'vext' for e in entries),
                'can_add_picture': sum(e['vext_picture'] and e['source'] != 'vext' for e in entries),
                'can_standardize': sum(e['can_standardize'] for e in entries),
                'stale_vext': sum(bool(e['stale']) for e in entries),
                'linked': 0, 'ignored': 0, 'unknown': sum(not e['plugin_id'] for e in entries),
                'orphans': 0, 'not_in_fl': len(not_in_fl), 'not_filed': len(not_filed)}}


def repair(conn) -> dict:
    """Fixes what the check can fix without choosing a picture: a .png that
    sits beside its .fst but has no (or a wrong) .nfo gets one pointing at it,
    and a plugin's .nfo/.png get the hidden attribute FL gives them. One
    FileTransaction for the whole pass."""
    root = _plugin_db_root(conn)
    nfo_written = hidden = 0
    with FileTransaction("fl-repair") as txn:
        for section in _SECTIONS:
            section_dir = root / section
            if not section_dir.is_dir():
                continue
            for fst in section_dir.rglob(PRESET_GLOB):
                written, newly_hidden = _repair_browse_entry(fst, txn)
                nfo_written += written
                hidden += newly_hidden
    return {"nfo_written": nfo_written, "hidden": hidden}


def _repair_browse_entry(fst, txn: FileTransaction | None = None) -> tuple:
    nfo_written = hidden = 0
    nfo, png = fst.with_suffix(".nfo"), fst.with_suffix(".png")
    bitmap = _bitmap_of(nfo) if nfo.exists() else None
    if png.exists() and (not bitmap or not (fst.parent / bitmap).is_file()):
        if txn is not None:
            txn.save(nfo)
        _write_bitmap_nfo(nfo, png.name)
        nfo_written += 1
    for f in (nfo, png, fst.parent / bitmap if bitmap else None):
        if f is not None and f.exists() and not _is_hidden(f):
            if txn is not None:
                txn.save(f)
            _set_hidden(f, True)
            hidden += 1
    return nfo_written, hidden


# ---------- thumbnails matched through Installed binary records ----------

def _browse_fst(root: Path, raw: str) -> tuple[Path, str] | str:
    """(resolved path, section) when `raw` is an existing .fst in Effects or
    Generators of the browse tree under `root` (resolved), else the reason it
    isn't. A path outside the Plugin database folder is refused, so a request can
    never write outside it. Installed\\ is refused too: that's FL's own bookkeeping."""
    try:
        fst = Path(raw).resolve()
    except (OSError, ValueError):
        return "not a valid path"
    if not fst.is_relative_to(root):
        return "outside FL Studio's plugin database"
    if fst.suffix.lower() != ".fst":
        return "not an .fst file"
    parts = fst.relative_to(root).parts
    section = next((s for s in _SECTIONS if len(parts) >= 2 and s.lower() == parts[0].lower()), None)
    if section is None:
        return "not in Effects or Generators"
    if not fst.is_file():
        return "file not found"
    return fst, section


def fix_pictures(conn, fst_paths: list[str], height: int) -> dict:
    """Gives each browse-tree .fst VEXT's own picture at `height` (a key of
    THUMB_SIZES) as its FL thumbnail. This is an explicit request, so a thumbnail
    VEXT didn't make is replaced in place (a native plugin's original is kept privately). One bad path is skipped
    with its reason and never raises. A plugin must match the binary path of an Installed .nfo record.

    Answers {"fixed", "skipped": [{"fst", "name", "reason"}], "backup", "entries"}.
    "entries" is _entry_check() of every browse-tree .fst asked for that exists.
    "fixed" counts thumbnails that now show VEXT's picture at `height`: written,
    or already current."""
    if height not in THUMB_SIZES:
        raise ValueError(f"height must be one of {sorted(THUMB_SIZES)}, got {height!r}")
    root = _plugin_db_root(conn).resolve()
    name_index = _build_name_index(conn)
    waves = []
    fixed, skipped, found, seen = 0, [], [], set()
    with FileTransaction("fl-fix-pictures") as txn:
        pics = _Pictures(root, True, True, height, txn=txn)

        def _skip(raw: str, reason: str) -> None:
            skipped.append({"fst": raw, "name": Path(raw).stem, "reason": reason})

        for raw in fst_paths:
            checked = _browse_fst(root, raw)
            if isinstance(checked, str):
                _skip(raw, checked)
                continue
            fst, section = checked
            if str(fst).lower() in seen:
                continue
            seen.add(str(fst).lower())
            found.append((fst, section))
            row = _plugin_for_fst(conn, fst, name_index)
            if row is None:
                _skip(raw, "No unambiguous Installed .nfo binary match in VEXT")
                continue
            picture = picture_for_host_path(row["host_path"])
            if picture is None:
                _skip(raw, f"VEXT has no picture for {row['name']}")
                continue
            try:
                record = fl_records.for_fst(conn, fst, index=name_index)
                nfo = fst.with_suffix('.nfo')
                txn.save(nfo)
                fl_records.copy_nfo(record['nfo'], nfo)
                pics.place(fst, picture)
                _set_hidden(nfo, True)
            except OSError as exc:
                _skip(raw, f"couldn't write the thumbnail: {exc}")
                continue
            fixed += 1

        entries = [_entry_check(conn, section, root / section, fst, name_index, waves)
                   for fst, section in found]
    return {"fixed": fixed, "skipped": skipped, "backup": None, "entries": entries}


def fix_all_pictures(conn, height: int) -> dict:
    """Fix picture for the whole browse tree: every .fst VEXT recognizes (by its Installed binary record) and has a picture for gets it at `height`; one already current is
    left alone. An explicit request, like fix_pictures(), so a thumbnail VEXT
    didn't make is replaced (a native plugin's original is kept privately).

    Answers {"written", "current", "unknown", "no_picture", "failed", "backup"}."""
    if height not in THUMB_SIZES:
        raise ValueError(f"height must be one of {sorted(THUMB_SIZES)}, got {height!r}")
    root = _plugin_db_root(conn).resolve()
    name_index = _build_name_index(conn)
    counts = {"unknown": 0, "no_picture": 0, "failed": 0}
    with FileTransaction("fl-fix-all-pictures") as txn:
        pics = _Pictures(root, True, True, height, txn=txn)
        for section in _SECTIONS:
            section_dir = root / section
            if not section_dir.is_dir():
                continue
            for fst in sorted(section_dir.rglob(PRESET_GLOB)):
                status = _fix_browse_picture(conn, fst, name_index, pics)
                if status != "ok":
                    counts[status] += 1
        c = pics.counts
    return {
        "written": c["added"] + c["updated"], "current": c["current"], "unknown": counts["unknown"],
        "no_picture": counts["no_picture"], "failed": counts["failed"],
        "backup": None,
    }


def _fix_browse_picture(conn, fst, name_index, pics) -> str:
    row = _plugin_for_fst(conn, fst, name_index)
    if row is None:
        return "unknown"
    picture = picture_for_host_path(row["host_path"])
    if picture is None:
        return "no_picture"
    try:
        record = fl_records.for_fst(conn, fst, index=name_index)
        nfo = fst.with_suffix('.nfo')
        if pics.txn is not None:
            pics.txn.save(nfo)
        fl_records.copy_nfo(record['nfo'], nfo)
        pics.place(fst, picture)
        _set_hidden(nfo, True)
    except OSError:
        return "failed"
    return "ok"


def _vext_thumbnails(conn, plugin_ids=None):
    """(fst, plugin row, png, mark, size) of the VEXT-made thumbnails of the browse tree whose plugin is
    known (and among `plugin_ids` when given). Only the thumbnail an .fst shows by its own name
    (<stem>.png, the one VEXT writes) counts; an unmarked picture (FL's, the owner's) never does."""
    root = _plugin_db_root(conn).resolve()
    name_index = _build_name_index(conn)
    wanted = None if plugin_ids is None else set(plugin_ids)
    for section in _SECTIONS:
        section_dir = root / section
        if not section_dir.is_dir():
            continue
        for fst in sorted(section_dir.rglob(PRESET_GLOB)):
            result = _vext_thumbnail(conn, fst, name_index, wanted)
            if result is not None:
                yield result


def _vext_thumbnail(conn, fst, name_index, wanted) -> tuple | None:
    png, nfo = fst.with_suffix(".png"), fst.with_suffix(".nfo")
    if not png.is_file():
        return None
    bitmap = _bitmap_of(nfo) if nfo.exists() else None
    if bitmap and bitmap.lower() != png.name.lower():
        return None   # the .nfo shows another picture
    size, mark = _png_info(png)
    if not mark:
        return None
    row = _plugin_for_fst(conn, fst, name_index)
    if row is None or (wanted is not None and row["id"] not in wanted):
        return None
    return fst, row, png, mark, size


def stale_thumbnails(conn, plugin_ids=None) -> list[dict]:
    """The thumbnails VEXT made in FL's browse tree that no longer show the plugin's picture: [{plugin_id,
    name, fst, reason}], reason "changed" (the picture was replaced since) or "removed" (the plugin has
    no picture any more). A thumbnail FL or the owner made is never listed. `plugin_ids` limits it."""
    out = []
    for fst, row, _png, mark, _size in _vext_thumbnails(conn, plugin_ids):
        reason = _stale_reason(mark, row)
        if reason:
            out.append({"plugin_id": row["id"], "name": row["name"], "fst": str(fst), "reason": reason})
    return out


def _remove_bitmap_line(nfo: Path) -> None:
    fields = [(k, v) for k, v in _read_nfo_fields(nfo) if k.lower() != "bitmap"]
    _write_hidden(nfo, "\r\n".join(f"{k}={v}" for k, v in fields).encode("utf-8"))


def refresh_for_plugins(conn, plugin_ids) -> dict:
    """Brings the thumbnails VEXT made for these plugins (None: every plugin) up to date. A thumbnail
    whose picture changed is rewritten at its own height (its mark's, else its pixel height when that is
    a standard size, else 256); one whose plugin has no picture any more is deleted and dropped from its
    .nfo. A thumbnail FL or the owner made is never touched. Never automatic: an explicit request, done
    in one FileTransaction. Answers {"updated", "removed", "kept", "backup"} with `backup` always None
    (the previous state lives only in the transaction journal while the run is in progress)."""
    root = _plugin_db_root(conn).resolve()
    ids = None if plugin_ids is None else set(plugin_ids)
    updated = removed = kept = 0
    seen = set()
    with FileTransaction("fl-refresh-thumbnails") as txn:
        by_height: dict[int, _Pictures] = {}
        for fst, row, png, mark, size in _vext_thumbnails(conn, ids):
            seen.add(str(fst).lower())
            reason = _stale_reason(mark, row)
            if reason is None:
                kept += 1
                continue
            try:
                if reason == "removed":
                    _remove_stale_thumbnail(txn, png, fst)
                    removed += 1
                    continue
                updated = _refresh_thumbnail(mark, size, by_height, root, fst, row, updated, txn)
            except OSError:
                kept += 1
        kept = _count_owner_thumbnails(conn, ids, root, seen, kept)
    return {"updated": updated, "removed": removed, "kept": kept, "backup": None}


def _resized_bytes(png: Path, height: int) -> bytes:
    """`png` resized to `height` px tall (width follows). A VEXT mark keeps its
    picture time with the new height, so later runs count it current."""
    import io

    from PIL import Image, PngImagePlugin

    with Image.open(png) as im:
        im.load()
        mark = (getattr(im, "text", None) or im.info).get(_VEXT_MARK_KEY)
        w, h = im.size
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA")
        resized = im.resize((max(1, round(w * height / h)), height), Image.Resampling.LANCZOS)
    info = PngImagePlugin.PngInfo()
    if mark:
        info.add_text(_VEXT_MARK_KEY, f"{mark.split('@')[0]}@{height}")
    buf = io.BytesIO()
    resized.save(buf, "PNG", pnginfo=info, optimize=True)
    return buf.getvalue()


def _resize_one(fst: Path, height: int, pics: "_Pictures") -> str:
    """Resizes the thumbnail an .fst shows (its .nfo's Bitmap, else <stem>.png) in place:
    "resized", "current", or the reason it couldn't. For a native plugin still showing FL's
    picture (or a resize of it), the resize is derived from the private original, so repeated
    resizes do not degrade it. Other pictures are resized as they are."""
    nfo = fst.with_suffix(".nfo")
    bitmap = _bitmap_of(nfo) if nfo.is_file() else None
    png = fst.parent / bitmap if bitmap and (fst.parent / bitmap).is_file() else fst.with_suffix(".png")
    if not png.is_file():
        return "no picture to resize"
    size, mark = _png_info(png)
    if size is None:
        return "the picture can't be read"
    if size[1] == height:
        return "current"
    try:
        original = preserve_native_thumbnail(fst, png) if mark is None else None
        source = original if original is not None and _still_native_picture(original, png) else png
        data = _resized_bytes(source, height)
        if pics.txn is not None:
            pics.txn.save(png)
        _write_hidden(png, data)
        if original is not None:
            _remember_resize(original, data)
        if _bitmap_of(nfo) != png.name:
            if pics.txn is not None:
                pics.txn.save(nfo)
            _write_bitmap_nfo(nfo, png.name)
    except OSError as exc:
        return f"couldn't write it: {exc}"
    return "resized"


def resize_pictures(conn, fst_paths: list[str], height: int) -> dict:
    """Changes only the size of these .fst files' thumbnails (the same image,
    FL's or VEXT's) to `height`, in one FileTransaction. Answers {"resized", "current", "skipped":
    [{"fst", "name", "reason"}], "backup", "entries"}; `backup` is always None."""
    if height not in THUMB_SIZES:
        raise ValueError(f"height must be one of {sorted(THUMB_SIZES)}, got {height!r}")
    root = _plugin_db_root(conn).resolve()
    name_index = _build_name_index(conn)
    waves = []
    resized = current = 0
    skipped, found, seen = [], [], set()
    with FileTransaction("fl-resize-pictures") as txn:
        pics = _Pictures(root, True, True, height, txn=txn)
        for raw in fst_paths:
            checked = _browse_fst(root, raw)
            if isinstance(checked, str):
                skipped.append({"fst": raw, "name": Path(raw).stem, "reason": checked})
                continue
            fst, section = checked
            if str(fst).lower() in seen:
                continue
            seen.add(str(fst).lower())
            found.append((fst, section))
            result = _resize_one(fst, height, pics)
            if result == "resized":
                resized += 1
            elif result == "current":
                current += 1
            else:
                skipped.append({"fst": raw, "name": fst.stem, "reason": result})
        entries = [_entry_check(conn, section, root / section, fst, name_index, waves)
                   for fst, section in found]
    return {"resized": resized, "current": current, "skipped": skipped,
            "backup": None, "entries": entries}


def resize_all_pictures(conn, height: int) -> dict:
    """Every thumbnail in the browse tree at `height` (the same images: FL's,
    the owner's or VEXT's), in one FileTransaction. Answers {"resized", "current", "no_picture",
    "failed", "backup"}; `backup` is always None."""
    if height not in THUMB_SIZES:
        raise ValueError(f"height must be one of {sorted(THUMB_SIZES)}, got {height!r}")
    root = _plugin_db_root(conn).resolve()
    counts = {"resized": 0, "current": 0, "no_picture": 0, "failed": 0}
    with FileTransaction("fl-resize-all-pictures") as txn:
        pics = _Pictures(root, True, True, height, txn=txn)
        for section in _SECTIONS:
            section_dir = root / section
            if not section_dir.is_dir():
                continue
            for fst in sorted(section_dir.rglob(PRESET_GLOB)):
                result = _resize_one(fst, height, pics)
                if result in ("resized", "current"):
                    key = result
                else:
                    key = "no_picture" if result == "no picture to resize" else "failed"
                counts[key] += 1
    return {**counts, "backup": None}


def _shared_picture(pic: Path, own_nfo: Path) -> bool:
    """Another plugin's .nfo in the same folder shows `pic` too."""
    return any(n != own_nfo and (_bitmap_of(n) or "").lower() == pic.name.lower()
               for n in pic.parent.glob("*.nfo"))


def add_detected(conn, items: list[dict], height: int, pictures: bool = True) -> dict:
    """Not filed -> filed: for each {"plugin_id", "nfo"} (a VEXT plugin and FL's own
    .nfo for it in Installed), copies FL's .fst into the browse tree, in the plugin's
    vendor folder (Effects/<Vendor>, the section FL keeps it in), keeps its scan .nfo identity and gives it VEXT's picture at
    `height` (hidden .png and .nfo). An entry FL's database doesn't have
    (no .fst beside the .nfo) is skipped with "scan it with FL Studio's Plugin Manager".
    FL's Installed folder is only read. Answers {"added": [<entry>], "skipped":
    [{"plugin_id", "name", "reason"}]}."""
    if height not in THUMB_SIZES:
        raise ValueError(f"height must be one of {sorted(THUMB_SIZES)}, got {height!r}")
    root = _plugin_db_root(conn).resolve()
    installed = _installed_root(conn).resolve()
    name_index = _build_name_index(conn)
    waves = []
    added, skipped = [], []
    with FileTransaction("fl-add-detected") as txn:
        pics = _Pictures(root, pictures, False, height, txn=txn)
        for item in items:
            _add_detected_entry(item, conn, skipped, installed, name_index, root, pics, added, waves)
    return {"added": added, "skipped": skipped}


def plugin_manager_path() -> str | None:
    """FL Studio's own Plugin Manager (System/Tools/Plugin Manager/
    PluginManager.exe in FL's install folder), or None if it isn't found."""
    candidates = []
    if _FL_PATH:
        candidates.append(Path(_FL_PATH) / "System" / "Tools" / "Plugin Manager" / "PluginManager.exe")
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if base:
            candidates.extend(sorted(Path(base, "Image-Line").glob("*/System/Tools/Plugin Manager/PluginManager.exe"),
                                     reverse=True))
    return next((str(p) for p in candidates if p.is_file()), None)


def _count_owner_thumbnails(conn, ids, root, seen, kept):
    if ids is None:
        return kept
    name_index = _build_name_index(conn)
    for section in _SECTIONS:
        section_dir = root / section
        for fst in sorted(section_dir.rglob(PRESET_GLOB)) if section_dir.is_dir() else []:
            if str(fst).lower() in seen or not fst.with_suffix(".png").is_file():
                continue
            row = _plugin_for_fst(conn, fst, name_index)
            if row is not None and row["id"] in ids:
                kept += 1
    return kept


def _installed_inventory(conn, index, vst2_folders, detected, installed_entries):
    for record in index['records']:
        if fl_records.is_support_library(record['filename'], vst2_folders):
            continue   # FL scanned a plugin's engine DLL as if it were a plugin; VEXT doesn't list it
        row = fl_records.match(conn, record, index)
        if row:
            detected.add(row['id'])
        installed_entries.append({'name': record['name'], 'section': record['section'],
            'binary_path': record['filename'], 'nfo': str(record['nfo']), 'fst': str(record['fst']),
            'plugin_id': row['id'] if row else None, 'vendor': row['vendor'] if row else record['fields'].get('ps_file_vendorname_0'),
            'can_add': record['fst'].is_file(), 'vext_picture': bool(picture_for_host_path(row['host_path'])) if row else False, 'in_vext': row is not None})


def _check_entry_bitmap(fst, nfo, png, bitmap, picture, issues):
    if not nfo.exists():
        issues.append("no .nfo")
    else:
        if not _is_hidden(nfo):
            issues.append(".nfo isn't hidden")
        if not bitmap:
            if png.exists():
                issues.append(".nfo has no Bitmap line")
        elif not (fst.parent / bitmap).is_file():
            issues.append(f".nfo points to {bitmap}, which isn't there")
        else:
            picture = fst.parent / bitmap
    return picture




def _remove_old_browse_files(old_files, destinations, section_dir, txn, moved):
    for old in old_files:
        if old in destinations:
            continue
        nfo = old.with_suffix('.nfo')
        bitmap = _bitmap_of(nfo)
        thumbnail = old.parent / bitmap if bitmap else None
        txn.save(old)
        txn.save(nfo)
        if thumbnail and thumbnail.is_file() and thumbnail.resolve().is_relative_to(section_dir.resolve()):
            txn.save(thumbnail)
            if not _shared_picture(thumbnail, nfo):
                _set_hidden(thumbnail, False)
                thumbnail.unlink()
        _set_hidden(nfo, False) if nfo.exists() else None
        nfo.unlink(missing_ok=True)
        old.unlink()
        moved += 1
    return moved


def _place_browse_entry(destinations, txn, entry, old_picture, pics):
    for dest in destinations:
        txn.ensure_dir(dest.parent)
        nfo = dest.with_suffix('.nfo')
        txn.save(dest)
        txn.save(nfo)
        if not dest.exists():
            shutil.copy2(entry['fst_path'], dest)
        if old_picture and not _bitmap_of(nfo):
            thumbnail = dest.with_suffix('.png')
            if not thumbnail.exists():
                txn.save(thumbnail)
                original = native_original_path(dest, entry['nfo_path'])
                shutil.copy2(original if original.is_file() else old_picture, thumbnail)
                _set_hidden(thumbnail, True)
            txn.save(nfo)
            _write_bitmap_nfo(nfo, thumbnail.name)
        fl_records.copy_nfo(entry['nfo_path'], nfo)
        _set_hidden(nfo, True)
        pics.place(dest, entry['picture'])


def _browse_collision(conn, destinations, index, record):
    collision = False
    for dest in destinations:
        if dest.exists():
            existing = fl_records.for_fst(conn, dest, index=index)
            if not existing or existing['binary_key'] != record['binary_key']:
                collision = True
    return collision


def _matching_browse_files(conn, section_dir, entry, index, record):
    old_files = []
    if section_dir.is_dir():
        for fst in section_dir.rglob(PRESET_GLOB):
            if fst.stem.casefold() != entry['fst_path'].stem.casefold():
                continue
            existing = fl_records.for_fst(conn, fst, index=index)
            if existing and existing['binary_key'] == record['binary_key']:
                old_files.append(fst)
    return old_files




def _add_detected_entry(item, conn, skipped, installed, name_index, root, pics, added, waves):
    plugin_id = item.get("plugin_id")
    row = dbmod.get_plugin(conn, plugin_id) if isinstance(plugin_id, int) else None
    label = row["name"] if row else str(plugin_id)

    def _skip(reason: str, plugin_id=plugin_id, label=label) -> None:
        skipped.append({"plugin_id": plugin_id, "name": label, "reason": reason})

    if row is None:
        _skip("not a VEXT plugin")
        return
    nfo = _detected_nfo(item, installed)
    if nfo is None:
        _skip("FL Studio's plugin database has no entry for it: scan it with FL Studio's Plugin Manager")
        return
    src = nfo.with_suffix(".fst")
    section = next((s for s in _SECTIONS if nfo.relative_to(installed).parts[:1] == (s,)), None)
    if section is None or not src.is_file():
        _skip("FL Studio's plugin database has no entry for it: scan it with FL Studio's Plugin Manager")
        return
    record = name_index['by_nfo'].get(str(nfo).casefold())
    matched = fl_records.match(conn, record, name_index) if record else None
    if matched is None or matched['id'] != plugin_id:
        _skip('Installed .nfo binary does not match this VEXT plugin')
        return
    folder = root / section
    if row["vendor"]:
        folder = folder / _safe_folder_name(row["vendor"])
    dest = folder / src.name
    if dest.exists():
        _skip(f"already in {section}: {dest.relative_to(root)}")
        return
    try:
        if pics.txn is not None:
            pics.txn.ensure_dir(folder)
            pics.txn.save(dest)
            pics.txn.save(dest.with_suffix('.nfo'))
        else:
            folder.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(src), str(dest))
        fl_records.copy_nfo(nfo, dest.with_suffix('.nfo'))
        _set_hidden(dest.with_suffix('.nfo'), True)
        picture = picture_for_host_path(row["host_path"])
        if picture:
            pics.place(dest, picture)
    except OSError as exc:
        _skip(f"couldn't copy it: {exc}")
        return
    added.append(_entry_check(conn, section, root / section, dest, name_index, waves))


def _detected_nfo(item, installed):
    try:
        nfo = Path(item.get("nfo") or "").resolve()
    except (OSError, ValueError):
        return None
    if not nfo.is_relative_to(installed) or nfo.suffix.lower() != ".nfo":
        return None
    return nfo


def _refresh_thumbnail(mark, size, by_height, root, fst, row, updated, txn):
    height = _mark_stamp_and_height(mark)[1]
    if height not in THUMB_SIZES:
        height = size[1] if size and size[1] in THUMB_SIZES else THUMB_HEIGHT
    pics = by_height.setdefault(height, _Pictures(root, True, False, height, txn=txn))
    before = pics.counts["updated"]
    pics.place(fst, picture_for_host_path(row["host_path"]))
    updated += pics.counts["updated"] - before
    return updated


def _remove_stale_thumbnail(txn, png, fst):
    txn.save(png)
    _set_hidden(png, False)
    png.unlink()
    nfo = fst.with_suffix(".nfo")
    if nfo.exists() and _bitmap_of(nfo):
        txn.save(nfo)
        _remove_bitmap_line(nfo)


def _apply_section_entries(conn, plan, section, index, root, pics, section_dir, txn):
    applied = moved = skipped = 0
    for entry in plan[section]['entries']:
        if not entry['fst_path'].is_file() or not entry['destinations']:
            skipped += 1
            continue
        record = index['by_nfo'][str(entry['nfo_path']).casefold()]
        old_files = _matching_browse_files(conn, section_dir, entry, index, record)
        destinations = [root / d / entry['fst_path'].name for d in entry['destinations']]
        collision = _browse_collision(conn, destinations, index, record)
        if collision:
            skipped += 1
            continue
        old_picture = next((fst.parent / _bitmap_of(fst.with_suffix('.nfo'))
                            for fst in old_files if _bitmap_of(fst.with_suffix('.nfo'))
                            and (fst.parent / _bitmap_of(fst.with_suffix('.nfo'))).is_file()), None)
        _place_browse_entry(destinations, txn, entry, old_picture, pics)
        moved = _remove_old_browse_files(old_files, destinations, section_dir, txn, moved)
        applied += 1
    return applied, moved, skipped
