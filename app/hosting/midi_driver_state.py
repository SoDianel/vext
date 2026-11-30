"""Read-only state of the VEXT MIDI port driver, reported by `vextmidi-setup.exe status --json`.

This module never installs, uninstalls or repairs anything. It runs `status --json` only, with
no shell, a timeout and no console window. Every failure becomes `{'state': 'unknown', 'error': ...}`
so that status reporting cannot break VEXT.
"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from app.hosting import midi_host_lib

ENV_SETUP = 'VEXT_MIDI_SETUP_EXE'
CACHE_SECONDS = 5.0
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
MAX_OUTPUT = 1 << 20

_cache_lock = threading.Lock()
_cache = None  # (monotonic time, result)


def _setup_candidates():
    env = os.environ.get(ENV_SETUP, '').strip()
    if env:
        yield Path(env)
    if getattr(sys, 'frozen', False):
        exe_dir = Path(sys.executable).resolve().parent
        yield exe_dir / midi_host_lib.SETUP_NAME
        yield exe_dir / '_internal' / midi_host_lib.SETUP_NAME
        yield exe_dir / midi_host_lib.PACKAGED_DIR_NAME / midi_host_lib.SETUP_NAME
        yield exe_dir / '_internal' / midi_host_lib.PACKAGED_DIR_NAME / midi_host_lib.SETUP_NAME
    dev =midi_host_lib.ROOT / 'desktop' / 'vextmidi'
    yield dev / 'target' / 'release' / midi_host_lib.SETUP_NAME
    builds = list(dev.glob('target-*/release/' + midi_host_lib.SETUP_NAME))
    for path in sorted(builds, key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True):
        yield path


def find_setup_exe():
    """First existing candidate, or None."""
    for path in _setup_candidates():
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def _unknown(reason):
    return {'state': 'unknown', 'error': reason}


def _query(timeout):
    exe = find_setup_exe()
    if exe is None:
        return _unknown(f'{midi_host_lib.SETUP_NAME} not found')
    try:
        proc = subprocess.run([str(exe), 'status', '--json'], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=timeout, shell=False,
                              creationflags=CREATE_NO_WINDOW, check=False)
    except subprocess.TimeoutExpired:
        return _unknown(f'status did not answer within {timeout:g} s')
    except OSError as exc:
        return _unknown(f'status could not be started: {exc}')
    raw = proc.stdout[:MAX_OUTPUT].decode('utf-8', 'replace').strip()
    try:
        data = json.loads(raw)
    except ValueError:
        return _unknown('status output was not JSON')
    if not isinstance(data, dict) or not isinstance(data.get('state'), str):
        return _unknown('status output had no state')
    detail = data.get('detail', data.get('error', ''))
    processes = data.get('processes', [])
    return {
        'state': data['state'],
        'detail': detail if isinstance(detail, str) else '',
        'restart_apps_required': bool(data.get('restart_apps_required', False)),
        'pending_cleanup': bool(data.get('pending_cleanup', False)),
        'processes': processes if isinstance(processes, list) else [],
        'exit_code': proc.returncode,
    }


def driver_state(timeout=3.0):
    """The port driver's state, cached for a few seconds. Never raises."""
    global _cache
    now = time.monotonic()
    with _cache_lock:
        if _cache is not None and now - _cache[0] < CACHE_SECONDS:
            return dict(_cache[1])
    try:
        result = _query(timeout)
    except Exception as exc:  # status reporting must never break VEXT
        result = _unknown(f'status failed: {exc}')
    with _cache_lock:
        _cache = (time.monotonic(), result)
    return dict(result)


def _reset_cache():
    global _cache
    with _cache_lock:
        _cache = None
