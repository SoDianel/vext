"""Walks configured plugin roots and produces plugin records (read-only)."""

import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

from app import metadata, vst3_classinfo
from app.categories import resolve_subcategory_tokens
from app.config import ScanRoot

# Non-plugin resource files that sit alongside real plugin units in these folders
# (Native Instruments-style .aqu/.N2S/.XML/.ENG, Waves-style .data.lnk, OS cruft).
_IGNORE_SUFFIXES = {".xml", ".aqu", ".n2s", ".eng", ".aut", ".lnk", ".ini", ".ico", ".nfo", ".rtf"}
_IGNORE_NAMES = {"desktop.ini", "folder.ico"}
# WaveShell*.vst3/.dll and WavesLib*.dll are Waves' shared runtime hosts, not something
# a user picks or manages individually (see AGENTS.md's Waves section) — deleting/moving
# one breaks every Waves plugin at once, and they don't belong in a per-plugin catalog
# either. WavesLib*.dll confirmed real via a stray-files audit: sits loose directly in
# each "Plug-Ins Vxx" version folder (unlike WaveShell, which lives inside VST3/VST2).
_IGNORE_PREFIXES = ("waveshell", "waveslib")

# Trailing bitness/format tags, bare or in brackets ("Plugin (x64)", "Plugin_VST2", "Plugin [AAX]"),
# so every format's copy of one plugin gets the same normalized name.
_NAME_TAG = r"(?:x64|x86|win(?:32|64)|(?:32|64)[ -]?bit|vst[23]?|aax)"
_BRACKET_TAG = rf"(?:{_NAME_TAG}|clap|win)"  # bare numbers can be product/version names
_SUFFIX_STRIP_RE = re.compile(
    rf"(?:[\s_.-]*\(\s*{_BRACKET_TAG}\s*\)|[\s_.-]*\[\s*{_BRACKET_TAG}\s*\]|"
    rf"[\s_.-]+{_NAME_TAG}|[_.-]+(?:clap|win)|\s+(?-i:CLAP|WIN))\s*$",
    re.IGNORECASE)
_PLUGIN_EXTENSION_RE = re.compile(r"\.(?:dll|vst3|clap|aaxplugin|bundle)$", re.IGNORECASE)


def normalize_name(name: str) -> str:
    """A display name, never a filesystem path. Keep versions, channel layouts and Unicode."""
    base = unicodedata.normalize('NFKC', name or '').strip()
    while True:
        trimmed = _PLUGIN_EXTENSION_RE.sub('', _SUFFIX_STRIP_RE.sub('', base)).strip()
        if trimmed == base or not any(c.isalnum() for c in trimmed):
            break
        base = trimmed
    base = base.casefold()
    return ''.join(c for i, c in enumerate(base) if c.isalnum() or unicodedata.category(c).startswith('M') or c in '+#'
                   or (c == '.' and 0 < i < len(base)-1 and base[i-1].isdigit() and base[i+1].isdigit()))


def _should_ignore(entry: Path) -> bool:
    if entry.name.lower() in _IGNORE_NAMES:
        return True
    if entry.is_file() and entry.suffix.lower() in _IGNORE_SUFFIXES:
        return True
    if entry.stem.lower().startswith(_IGNORE_PREFIXES):
        return True
    # A VST2 folder also holds the support libraries some plugins load (iZotope's iZRelay.dll).
    if entry.suffix.lower() == ".dll" and entry.is_file() and metadata.lacks_vst2_entry(entry):
        return True
    return False


def _derive_type(categories: list | None, default_type: str) -> str:
    if categories:
        joined = " ".join(categories).lower()
        if "instrument" in joined:
            return "synth"
        return "effect"
    return default_type


# Acustica Audio's shared white-label engine reports this literal string as
# the product name for every plugin built on it — not a per-product name at
# all, so it's always wrong, whether it comes from moduleinfo.json's "Name"
# field (bundles that have one) or straight from the PE binary's own
# ProductName resource (confirmed real: STONE.vst3/STONEZL.vst3 have no
# moduleinfo.json at all, just an older ACQUA.engine/ACQUA.xml layout, and
# their binary's ProductName is literally "NUW"). 31 other Acustica plugins
# already relied on FL Studio's own name resolution to fix this per-scan
# (see AGENTS.md); this extends the same fix to the source data itself, so a
# newly-installed one is named correctly on the very first scan, without
# needing FL Studio to have detected it first.
#
# Avid's own AAX plugins (ChannelStrip, DownMixer, ...) all carry "Pro Tools" as their
# ProductName, so they would be listed as the same plugin; the file name tells them apart.
_BAD_PRODUCT_NAMES = {"NUW", "Pro Tools"}


# Bump whenever the scanner's identity rules change (how a name, vendor or category is chosen:
# precedence, the lists above, the factory info). On startup scan_service.refresh_catalog_if_needed
# compares it with the version stored in the settings table and, when lower, runs one full
# catalog refresh in the background so an upgraded install does not keep rows the old rules named
# wrongly. 1 = before the VST3 factory info; 2 = factory info + engine product-name guard.
CATALOG_RULES_VERSION = 2
CATALOG_RULES_SETTING = "catalog_rules_version"

# Shared engines / wrappers whose PE ProductName is the engine's, not the plugin's: a VST2 .dll or a
# VST3 without factory info built on one must keep its file name ("SQ8ROM.dll" is not "Maize Sampler
# Player"). Only the PE ProductName is checked: a VST3 factory or moduleinfo name is never touched.
ENGINE_PRODUCT_NAMES = {"Maize Sampler Player"}


def _pe_name(pe_data: dict | None, fallback_name: str, root: "ScanRoot | None" = None) -> str:
    """The name a PE file's version info gives, or the file stem when it is empty, bad or (outside
    VST3 roots, whose factory info names the plugin) an engine's."""
    name = _clean_name((pe_data or {}).get("product_name"), fallback_name)
    if root is not None and root.format == "VST3":
        return name
    if name.casefold() in {n.casefold() for n in ENGINE_PRODUCT_NAMES}:
        return fallback_name
    return name


def _clean_name(name: str | None, fallback_name: str) -> str:
    name = (name or '').strip(' \t\r\n\0')
    return fallback_name if not name or name.casefold() in {n.casefold() for n in _BAD_PRODUCT_NAMES} else name


def _record_from_moduleinfo(info: dict, fallback_name: str) -> dict:
    factory = info.get("Factory Info", {})
    classes = info.get("Classes", [])
    categories = []
    for c in classes:
        if c.get("Category") == "Audio Module Class":
            categories = c.get("Sub Categories", []) or categories
    return {
        "name": _clean_name(info.get("Name"), fallback_name),
        "vendor": factory.get("Vendor"),
        "version": info.get("Version"),
        "categories": categories,
    }


def _factory_info(entry: Path, root: ScanRoot) -> dict | None:
    """The plugin's own VST3 factory class info (app/vst3_classinfo.py: cached, else read by a host
    worker). Only for .vst3 entries of a VST3 root; the Waves, FL-native, VST2 and CLAP paths never ask."""
    if root.format != "VST3" or entry.suffix.lower() != ".vst3":
        return None
    return vst3_classinfo.read(str(entry))


def _apply_factory_info(fields: dict, info: dict | None, *, authoritative: bool) -> None:
    """Puts what the factory says into a record. Precedence is moduleinfo.json > factory > PE version info:
    `authoritative` is False when moduleinfo.json already named the plugin (it keeps its name and
    vendor; the factory only adds what is missing, such as the categories)."""
    if not info:
        return
    single = info.get("audio_classes", 1) == 1   # a multi-plugin file's first class isn't the file's identity
    name = _clean_name(info.get("name"), "") if single else ""
    if name and authoritative:
        fields["name"], fields["name_source"] = name, vst3_classinfo.SOURCE
    if info.get("vendor") and (authoritative or not fields.get("vendor")):
        fields["vendor"], fields["vendor_source"] = info["vendor"], vst3_classinfo.SOURCE
    if single and info.get("categories") and not fields["categories"]:
        fields["categories"], fields["categories_source"] = list(info["categories"]), vst3_classinfo.SOURCE


def _bundle_identity(info, pe_data, entry, root=None):
    if info:
        base = _record_from_moduleinfo(info, entry.stem)
        vendor_source = "moduleinfo" if base["vendor"] else None
    else:
        base = {
            "name": _pe_name(pe_data, entry.stem, root),
            "vendor": (pe_data or {}).get("company"),
            "version": (pe_data or {}).get("product_version") or (pe_data or {}).get("file_version"),
            "categories": [],
        }
        vendor_source = "binary" if base["vendor"] else None

    return base, vendor_source


def _process_bundle(entry: Path, root: ScanRoot) -> dict:
    """A .vst3/.aaxplugin folder-style bundle."""
    info = metadata.read_module_info(entry)
    pe_data = None
    status, reason = "ok", None

    binary = metadata.find_bundle_binary(entry, entry.name)
    if binary is not None:
        try:
            pe_data = metadata.parse_pe_version_info(binary)
        except metadata.CorruptedFile as exc:
            status, reason = "corrupted", f"PE parse failed on {binary.name}: {exc}"
    else:
        status, reason = "needs_review", "no platform binary found inside bundle (possibly incomplete install)"

    base, vendor_source = _bundle_identity(info, pe_data, entry, root)

    # AAX's "candidate for removal" flag depends on Pro Tools being installed: scan_service.apply_aax_rule.

    fields = {
        "name": base["name"],
        "vendor": base["vendor"],
        "vendor_source": vendor_source,
        "version": base["version"],
        "categories": base["categories"],
        "status": status,
        "status_reason": reason,
        "size_bytes": metadata.dir_size_bytes(entry),
        "bitness": (pe_data or {}).get("bitness"),
    }
    if binary is not None and not base["categories"]:
        _apply_factory_info(fields, _factory_info(entry, root), authoritative=not info)
    return fields


def _process_flat_file(entry: Path, root: ScanRoot) -> dict:
    """A plain PE file plugin: .vst3 (non-bundle), .dll (VST2), .clap."""
    status, reason = "ok", None
    pe_data = {}
    try:
        pe_data = metadata.parse_pe_version_info(entry)
    except metadata.CorruptedFile as exc:
        status, reason = "corrupted", f"PE parse failed: {exc}"

    fields = {
        "name": _pe_name(pe_data, entry.stem, root),
        "vendor": pe_data.get("company"),
        "vendor_source": "binary" if pe_data.get("company") else None,
        "version": pe_data.get("product_version") or pe_data.get("file_version"),
        "categories": [],
        "status": status,
        "status_reason": reason,
        "size_bytes": entry.stat().st_size,
        "bitness": pe_data.get("bitness"),
    }
    if status == "ok":
        _apply_factory_info(fields, _factory_info(entry, root), authoritative=True)
    return fields


def _process_waves_bundle(entry: Path, root: ScanRoot) -> dict:
    # root.host_path is a Windows-style string; on the Linux container pathlib won't
    # split on backslashes, so pull the last segment manually.
    version_hint = root.host_path.replace("/", "\\").split("\\")[-1]  # e.g. "Plug-Ins V16"
    return {
        "name": entry.stem,
        "vendor": "Waves Audio",
        "vendor_source": "default",
        "version": version_hint,
        "categories": [],
        "status": "ok",
        "status_reason": None,
        "size_bytes": metadata.dir_size_bytes(entry),
    }


def _process_fl_native(entry: Path, _root: ScanRoot) -> dict:
    status, reason = "ok", None
    pe_data = {}
    inner_dll = None
    for f in entry.glob("*.dll"):
        inner_dll = f
        break
    if inner_dll is not None:
        try:
            pe_data = metadata.parse_pe_version_info(inner_dll)
        except metadata.CorruptedFile as exc:
            status, reason = "corrupted", f"PE parse failed on {inner_dll.name}: {exc}"
    else:
        status, reason = "needs_review", "no binary found inside FL native plugin folder"

    return {
        "name": entry.name,
        "vendor": pe_data.get("company") or "Image-Line",
        "vendor_source": "binary" if pe_data.get("company") else "default",
        "version": pe_data.get("product_version") or pe_data.get("file_version"),
        "categories": [],
        "status": status,
        "status_reason": reason,
        "size_bytes": metadata.dir_size_bytes(entry),
    }


def _host_path(root: ScanRoot, entry: Path) -> str:
    rel = entry.relative_to(root.container_path)
    return str(Path(root.host_path) / rel).replace("/", "\\")


def _is_plugin_entry(entry: Path, root: ScanRoot) -> bool:
    """Whether _process_entry reads this entry as a plugin (cheap: names only, no metadata)."""
    if root.format == "WAVES":
        return entry.is_dir() and entry.suffix.lower() == ".bundle"
    if root.format == "FL-NATIVE":
        return entry.is_dir()
    return entry.suffix.lower() in root.extensions


def _process_entry(entry: Path, root: ScanRoot) -> dict | None:
    if _should_ignore(entry) or not _is_plugin_entry(entry, root):
        return None

    if root.format == "WAVES":
        fields = _process_waves_bundle(entry, root)
    elif root.format == "FL-NATIVE":
        fields = _process_fl_native(entry, root)
    else:
        fields = _process_bundle(entry, root) if entry.is_dir() else _process_flat_file(entry, root)

    fields.setdefault("bitness", None)
    fields["plugin_type"] = _derive_type(fields["categories"], root.default_type)
    # What the type was decided from (plugins.plugin_type_basis): the file's own categories, FL's
    # folder for FL native plugins, or the folder's default (a guess). NULL while unknown.
    if fields["plugin_type"] in (None, "", "unknown"):
        fields["plugin_type_basis"] = None
    elif fields["categories"]:
        fields["plugin_type_basis"] = fields.get("categories_source", "moduleinfo")
    else:
        fields["plugin_type_basis"] = "fl_folder" if root.format == "FL-NATIVE" else "root_default"
    fields.pop("categories_source", None)
    fields.setdefault("name_source", "scan")
    fields["category_slugs"] = resolve_subcategory_tokens(fields["categories"]) if fields["categories"] else []
    fields["categories"] = ", ".join(fields["categories"]) if fields["categories"] else None
    fields["format"] = root.format
    fields["host_path"] = _host_path(root, entry)
    fields["normalized_name"] = normalize_name(fields["name"])
    fields["scanned_at"] = datetime.now(timezone.utc).isoformat()
    return fields


_MAX_VENDOR_SUBFOLDER_DEPTH = 3  # e.g. Celemony/Melodyne/Melodyne.vst3 needs 2; one more for margin


def _walk_entries(dir_path: Path, root: ScanRoot, depth_remaining: int) -> list[Path]:
    """Candidate plugin units under dir_path, recursing into non-matching
    subfolders up to depth_remaining levels — some vendors nest an extra
    <Product>/ folder between the vendor folder and the actual plugin unit
    (confirmed real: Celemony/Melodyne/Melodyne.vst3, GuitarML/NeuralPi/
    NeuralPi.vst3, Harrison/Harrison_MasteringEQ/Harrison_MasteringEQ.vst3 —
    a single level of recursion missed all four of these entirely; found via
    a one-off audit for stray non-plugin files that turned up real plugins
    invisible to the catalog instead, see AGENTS.md)."""
    entries = []
    if depth_remaining <= 0:
        return entries
    for entry in sorted(dir_path.iterdir()):
        if _should_ignore(entry):
            continue
        if entry.is_dir() and entry.suffix.lower() not in root.extensions:
            entries.extend(_walk_entries(entry, root, depth_remaining - 1))
            continue
        entries.append(entry)
    return entries


def candidate_entries(root: ScanRoot) -> list[Path]:
    """Every entry scan_root hands to _process_entry, in the same order. The folder
    watcher (app/plugin_watch.py) lists these without reading any metadata."""
    base = Path(root.container_path)
    if not base.is_dir():
        return []

    entries = []
    for entry in sorted(base.iterdir()):
        if _should_ignore(entry):
            continue

        if entry.is_dir() and root.recurse_vendor_dirs and entry.suffix.lower() not in root.extensions and root.format not in ("WAVES", "FL-NATIVE"):
            # vendor-named subfolder holding nested plugin units, e.g. VST3/Accusonus/*.vst3
            # (or, some vendors, one level deeper still — see _walk_entries)
            entries.extend(_walk_entries(entry, root, _MAX_VENDOR_SUBFOLDER_DEPTH))
            continue
        entries.append(entry)
    return entries


def class_info_candidates(root: ScanRoot) -> list[str]:
    """Host paths of this root's VST3 plugins whose identity comes from the factory (no moduleinfo.json
    categories): the scan reads them ahead (vst3_classinfo.read_many) before building any record."""
    if root.format != "VST3":
        return []
    found = []
    for entry in candidate_entries(root):
        if entry.suffix.lower() != ".vst3" or not _is_plugin_entry(entry, root) or _should_ignore(entry):
            continue
        info = metadata.read_module_info(entry) if entry.is_dir() else None
        if entry.is_dir() and _record_from_moduleinfo(info or {}, entry.stem)["categories"]:
            continue
        found.append(str(entry))
    return found


def plugin_entries(root: ScanRoot) -> list[tuple[str, Path]]:
    """(host_path, entry) for each entry this root would catalog, names only."""
    return [(_host_path(root, e), e) for e in candidate_entries(root)
            if not _should_ignore(e) and _is_plugin_entry(e, root)]


def scan_root(root: ScanRoot) -> list[dict]:
    records = []
    for entry in candidate_entries(root):
        rec = _process_entry(entry, root)
        if rec:
            records.append(rec)
    if root.format == "WAVES":
        from app.hosting import waves
        records = waves.expand_records(records)   # one row per plugin the shell offers, like FL
    return records
