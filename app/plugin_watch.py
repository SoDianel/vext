"""Watches the enabled plugin folders and rescans when an install, update or uninstall
changes them (Configuration > General, "Watch plugin folders": watch_plugin_folders).

Windows change notifications (FindFirstChangeNotificationW over the whole subtree) only
say that *something* changed under a folder. Installers write in bursts and plugins
sometimes write into their own folder, so a change only starts a timer. Once the folders
have been quiet for SETTLE_S, the plugin entries are listed (names and modification
times, no metadata; scanner.plugin_entries) and compared with the last listing. A scan
runs only when the difference is something the catalog doesn't already know:

- an entry that isn't a cataloged or ignored plugin (including an install while VEXT was closed),
- a cataloged plugin that disappeared and isn't in quarantine (an uninstall),
- an entry whose binary's (size, modification time, creation time) changed (an update).

VEXT's own moves (organize, quarantine, restore) change the catalog first, so they don't
cause a scan. The scan is the Scan button's pipeline (scan_service.run_scan): read-only,
and proposals stay proposals. A folder that can't be watched (a network drive, more than
64 folders) is still covered by a listing every POLL_S.

FAST PATH: when the only difference is new entries (no removal, no update; at most FAST_MAX of
them), they are cataloged on their own (scan_service.add_new_entries) and the plug-in list is told
to refresh right away: an install shows up in seconds, not after a whole scan's walk over every
folder and every plugin. The full scan still runs RECONCILE_DELAY_S later for what only it does
(relocations, quarantine proposals, whole-catalog upkeep). Anything the fast path can't catalog
alone falls back to that same full scan at once. Timings go to the Log ("Plugin watch: ...").

FL Studio database entries, browser organization and pictures are also watched so
their catalog views stay current.
"""

import ctypes
import logging
import os
import threading
import time
from ctypes import wintypes
from datetime import datetime, timezone

from app import db, logbuf, metadata, scan_service, scanner
from app.config import DB_PATH, FL_PLUGIN_DB_ROOT, IMAGES_DIR
from app.hosting import waves
from app.vst3_classinfo import stat_signature
from pathlib import Path

log = logging.getLogger("vext.plugin_watch")

SETTING_KEY = "watch_plugin_folders"
STARTUP_DELAY_S = 1.0   # after start: the first screen's requests go first (the backend already waits 1.5 s)
FAST_MAX = 200          # more new entries than this (a big installer, a restored library): the full scan does it
RECONCILE_DELAY_S = 6.0  # after a fast add: the full scan that reconciles what only it does
SETTLE_S = 1.5          # let a burst of filesystem operations finish
MAX_SETTLE_S = 8.0      # unrelated continuous writes must not postpone analysis forever
ROOTS_REFRESH_S = 10.0
POLL_S = 10.0          # fallback for a missed notification or an unwatched/new folder
_WAIT_MS = 1000
_MAX_HANDLES = 64       # MAXIMUM_WAIT_OBJECTS

_FILE_NOTIFY = 0x1 | 0x2 | 0x10  # FILE_NAME | DIR_NAME | LAST_WRITE
_INVALID_HANDLE = wintypes.HANDLE(-1).value
_WAIT_TIMEOUT = 0x102

_state_lock = threading.Lock()
_state = {"seq": 0, "last": None, "scanning": False}
_wake = threading.Event()
_stop = threading.Event()
_force = threading.Event()
_thread: threading.Thread | None = None


def _kernel32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.FindFirstChangeNotificationW.argtypes = [wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD]
    k.FindFirstChangeNotificationW.restype = wintypes.HANDLE
    k.FindNextChangeNotification.argtypes = [wintypes.HANDLE]
    k.FindNextChangeNotification.restype = wintypes.BOOL
    k.FindCloseChangeNotification.argtypes = [wintypes.HANDLE]
    k.FindCloseChangeNotification.restype = wintypes.BOOL
    k.WaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL,
                                         wintypes.DWORD]
    k.WaitForMultipleObjects.restype = wintypes.DWORD
    return k


def status() -> dict:
    """{enabled, seq, last, scanning}: seq grows with each scan the watcher ran, last is
    that scan's {at, new, removed, found}. The frontend polls this to refresh its lists."""
    with db.connect(DB_PATH) as conn:
        enabled = _enabled(conn)
    with _state_lock:
        return {"enabled": enabled, **_state}


def reload() -> None:
    """Settings or scan folders changed: re-read them now instead of within a minute."""
    _wake.set()


def scan_now() -> None:
    """A scan path was added or changed in Configuration: read the folders and scan now,
    when automatic scanning is on, instead of waiting for a notification."""
    _force.set()
    _wake.set()


def start() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_run, name="vext-plugin-watch", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
    _wake.set()


def _enabled(conn) -> bool:
    return db.get_setting(conn, SETTING_KEY, "1") == "1"


def _stamp(entry) -> tuple[int, int, int]:
    """What an update changes: (size, mtime_ns, ctime_ns) of a bundle's binary (a plugin writing its
    own files into its bundle doesn't count; zeros until an install has written the binary), else of
    the entry. ctime is the creation time on Windows, so an installer that preserves the old
    modification time (Aura.vst3 created today, dated 2024) still changes the stamp. Stat only."""
    if entry.is_dir() and entry.suffix.lower() in (".vst3", ".aaxplugin"):
        binary = metadata.find_bundle_binary(entry, entry.name)
        return stat_signature(binary.stat()) if binary else (0, 0, 0)
    return stat_signature(entry.stat())


_cased: dict[str, str] = {}   # lowercased host path -> the entry's real capitalization (the catalog stores that)


def _listing(roots) -> dict[str, dict[str, tuple]]:
    """{root folder: {lowercased host_path: _stamp}} for every plugin entry."""
    out = {}
    for root in roots:
        entries = {}
        try:
            for host_path, entry in scanner.plugin_entries(root):
                try:
                    entries[host_path.lower()] = _stamp(entry)
                    _cased[host_path.lower()] = host_path
                except OSError:
                    continue
        except OSError:
            pass  # a folder that can't be read now is compared again on the next listing
        out[root.host_path.lower()] = entries
    return out


def _folder_needs_scan(old, new, folder, known, ignored, quarantined, check_updates):
    before, after = old.get(folder, {}), new[folder]
    # Files already present in the startup snapshot can still be new to
    # the catalog. The same is true after a failed or concurrent scan.
    if after.keys() - known - ignored:
        return True
    prefix = folder.rstrip('\\/')
    expected = {p for p in known if p.startswith(prefix + '\\') or p.startswith(prefix + '/')}
    if expected - after.keys() - quarantined - ignored:
        return True  # includes removals/moves made while VEXT was closed
    for path in before.keys() - after.keys():
        if path in known and path not in quarantined:
            return True
    if check_updates:
        for path in before.keys() & after.keys():
            if before[path] != after[path]:
                return True
    return False


def only_new_entries(old: dict, new: dict, known: set, ignored: set, quarantined: set,
                     *, check_updates: bool = True) -> set | None:
    """The entries the catalog doesn't know, when they are the ONLY reason to scan: no cataloged
    plugin disappeared and none was updated. None when there is nothing new, or when anything else
    changed too (that needs the full scan). Lowercased host paths, like the listings."""
    found: set = set()
    for folder in new:
        before, after = old.get(folder, {}), new[folder]
        prefix = folder.rstrip('\\/')
        expected = {p for p in known if p.startswith(prefix + '\\') or p.startswith(prefix + '/')}
        if expected - after.keys() - quarantined - ignored:
            return None
        if any(path in known and path not in quarantined for path in before.keys() - after.keys()):
            return None
        if check_updates and any(before[p] != after[p] for p in before.keys() & after.keys()):
            return None
        found |= after.keys() - known - ignored
    return found or None


def needs_scan(old: dict, new: dict, known: set, ignored: set, quarantined: set,
               *, check_updates: bool = True) -> bool:
    """Whether the change between two listings is one the catalog doesn't know yet
    (see the module docstring). Folders only in one listing (a scan path just added or
    removed in Configuration) aren't compared: that isn't an install."""
    for folder in new:
        if _folder_needs_scan(old, new, folder, known, ignored, quarantined, check_updates):
            return True
    return False


def _catalog_paths(conn) -> tuple[set, set, set]:
    # A Waves plugin's host_path is its bundle's path plus its shell name; the folder listing
    # sees the bundle.
    return ({waves.bundle_path(p) for p in db.known_plugin_host_paths(conn)},
            {waves.bundle_path(p) for p in db.ignored_plugin_host_paths(conn)},
            {p.lower() for p in db.quarantined_host_paths(conn)})


def _auto_scan() -> None:
    with _state_lock:
        _state["scanning"] = True
    started = time.monotonic()
    try:
        summary = scan_service.run_scan(log=lambda msg: None)
    except Exception:  # a failed scan must not stop the watcher
        log.exception("Plugin folders changed, but the automatic scan failed")
        return
    finally:
        with _state_lock:
            _state["scanning"] = False
    with _state_lock:
        _state["seq"] += 1
        _state["last"] = {"at": datetime.now(timezone.utc).isoformat(), "new": summary.get("new", 0),
                          "removed": summary.get("removed", 0), "found": summary.get("found", 0)}
    log.info("Plugin folders changed: scanned automatically, %s new, %s removed",
             summary.get("new", 0), summary.get("removed", 0))
    logbuf.add("backend", f"Plugin watch: automatic scan finished in {time.monotonic() - started:.0f} s "
                          f"({summary.get('new', 0)} new, {summary.get('removed', 0)} removed)")


def _fast_add(host_paths: list[str]) -> bool:
    """The fast path: catalogs these new entries on their own and tells the plug-in list to refresh now.
    True when every entry was handled; False (after publishing whatever was added) when the full scan
    must take over: an entry it can't catalog alone, or any failure."""
    started = time.monotonic()
    logbuf.add("backend", f"Plugin watch: {len(host_paths)} new plugin(s) found, adding them now")
    with _state_lock:
        _state["scanning"] = True
    try:
        result = scan_service.add_new_entries(host_paths)
    except Exception:  # never stop the watcher: the full scan is the fallback
        log.exception("Plugin watch: the fast add failed, falling back to a full scan")
        return False
    finally:
        with _state_lock:
            _state["scanning"] = False
    added = int(result.get("added", 0))
    if added:
        with _state_lock:
            _state["seq"] += 1
            _state["last"] = {"at": datetime.now(timezone.utc).isoformat(), "new": added, "removed": 0,
                              "found": 0, "fast": True}
    logbuf.add("backend", f"Plugin watch: {added} plugin(s) added in {time.monotonic() - started:.1f} s"
                          + (f"; {len(result.get('skipped', []))} left to the full scan" if result.get("skipped") else ""))
    return not result.get("skipped")


class _Watches:
    """One change-notification handle per existing scan folder (up to 64)."""

    def __init__(self, k32):
        self._k = k32
        self.handles: list[int] = []
        self.paths: list[str] = []

    def set(self, folders: list[str]) -> bool:
        """Watches exactly these folders. False when they were already the ones watched."""
        if folders == self.paths:
            return False
        self.close()
        for folder in folders[:_MAX_HANDLES]:
            h = self._k.FindFirstChangeNotificationW(folder, True, _FILE_NOTIFY)
            if h and h != _INVALID_HANDLE:
                self.handles.append(h)
        self.paths = folders
        return True

    def wait(self) -> bool:
        """True when a folder changed within _WAIT_MS (and re-arms its notification)."""
        if not self.handles:
            _wake.wait(_WAIT_MS / 1000)
            return False
        arr = (wintypes.HANDLE * len(self.handles))(*self.handles)
        rc = self._k.WaitForMultipleObjects(len(self.handles), arr, False, _WAIT_MS)
        if rc < len(self.handles):
            self._k.FindNextChangeNotification(self.handles[rc])
            return True
        if rc != _WAIT_TIMEOUT:
            _wake.wait(_WAIT_MS / 1000)  # WAIT_FAILED (a handle went bad): the next refresh reopens them
        return False

    def close(self) -> None:
        for h in self.handles:
            self._k.FindCloseChangeNotification(h)
        self.handles, self.paths = [], []


def _snapshot_resource_files(area, folder, extensions, installed, snapshots):
    try:
        for path in folder.rglob('*'):
            if path.suffix.lower() not in extensions or not path.is_file():
                continue
            if area == 'installed' and any(p.lower() == 'new' for p in path.relative_to(installed).parts[:-1]):
                continue
            stat = path.stat()
            snapshots[area][str(path).lower()] = (stat.st_size, stat.st_mtime_ns)
    except OSError:
        pass


def _resources(conn):
    installed = Path(db.get_setting(conn, 'fl_plugin_db_root', FL_PLUGIN_DB_ROOT))
    root = installed.parent
    snapshots = {'installed': {}, 'browser': {}, 'pictures': {}}
    for area, folder, extensions in [('installed', installed, {'.nfo', '.fst'}),
                                     ('browser', root / 'Effects', {'.nfo', '.fst', '.png'}),
                                     ('browser', root / 'Generators', {'.nfo', '.fst', '.png'}),
                                     ('pictures', Path(IMAGES_DIR), {'.png'})]:
        if not folder.is_dir():
            continue
        _snapshot_resource_files(area, folder, extensions, installed, snapshots)
    snapshots['pro_tools'] = scan_service.pro_tools_present(conn)
    return snapshots


def _changed_resources():
    with _state_lock:
        _state['seq'] += 1
        _state['last'] = {'at': datetime.now(timezone.utc).isoformat(), 'new': 0,
                          'removed': 0, 'found': 0, 'resources': True}


class _WatchLoop:
    """One watcher's snapshots and pending change interval; all work stays on its thread."""

    def __init__(self, watches):
        self.watches = watches
        self.roots = []
        self.listing = self.resources = None
        self.enabled = False
        self.refreshed = self.polled = 0.0
        self.changed_at = self.changed_since = None
        self.reconcile_at = None   # time.monotonic() when the full scan after a fast add is due

    def _changed(self, now):
        self.changed_at = self.changed_since = now

    def _snapshot(self):
        listing = _listing(self.roots)
        with db.connect(DB_PATH) as conn:
            resources = _resources(conn)
        return listing, resources

    def refresh(self, now):
        _wake.clear()
        self.refreshed = now
        with db.connect(DB_PATH) as conn:
            self.enabled = _enabled(conn)
            self.roots = db.scan_roots_as_objects(conn) if self.enabled else []
            installed = Path(db.get_setting(conn, 'fl_plugin_db_root', FL_PLUGIN_DB_ROOT))
        if not self.enabled:
            if self.watches:
                self.watches.close()
            self.listing = self.resources = None
            self._changed(None)
            return
        folders = {r.host_path for r in self.roots if os.path.isdir(r.host_path)}
        folders.update(str(p) for p in (installed.parent, Path(IMAGES_DIR)) if p.is_dir())
        folders_changed = self.watches.set(sorted(folders)) if self.watches else False
        if self.listing is None:
            self.listing, self.resources = self._snapshot()
            self.polled = now
            self._changed(now)
        elif folders_changed:
            self._changed(now)

    def force_scan(self):
        if not _force.is_set() or scan_service.scan_running():
            return False
        _force.clear()
        _auto_scan()
        self.listing, self.resources = self._snapshot()
        self._changed(None)
        self.polled = time.monotonic()
        return True

    def reconcile_due(self):
        """After a fast add: the full scan (relocations, quarantine proposals, whole-catalog upkeep)
        once its delay has passed and no other scan runs. True when it ran."""
        if self.reconcile_at is None or time.monotonic() < self.reconcile_at or scan_service.scan_running():
            return False
        self.reconcile_at = None
        _auto_scan()
        self.listing, self.resources = self._snapshot()
        self._changed(None)
        self.polled = time.monotonic()
        return True

    def wait_until_settled(self):
        notified = self.watches.wait() if self.watches else _wake.wait(_WAIT_MS / 1000)
        now = time.monotonic()
        if notified:
            self.changed_at = now
            self.changed_since = self.changed_since if self.changed_since is not None else now
        if self.changed_at is None and now - self.polled >= POLL_S:
            self._changed(now - SETTLE_S)
        if self.changed_at is None:
            return False
        return now - self.changed_at >= SETTLE_S or now - self.changed_since >= MAX_SETTLE_S

    def analyze(self):
        new_listing = _listing(self.roots)
        with db.connect(DB_PATH) as conn:
            known, ignored, quarantined = _catalog_paths(conn)
            new_resources = _resources(conn)
        scanned_since = scan_service.last_scan_finished >= self.changed_since
        self._changed(None)
        resources_changed = self.resources['installed'] != new_resources['installed']
        if (needs_scan(self.listing, new_listing, known, ignored, quarantined,
                       check_updates=not scanned_since)
                or resources_changed):
            fresh = None if resources_changed else only_new_entries(
                self.listing, new_listing, known, ignored, quarantined, check_updates=not scanned_since)
            if fresh and len(fresh) <= FAST_MAX and _fast_add(sorted(_cased.get(p, p) for p in fresh)):
                self.reconcile_at = time.monotonic() + RECONCILE_DELAY_S   # the full scan follows, unhurried
            else:
                _auto_scan()
            new_listing, new_resources = self._snapshot()
        elif self.listing != new_listing or self.resources != new_resources:
            _changed_resources()
        self.listing, self.resources = new_listing, new_resources
        self.polled = time.monotonic()


def _run() -> None:
    try:
        watches = _Watches(_kernel32())
    except (OSError, AttributeError):
        log.warning("Filesystem notifications unavailable; using periodic folder analysis")
        watches = None
    if _stop.wait(STARTUP_DELAY_S):
        return
    loop = _WatchLoop(watches)
    logbuf.add("backend", "Plugin watch: started (checking the plugin folders for installs)")
    try:
        while not _stop.is_set():
            now = time.monotonic()
            if _wake.is_set() or now - loop.refreshed >= ROOTS_REFRESH_S:
                loop.refresh(now)
            if not loop.enabled:
                _wake.wait(_WAIT_MS / 1000)
                continue
            if loop.force_scan() or loop.reconcile_due():
                continue
            if not loop.wait_until_settled():
                continue
            if scan_service.scan_running():
                continue
            loop.analyze()
    finally:
        if watches: watches.close()
