"""Metadata extraction: PE version resources and VST3/AAX bundle moduleinfo.json."""

import functools
import json
import re
from pathlib import Path

import pefile


class CorruptedFile(Exception):
    pass


def _strip_trailing_commas(text: str) -> str:
    # moduleinfo.json is JSON-with-trailing-commas, not strict JSON.
    return re.sub(r",(\s*[}\]])", r"\1", text)


def read_module_info(bundle_dir: Path) -> dict | None:
    """Read Contents/Resources/moduleinfo.json from a VST3/AAX bundle, if present."""
    candidate = bundle_dir / "Contents" / "Resources" / "moduleinfo.json"
    if not candidate.is_file():
        return None
    try:
        raw = candidate.read_text(encoding="utf-8-sig", errors="replace")
        return json.loads(_strip_trailing_commas(raw))
    except (OSError, json.JSONDecodeError):
        return None


def _first_binary(files, suffix: str) -> Path | None:
    for f in files:
        if f.is_file() and f.suffix.lower() == suffix:
            return f
    return None


def find_bundle_binary(bundle_dir: Path, name_hint: str) -> Path | None:
    """Find the actual PE binary inside a .vst3/.aaxplugin bundle folder."""
    contents = bundle_dir / "Contents"
    if not contents.is_dir():
        return None
    suffix = Path(name_hint).suffix.lower()
    # Known subdirs first (fast path), then fall back to any file with a matching suffix.
    for sub in ("x86_64-win", "x86-win", "x64", "Win32", "Win64"):
        candidate_dir = contents / sub
        if candidate_dir.is_dir():
            binary = _first_binary(candidate_dir.iterdir(), suffix)
            if binary is not None:
                return binary
    return _first_binary(contents.rglob("*"), suffix)


_VST2_ENTRY_POINTS = {"vstpluginmain", "main", "main_plugin", "main_macho"}


@functools.lru_cache(maxsize=8192)
def _lacks_vst2_entry(path: str, mtime_ns: int, size: int) -> bool:
    try:
        pe = pefile.PE(path, fast_load=True)
    except (pefile.PEFormatError, OSError, ValueError):
        return False
    try:
        pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_EXPORT"]])
        export = getattr(pe, "DIRECTORY_ENTRY_EXPORT", None)
        # No readable export table (or exports by ordinal): leave the verdict to the host.
        if export is None or not export.symbols or any(not sym.name for sym in export.symbols):
            return False
        def _strip_decoration(raw: str) -> str:
            return re.sub(r"@\d+$", "", re.sub(r"^_", "", raw))

        names = {_strip_decoration(sym.name.decode("latin-1")).lower() for sym in export.symbols}
        return not names & _VST2_ENTRY_POINTS
    except (pefile.PEFormatError, ValueError):
        return False
    finally:
        pe.close()


def lacks_vst2_entry(path: Path) -> bool:
    """True for a DLL whose export table has no VST2 entry point (VSTPluginMain/main): a
    support library such as iZotope's "Relay (Core)" engine, never something to catalog."""
    try:
        stat = Path(path).stat()
    except OSError:
        return False
    return _lacks_vst2_entry(str(path), stat.st_mtime_ns, stat.st_size)


def _merge_pe_table(result: dict, entries: dict) -> None:
    entries = {k.decode(errors="replace"): v.decode(errors="replace")
               for k, v in entries.items()}
    result["company"] = entries.get("CompanyName") or result["company"]
    result["product_name"] = entries.get("ProductName") or result["product_name"]
    result["file_description"] = entries.get("FileDescription") or result["file_description"]
    result["product_version"] = entries.get("ProductVersion") or result["product_version"]
    result["file_version"] = entries.get("FileVersion") or result["file_version"]


def _merge_pe_resources(pe, result: dict) -> None:
    if hasattr(pe, "FileInfo"):
        for fi_list in pe.FileInfo:
            for fi in fi_list:
                if fi.Key == b"StringFileInfo":
                    for st in fi.StringTable:
                        _merge_pe_table(result, st.entries)


def parse_pe_version_info(pe_path: Path) -> dict:
    """Extract CompanyName / ProductName / FileDescription / ProductVersion from a PE file.

    Raises CorruptedFile if the file can't be parsed as a PE binary at all.
    """
    result = {
        "company": None,
        "product_name": None,
        "file_description": None,
        "product_version": None,
        "file_version": None,
        "bitness": None,
    }
    try:
        pe = pefile.PE(str(pe_path), fast_load=True)
        pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
    except pefile.PEFormatError as exc:
        raise CorruptedFile(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001  # Any other parse failure = flag; do not crash the scan.
        raise CorruptedFile(str(exc)) from exc

    # PE Machine field is the authoritative 32/64-bit signal (0x14c = i386, 0x8664 = x64,
    # 0xAA64 = ARM64); filenames like "APCx86.dll" and "(x86)" folders are only conventions.
    machine = getattr(getattr(pe, "FILE_HEADER", None), "Machine", None)
    if machine == 0x14C:
        result["bitness"] = 32
    elif machine in (0x8664, 0xAA64):
        result["bitness"] = 64

    try:
        _merge_pe_resources(pe, result)
    except Exception:  # noqa: BLE001 - missing version resource is common and not corruption
        pass
    finally:
        pe.close()

    return result


def dir_size_bytes(path: Path) -> int:
    total = 0
    for f in path.rglob("*"):
        if f.is_file():
            try:
                total += f.stat().st_size
            except OSError:
                pass
    return total
