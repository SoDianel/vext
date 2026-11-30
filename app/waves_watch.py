"""Keeps the catalog's Waves plugins current by itself, so there is no refresh button.

A WaveShell offers only the plugins that are licensed, and the file doesn't change when one is
licensed, deactivated or installed. This thread fingerprints what decides that (Waves Central's
license file, the installed bundles, the shell file: hosting/waves.py:signature) and, when it
changes, has a host worker list the shell again. Only when the plugins offered differ does it ask
the folder watcher (app/plugin_watch.py) for a scan, which then adds or removes the rows. The
listing takes about 20 seconds and runs in the worker process, off every request and scan.
"""

import logging
import threading

from app import db, plugin_host, plugin_watch, scan_service
from app.config import DB_PATH
from app.hosting import waves

log = logging.getLogger("vext.waves_watch")

SIGNATURE_KEY = "waves_signature"
FIRST_CHECK_S = 20.0    # after start: keep the first seconds for the window and its lists
POLL_S = 15.0
RETRY_S = 300.0         # after a listing that failed

_stop = threading.Event()
_wake = threading.Event()
_thread: threading.Thread | None = None
_state_lock = threading.Lock()
_state = {"checking": False, "last": None}


def status() -> dict:
    with _state_lock:
        return dict(_state)


def start() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_run, name="vext-waves-watch", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
    _wake.set()


def check_now() -> None:
    """Checks at the next opportunity (a scan path or setting changed)."""
    _wake.set()


def refresh(root_paths: list[str]) -> tuple[bool, bool]:
    """Lists every shell of these folders again. (listed all of them, the offered plugins changed)."""
    complete, changed = True, False
    for _version, shell in waves.shells_of_roots(root_paths):
        before = waves.cached_shell_names(shell)
        after = plugin_host.list_shell_names(shell, refresh=True)
        if after is None:
            complete = False
        elif set(after) != set(before or []):
            changed = True
    return complete, changed


def check(conn_roots: list[str], stored: str | None) -> tuple[str, bool] | None:
    """One pass: None when nothing changed (or nothing can be done now); else (the new signature to
    remember, whether the offered plugins changed)."""
    sig = waves.signature(conn_roots)
    if not sig or sig == stored:
        return None
    complete, changed = refresh(conn_roots)
    return (sig, changed) if complete else None


def _run() -> None:
    delay = FIRST_CHECK_S
    while not _stop.is_set():
        _wake.wait(delay)
        _wake.clear()
        delay = POLL_S
        if _stop.is_set():
            break
        try:
            roots, stored = _watch_roots()
            if not roots or scan_service.scan_running():
                continue
            result = _check_with_status(roots, stored)
            if result is None:
                if waves.signature(roots) not in ("", stored):
                    delay = RETRY_S   # the listing failed: not again every few seconds
                continue
            _save_check_result(result)
        except Exception:  # a failed check must not stop the thread
            log.exception("Waves plugin check failed")
            delay = RETRY_S


def _watch_roots():
    with db.connect(DB_PATH) as conn:
        if db.get_setting(conn, plugin_watch.SETTING_KEY, "1") != "1":
            return [], None
        roots = [r.host_path for r in db.scan_roots_as_objects(conn) if r.format == "WAVES"]
        return roots, db.get_setting(conn, SIGNATURE_KEY, None)


def _save_check_result(result):
    sig, changed = result
    with db.connect(DB_PATH) as conn:
        db.set_setting(conn, SIGNATURE_KEY, sig)
    with _state_lock:
        _state["last"] = {"changed": changed}
    log.info("Waves plugins checked: %s", "the shell offers different plugins, scanning" if changed else "no change")
    if changed:
        plugin_watch.scan_now()


def _check_with_status(roots, stored):
    with _state_lock:
        _state["checking"] = True
    try:
        return check(roots, stored)
    finally:
        with _state_lock:
            _state["checking"] = False
