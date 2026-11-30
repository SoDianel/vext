"""Waves plugins: a host opens them through a WaveShell, one VST3 (or VST2) file exposing every
*licensed* Waves plugin of that version, each under its own name ("C1 comp Stereo"). The
`Plug-Ins V<n>\\<Name>.bundle` folders are only the installed families (C1 holds C1 comp, C1 gate,
...), the way FL Studio and every other DAW lists them is one plugin per shell name.

So the catalog lists one row per shell plugin, like FL does. Such a row has no file of its own:
its host_path is its bundle's path plus the shell name (`...\\C1.bundle\\C1 comp Mono`), which
keeps it unique. A bundle whose shell plugins aren't known (the shell isn't listed yet, or it
offers none: usually not licensed) stays one row of its own.

This module finds the WaveShell for a bundle, tells which bundle a shell plugin belongs to, and
reads the path form above. The names a shell exposes are listed by the host worker (it has to
load the shell for that, ~20 s) and cached by the backend (shell-names.json).
"""

import glob
import os
import re

# Bundle names whose shell names differ (not just by a suffix).
ALIASES = {
    "okdriver": "OneKnob Driver",
    "okpumper": "OneKnob Pumper",
    "okfilter": "OneKnob Filter",
    "okphatter": "OneKnob Phatter",
    "okpresence": "OneKnob Presence",
    "okbrighter": "OneKnob Brighter",
    "oklouder": "OneKnob Louder",
    "okwetter": "OneKnob Wetter",
    "renaxx": "Renaissance Axx",
    "rcomp": "RCompressor",
    "lil tube": "Magma Lil Tube",
    "gtrsolotoolrack": "GTR Solo Tool Rack",
    "gtrtoolrack": "GTR Tool Rack",
    "gtramp": "GTR Amp",
    "gtrstomp": "GTR Stomp",
    "gtrtuner": "GTR Tuner",
    "wavestune lt": "Waves Tune LT",
    "wavestune": "Waves Tune",
    "signalgenerator": "EMO-Generator",
    "puigchild": "PuigChild 670",
    "puigtec": "PuigTec EQP1A",
    "l1": "L1 limiter",
    "c1": "C1 comp",
    "paz": "PAZ- Analyzer",
    "eddiekramer dr": "EKramer DR",
    "lineq": "LinEQ Broadband",
    "ps22": "PS22 Spread",
    "ir-l": "IR-L full",
}

_SUFFIXES = (" Mono/Stereo", " Stereo", " Mono", " 5.0/5.1", " 5.1", " 5.0")


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def bundle_version(host_path: str) -> str | None:
    """'13' for ...\\Waves\\Plug-Ins V13\\C1.bundle."""
    m = re.search(r"plug-ins v(\d+)", host_path.replace("/", "\\"), re.I)
    return m.group(1) if m else None


def shell_version(host_path: str) -> str | None:
    """'13' for a WaveShell1-VST3 13.0_x64.vst3 file (or its VST2 .dll), '17' for the ARA family's
    WaveShell1-VST3-ARA 17.1_x64.vst3; None for any other file."""
    m = re.match(r"waveshell\d*-vst3?(?:-ara)?\s+(\d+)", os.path.basename(host_path.replace("/", "\\")), re.I)
    return m.group(1) if m else None


# A shell plugin's name may hold a "/" ("PS22 Spread Mono/Stereo"), which a path would split.
_SLASH = "|"   # never part of a Windows file name, so it can't clash with a real one
_VARIANT_RE = re.compile(r"^(.*?\.bundle)\\+(.+)$", re.I)


def variant_path(bundle_path: str, shell_name: str) -> str:
    """The host_path of one shell plugin of a bundle."""
    return bundle_path.rstrip("\\/").replace("/", "\\") + "\\" + shell_name.replace("/", _SLASH)


def split_variant(host_path: str) -> tuple[str, str | None]:
    """(the bundle's path, the shell plugin's name) of a shell plugin's host_path; (path, None)
    for a bundle itself or any other file."""
    m = _VARIANT_RE.match((host_path or "").replace("/", "\\"))
    return (m.group(1), m.group(2).replace(_SLASH, "/")) if m else (host_path, None)


def is_variant(host_path: str) -> bool:
    return split_variant(host_path)[1] is not None


def bundle_path(host_path: str) -> str:
    """The real folder behind a Waves row: itself for a bundle, the bundle for a shell plugin."""
    return split_variant(host_path)[0]


def bundle_name(host_path: str) -> str:
    return re.sub(r"\.bundle$", "", os.path.basename(bundle_path(host_path).rstrip("\\/")), flags=re.I)


def plugin_name(host_path: str) -> str:
    """What the shell is asked for: the shell plugin's own name, else the bundle's name."""
    return split_variant(host_path)[1] or bundle_name(host_path)


def _version_key(path: str):
    m = re.search(r"(\d+)\.(\d+)_x64", os.path.basename(path))
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _is_ara(shell_path: str) -> bool:
    """The ARA family's shells (WaveShell1-VST3-ARA 17.1_x64.vst3): they hold plugins that only they
    offer (Sync Vx), but they are tried after every other shell of the version."""
    return "-vst3-ara " in os.path.basename(shell_path).lower()


def _glob_shells(host_path: str) -> list[tuple[str, str]]:
    """Every 64-bit WaveShell of the bundle's major version, newest first: [(path, 'VST3'|'VST2')].
    VST3 shells when there are any, else VST2. The ARA family's shells come last (see _is_ara). A file
    that two folders hold (the WaveShells copy and the Common VST3 copy, same name and size) counts
    once, the WaveShells one."""
    version = bundle_version(host_path)
    if not version:
        return []
    waves_root = os.path.dirname(os.path.dirname(bundle_path(host_path).rstrip("\\/")))  # ...\Waves
    common = os.path.join(os.environ.get("CommonProgramFiles", r"C:\Program Files\Common Files"), "VST3")
    folders = [os.path.join(waves_root, f"WaveShells V{version}"), os.path.join(common, "Waves"), common]
    families = (((f"WaveShell*-VST3 {version}.*_x64.vst3", f"WaveShell*-VST3-ARA {version}.*_x64.vst3"), "VST3"),
                ((f"WaveShell1-VST {version}.*_x64.dll",), "VST2"))
    for patterns, fmt in families:
        seen, found = set(), []
        for folder in folders:
            for pattern in patterns:
                for path in glob.glob(os.path.join(folder, pattern)):
                    try:
                        key = (os.path.basename(path).lower(), os.path.getsize(path))
                    except OSError:
                        key = (path.lower(), None)
                    if key not in seen:
                        seen.add(key)
                        found.append(path)
        if found:
            # Non-ARA first, WaveShell1 first (the general one), then the newest minor version.
            found.sort(key=lambda p: (not _is_ara(p), os.path.basename(p).lower().startswith("waveshell1"),
                                      _version_key(p)), reverse=True)
            return [(path, fmt) for path in found]
    return []


def find_shell(host_path: str) -> tuple[str, str] | None:
    """(shell path, 'VST3'|'VST2') for a Waves bundle: the newest 64-bit
    WaveShell of the bundle's major version, VST3 preferred. None if none is
    installed. candidate_shells(host_path)[0] is this one."""
    found = _glob_shells(host_path)
    return found[0] if found else None


def candidate_shells(host_path: str) -> list[tuple[str, str]]:
    """Every shell that may offer a Waves bundle's plugins: find_shell's answer first, then the other
    shells of the same major version, newest first, the ARA family's last. [] when none is installed."""
    newest = find_shell(host_path)
    if newest is None:
        return []
    return [newest, *(s for s in _glob_shells(host_path) if s[0] != newest[0])]


def shell_label(shell_path: str) -> str:
    """'WaveShell1-VST3 17.8.0' for a shell file: how messages name a shell."""
    return re.sub(r"_x64\.(vst3|dll)$", "", os.path.basename(shell_path), flags=re.I)


def listed_names(names_of, shell: str) -> list[str] | None:
    """names_of(shell) or None: a shell that can't be listed is skipped, never fatal."""
    try:
        return names_of(shell) or None
    except Exception:  # noqa: BLE001
        return None


def find_shell_for(host_path: str, names_of) -> tuple[str, str] | None:
    """The shell that offers this row's plugin (pick over names_of(shell path)), newest first. When
    none does, or none can be listed, candidate_shells' first (find_shell's answer, so the error
    says what that shell lacks). None when no shell is installed."""
    candidates = candidate_shells(host_path)
    if not candidates:
        return None
    wanted = plugin_name(host_path)
    for shell in candidates:
        names = listed_names(names_of, shell[0])
        if names and pick(wanted, names):
            return shell
    return candidates[0]


def _split(name: str) -> tuple[str, str]:
    for suffix in _SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)], suffix.strip()
    return name, ""


_LAYOUT_ORDER = {"Stereo": 0, "Mono/Stereo": 1, "": 2, "Mono": 3}


def owner(bundles: list[str], shell_name: str) -> str | None:
    """The bundle a shell plugin ("C1 gate Mono", "Q3 Stereo") belongs to, among `bundles`
    (names like "C1", "Q10"). An exact name wins, then the longest bundle name the plugin
    name starts with (also through the alias table), then a numbered family ("Q1".."Q8" of
    the Q10 bundle). None when no installed bundle owns it."""
    base = _norm(_split(shell_name)[0])
    best, family = None, None
    for bundle in bundles:
        for wanted in {_norm(bundle), _norm(ALIASES.get(bundle.lower(), bundle))}:
            if wanted and base.startswith(wanted) and (best is None or len(wanted) > best[0]):
                best = (len(wanted), bundle)
        alpha = re.match(r"([a-z]+)\d+$", _norm(bundle))
        if alpha and re.match(rf"{alpha.group(1)}\d+$", base):
            family = family or bundle
    return best[1] if best else family


def pick(bundle: str, names: list[str]) -> str | None:
    """The shell plugin for a bundle: same base name (after the alias table),
    else the shortest base name starting with it; the Stereo variant first
    (VEXT plays stereo), then Mono/Stereo, then Mono. None: the shell doesn't
    expose it (usually: not licensed)."""
    exact = next((n for n in names if n.lower() == bundle.lower()), None)
    if exact:  # a shell plugin's own name: that one
        return exact
    wanted = _norm(ALIASES.get(bundle.lower(), bundle))
    variants: dict[str, list[tuple[str, str]]] = {}
    for full in names:
        base, layout = _split(full)
        variants.setdefault(base, []).append((layout, full))
    exact = [b for b in variants if _norm(b) == wanted]
    candidates = exact or sorted((b for b in variants if _norm(b).startswith(wanted)), key=lambda b: (len(b), b))
    for base in candidates:
        options = sorted(variants[base], key=lambda lv: _LAYOUT_ORDER.get(lv[0], 9))
        if options[0][0] in ("Stereo", "Mono/Stereo", ""):
            return options[0][1]
    return candidates and sorted(variants[candidates[0]], key=lambda lv: _LAYOUT_ORDER.get(lv[0], 9))[0][1] or None


def shell_names_cache_file() -> str:
    from app.config import PROJECT_ROOT
    return os.path.join(str(PROJECT_ROOT), "cache", "hosting", "shell-names.json")


def cached_shell_names(shell: str) -> list[str] | None:
    """The plugin names the host worker listed for this shell file, None until it has."""
    import json
    try:
        st = os.stat(shell)
        with open(shell_names_cache_file(), encoding="utf-8") as f:
            return json.load(f).get(f"{shell.lower()}|{st.st_size}|{int(st.st_mtime)}")
    except (OSError, ValueError):
        return None


def _append_variants(group, owned, out, normalize_name):
    for rec in group:
        mine = owned[rec["host_path"]]
        if not mine:
            out.append(rec)
            continue
        for name in mine:
            out.append({**rec, "name": name, "normalized_name": normalize_name(name),
                        "host_path": variant_path(rec["host_path"], name)})


def _owned_names(group, names):
    owned: dict[str, list[str]] = {rec["host_path"]: [] for rec in group}
    by_name = {bundle_name(rec["host_path"]): rec for rec in group}
    for name in names:
        rec = by_name.get(owner(list(by_name), name) or "")
        if rec is not None:
            owned[rec["host_path"]].append(name)
    return owned


def _owned_by_shells(group: list[dict], names_of) -> dict[str, list[str]] | None:
    """host_path -> the shell plugin names of that bundle, each taken from the newest shell that
    offers it (a bundle's plugin may sit in an older shell only). None when no shell lists any."""
    owned: dict[str, list[str]] = {rec["host_path"]: [] for rec in group}
    for shell, fmt in candidate_shells(group[0]["host_path"]):
        names = listed_names(names_of, shell) if fmt == "VST3" else None
        if not names:
            continue
        for host, mine in _owned_names(group, names).items():
            if mine and not owned[host]:
                owned[host] = mine
    return owned if any(owned.values()) else None


def expand_records(records: list[dict], names_of=None) -> list[dict]:
    """Scan records of Waves bundles -> one record per shell plugin (see the module docstring).
    `names_of(shell path)` gives a shell's plugin names (default: the cache). A bundle that owns
    none stays as it is. Every plugin carries its bundle's size (what it needs on disk); totals
    count each bundle once (db.unique_size)."""
    from app.scanner import normalize_name
    names_of = names_of or cached_shell_names
    by_version: dict[str, list[dict]] = {}
    for rec in records:
        by_version.setdefault(bundle_version(rec["host_path"]) or "", []).append(rec)
    out = []
    for version, group in by_version.items():
        owned = _owned_by_shells(group, names_of) if version else None
        if owned is None:
            out.extend(group)
            continue
        _append_variants(group, owned, out, normalize_name)
    return out


def license_files() -> list[str]:
    """Waves Central's license files: they change when a plugin is licensed or deactivated, and the
    shell offers exactly the licensed plugins."""
    folder = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "Waves Audio", "Licenses")
    try:
        return sorted(os.path.join(folder, n) for n in os.listdir(folder) if n.lower().endswith(".wle"))
    except OSError:
        return []


def shells_of_roots(root_paths: list[str]) -> list[tuple[str, str]]:
    """[(version, WaveShell VST3 path)] for the installed "Plug-Ins V<n>" folders that have bundles:
    every VST3 shell of the version (a plugin may sit in an older one), not just the newest."""
    out, seen = [], set()
    for root in root_paths:
        try:
            has_bundles = any(n.lower().endswith(".bundle") for n in os.listdir(root))
        except OSError:
            continue
        version = bundle_version(os.path.join(root, "x.bundle"))
        if not has_bundles or not version or version in seen:
            continue
        shells = [s for s, fmt in candidate_shells(os.path.join(root, "x.bundle")) if fmt == "VST3"]
        if shells:
            seen.add(version)
            out.extend((version, s) for s in shells)
    return out


def signature(root_paths: list[str]) -> str:
    """Changes when what a WaveShell offers may have changed: a license file, an installed bundle,
    or the shell file itself. "" when no Waves plugins are installed."""
    import hashlib
    shells = shells_of_roots(root_paths)
    if not shells:
        return ""
    parts = []
    for path in license_files():
        try:
            st = os.stat(path)
            parts.append(f"lic|{os.path.basename(path)}|{st.st_size}|{st.st_mtime_ns}")
        except OSError:
            pass
    for root in sorted(root_paths):
        try:
            parts.extend(f"bundle|{root.lower()}|{n.lower()}" for n in sorted(os.listdir(root)) if n.lower().endswith(".bundle"))
        except OSError:
            pass
    for _version, shell in shells:
        try:
            st = os.stat(shell)
            parts.append(f"shell|{shell.lower()}|{st.st_size}|{st.st_mtime_ns}")
        except OSError:
            pass
    return hashlib.sha1("\n".join(parts).encode("utf-8"), usedforsecurity=False).hexdigest()
