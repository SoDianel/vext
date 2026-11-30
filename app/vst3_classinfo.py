"""What a VST3 plugin says about itself: its factory's class info (IPluginFactory2 getClassInfo2).

A single-file .vst3 has no moduleinfo.json, and its PE version resource often describes the engine it
was built on (Amazynth reports "Maize Sampler Player" / Maizesoft). The factory is what hosts and
DAWs use, so the scanner prefers it. Reading it means loading the DLL, so it runs in a short-lived host
worker (`host_worker --class-info <path>`), never inside the backend, with a timeout.

Results are cached in a JSON file, failures included, keyed by the file's normalized path and its
(size, mtime_ns, ctime_ns): a plugin that crashes isn't retried until the file changes, and a reinstall
that preserves the modification time still changes the creation time.
"""

import json
import logging
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.config import PROJECT_ROOT

log = logging.getLogger("vext.vst3_classinfo")

CACHE_FILE = PROJECT_ROOT / "cache" / "hosting" / "vst3-classinfo.json"
TIMEOUT_S = 20.0
AUDIO_CLASS = "Audio Module Class"
SOURCE = "vst3_factory"
_GENERIC_TITLES = {"", "vst3", "vst3 plugin", "vst plugin", "plugin", "audio", "audio module", "untitled",
                   "default", "unknown", "new plugin"}
_REPO_ROOT = Path(__file__).resolve().parent.parent

_lock = threading.Lock()
_write_lock = threading.Lock()   # one cache file writer at a time
_cache: dict | None = None   # normalized path -> {"sig": [size, mtime_ns, ctime_ns], "info": dict | None, "error": str}
_dirty = 0
_SAVE_EVERY = 25


def stat_signature(st) -> tuple[int, int, int]:
    """(size, mtime_ns, ctime_ns) of a stat result. On Windows st_ctime_ns is the creation time, so an
    installer that preserves the old modification time still changes it."""
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _binary(host_path: str) -> str | None:
    from app.hosting import deps
    return deps.vst3_binary(host_path)


def _is_pe(binary: str) -> bool:
    try:
        with open(binary, "rb") as f:
            return f.read(2) == b"MZ"
    except OSError:
        return False


def _key(binary: str) -> str:
    return os.path.normcase(os.path.abspath(binary))


# ---------- cache ----------

def _load() -> dict:
    global _cache
    if _cache is None:
        try:
            data = json.loads(Path(CACHE_FILE).read_text(encoding="utf-8"))
            _cache = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            _cache = {}
    return _cache


def _flush() -> None:
    global _dirty
    with _write_lock:
        with _lock:
            snapshot = json.dumps(_load())
            _dirty = 0
        try:
            path = Path(CACHE_FILE)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(snapshot, encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            log.warning("Couldn't save the VST3 class info cache", exc_info=True)


def _lookup(key: str, sig: tuple) -> dict | None:
    with _lock:
        entry = _load().get(key)
    return entry if entry and tuple(entry.get("sig") or ()) == sig else None


def _store(key: str, sig: tuple, info: dict | None, error: str) -> None:
    global _dirty
    with _lock:
        _load()[key] = {"sig": list(sig), "info": info, "error": error}
        _dirty += 1


def _resolve(host_path: str) -> tuple[str, str, tuple] | None:
    """(binary, cache key, signature) of a readable VST3, else None (absent, or not a PE file)."""
    binary = _binary(host_path)
    if not binary or not _is_pe(binary):
        return None
    try:
        return binary, _key(binary), stat_signature(os.stat(binary))
    except OSError:
        return None


def is_cached(host_path: str) -> bool:
    """Whether read() would answer without loading anything (a cached failure counts)."""
    target = _resolve(host_path)
    return target is None or _lookup(target[1], target[2]) is not None


# ---------- the worker ----------

def info_from_classes(classes: list[dict], factory_vendor: str = "") -> dict | None:
    """{"name", "vendor", "categories", "source", "audio_classes"} from the first Audio Module Class."""
    audio = [c for c in classes if c.get("category") == AUDIO_CLASS]
    if not audio:
        return None
    first = audio[0]
    title = (first.get("title") or "").strip()
    return {
        "name": None if title.casefold() in _GENERIC_TITLES else title,
        "vendor": (first.get("vendor") or "").strip() or (factory_vendor or "").strip() or None,
        "categories": [t.strip() for t in (first.get("subs") or "").split("|") if t.strip()],
        "source": SOURCE,
        "audio_classes": len(audio),
    }


def _parse_output(output: str) -> tuple[dict | None, str]:
    for line in reversed((output or "").splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("event") == "class_info":
            info = info_from_classes(event.get("classes") or [], event.get("factory_vendor") or "")
            return info, "" if info else "no audio class"
        if event.get("event") == "error":
            return None, str(event.get("message") or event.get("code") or "failed")
    return None, "no answer from the worker"


def _run_worker(host_path: str) -> tuple[dict | None, str]:
    """(info, error): the worker run as a subprocess with a timeout; only that process is killed."""
    from app import plugin_host
    try:
        command = plugin_host.worker_command("--class-info", [host_path])
    except Exception as e:  # noqa: BLE001
        return None, str(e)
    cwd = str(_REPO_ROOT) if "-m" in command[1:3] else None
    try:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, cwd=cwd, text=True, encoding="utf-8",
                                errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)
    except OSError as e:
        return None, str(e)
    try:
        output, _ = proc.communicate(timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()   # this PID only
        proc.communicate()
        return None, f"timed out after {TIMEOUT_S:.0f} s"
    return _parse_output(output)


def read(host_path: str, flush: bool = True) -> dict | None:
    """The plugin's own name, vendor and categories from its VST3 factory, or None (not a readable
    VST3, or it failed: remembered until the file changes). `flush` False leaves saving to the caller."""
    target = _resolve(host_path)
    if target is None:
        return None
    _binary_path, key, sig = target
    cached = _lookup(key, sig)
    if cached is not None:
        return cached.get("info")
    info, error = _run_worker(host_path)
    _store(key, sig, info, error)
    if flush or _dirty >= _SAVE_EVERY:
        _flush()
    return info


def read_many(paths, workers: int = 4, progress=None) -> dict[str, dict | None]:
    """read() over many plugins in parallel. `progress(done, total)` after each one."""
    paths = list(paths)
    results: dict[str, dict | None] = {}
    done = 0
    done_lock = threading.Lock()

    def one(path: str):
        nonlocal done
        try:
            info = read(path, flush=False)
        except Exception:  # noqa: BLE001
            log.warning("Class info of %s failed", path, exc_info=True)
            info = None
        with done_lock:
            results[path] = info
            done += 1
            if progress:
                progress(done, len(paths))

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        list(pool.map(one, paths))
    _flush()
    return results


if __name__ == "__main__":   # python -m app.vst3_classinfo <vst3>: what read() says
    print(json.dumps(read(sys.argv[1]), indent=2))
