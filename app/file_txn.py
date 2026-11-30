"""Crash-recoverable, in-place file changes without visible backups.

VEXT never keeps a backup folder next to the files it changes (FL Studio's
Plugin database, plugin folders, Documents). Multi-file changes run inside a
:class:`FileTransaction` instead:

* ``save(path)`` records a file's bytes (copied to a blob), its Windows
  attributes and its modification time in a private journal, *before* the
  caller changes or deletes it. A path that does not exist yet is recorded as
  *created*, so a rollback removes it again. A folder is recorded as
  existing; its contents are not copied (save each file you will touch).
* Every record is appended to the journal and fsynced before the change it
  describes, so the journal is never behind the disk.
* Leaving the ``with`` block normally commits: the journal is deleted and the
  staging folder with it. An exception rolls back: every saved path is restored
  byte-for-byte (written to a temporary name in the same folder, then replaced
  over the original, so each path is replaced atomically), every created path
  is removed, and the exception is re-raised.
* :func:`recover` runs at startup. A process that died mid-change leaves its
  journal behind; ``recover`` rolls such a transaction back. Journals of
  transactions still running (this process, or another live VEXT process) are
  never touched.

Staging lives only under VEXT's own data root (``PROJECT_ROOT/tmp/txn``).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from app.config import PROJECT_ROOT

TXN_ROOT = PROJECT_ROOT / "tmp" / "txn"
_JOURNAL = "journal.jsonl"
_BLOBS = "saved"
_STALE_SECONDS = 600          # a folder with no readable journal this old is junk
_ATTR_MASK = 0x27             # READONLY | HIDDEN | SYSTEM | ARCHIVE: the bits SetFileAttributes may set
_NORMAL = 0x80

_log = logging.getLogger("vext.file_txn")
_recover_lock = threading.Lock()
_active_lock = threading.Lock()
_active: set[str] = set()     # ids of transactions this process has open


def _norm(path) -> str:
    """A stable key for Windows' case-insensitive, separator-insensitive paths."""
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _attrs(path: Path) -> int | None:
    try:
        return os.stat(path).st_file_attributes  # Windows only
    except (OSError, AttributeError):
        return None


def _set_attrs(path: Path, attrs: int | None) -> None:
    if os.name != "nt" or attrs is None:
        return
    try:
        import ctypes

        ctypes.windll.kernel32.SetFileAttributesW(str(path), (attrs & _ATTR_MASK) or _NORMAL)
    except (OSError, AttributeError):
        pass


def _clear_attrs(path: Path) -> None:
    """Lets a hidden or read-only file be replaced or removed."""
    _set_attrs(path, _NORMAL)


def _fsync_file(path: Path) -> None:
    try:
        with open(path, "rb") as fh:
            os.fsync(fh.fileno())
    except OSError:
        pass


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:          # Windows cannot open a directory this way; the file fsync is what matters
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _pid_alive(pid: int) -> bool:
    """Whether a process exists. Never signals it: on Windows os.kill would terminate it."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5                  # access denied: it exists, not ours
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259                             # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class FileTransaction:
    """Records the previous state of paths before changing them in place.

    ::

        with FileTransaction("fl-organize") as txn:
            txn.save(path)           # before the first change to `path`
            path.write_bytes(new)

    Leaving the block without an exception commits; an exception rolls every
    change back and propagates. Calling :meth:`save` again for a path keeps the
    state recorded first.
    """

    def __init__(self, label: str = "files", root: Path | None = None):
        self.label = label
        self.root = Path(root) if root is not None else TXN_ROOT
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.id = f"{stamp}-{uuid.uuid4().hex[:12]}"
        self.dir = self.root / self.id
        self.journal = self.dir / _JOURNAL
        self._entries: dict[str, dict] = {}
        self._blobs = 0
        self._fh = None
        self._opened = False
        self._finished = False
        self._lock = threading.RLock()

    # ---------- context manager ----------

    def __enter__(self) -> "FileTransaction":
        self._open()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

    # ---------- recording ----------

    def save(self, path) -> "FileTransaction":
        """Records `path` (file, folder, or a path that does not exist yet) as it is now.
        Idempotent per path: the first state recorded wins."""
        with self._lock:
            self._open()
            key = _norm(path)
            if key in self._entries:
                return self
            target = Path(os.path.abspath(os.fspath(path)))
            if target.is_dir():
                entry = {"path": str(target), "state": "saved", "kind": "dir", "attrs": _attrs(target)}
            elif target.exists() or target.is_symlink():
                blob = self.dir / _BLOBS / f"{self._blobs:08d}"
                self._blobs += 1
                blob.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(target, blob)           # bytes only; attributes are kept in the journal
                _fsync_file(blob)
                entry = {"path": str(target), "state": "saved", "kind": "file", "blob": str(blob),
                         "attrs": _attrs(target), "mtime_ns": target.stat().st_mtime_ns}
            else:
                entry = {"path": str(target), "state": "created"}
            self._record(key, entry)
        return self

    def created(self, path) -> "FileTransaction":
        """Records a path the transaction is about to create (same as :meth:`save`)."""
        return self.save(path)

    def ensure_dir(self, path) -> "FileTransaction":
        """Creates the folder (and any missing parents), recording each folder it makes."""
        with self._lock:
            self._open()
            missing = []
            current = Path(os.path.abspath(os.fspath(path)))
            while not current.exists():
                missing.append(current)
                if current.parent == current:
                    break
                current = current.parent
            for folder in reversed(missing):
                self.created(folder)
            Path(path).mkdir(parents=True, exist_ok=True)
        return self

    # ---------- finishing ----------

    def commit(self) -> None:
        """Ends the transaction: its journal goes first (then nothing is left to roll back), then its staging."""
        with self._lock:
            if self._finished:
                return
            self._finished = True
            self._close_journal()
            try:
                if self.journal.exists():
                    self.journal.unlink()
            except OSError:
                _log.exception("FileTransaction %s: couldn't delete its journal", self.id)
            shutil.rmtree(self.dir, ignore_errors=True)
            self._forget()

    def rollback(self) -> None:
        """Restores every saved path and removes every created path. If one can't be restored the
        journal stays, so :func:`recover` retries it at the next start."""
        with self._lock:
            if self._finished:
                return
            self._finished = True
            self._close_journal()
            try:
                failed = _restore(list(self._entries.values()))
                if failed:
                    _log.error("FileTransaction %s: %s path(s) not restored; the journal is kept for recovery",
                               self.id, len(failed))
                    return
                self._remove_staging()
            finally:
                self._forget()

    # ---------- internals ----------

    def _open(self) -> None:
        with self._lock:
            self._check_open()
            if self._opened:
                return
            self.dir.mkdir(parents=True, exist_ok=True)
            self._fh = open(self.journal, "ab")
            self._append({"type": "begin", "version": 1, "id": self.id, "label": self.label,
                          "pid": os.getpid(), "created_at": datetime.now(timezone.utc).isoformat()})
            _fsync_dir(self.dir)
            self._opened = True
            with _active_lock:
                _active.add(self.id)

    def _record(self, key: str, entry: dict) -> None:
        self._open()
        self._entries[key] = entry
        self._append({"type": "entry", **entry})

    def _append(self, record: dict) -> None:
        self._fh.write((json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def _close_journal(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def _remove_staging(self) -> None:
        try:
            if self.journal.exists():
                self.journal.unlink()
        except OSError:
            _log.exception("FileTransaction %s: couldn't delete its journal", self.id)
            return
        shutil.rmtree(self.dir, ignore_errors=True)

    def _forget(self) -> None:
        with _active_lock:
            _active.discard(self.id)

    def _check_open(self) -> None:
        if self._finished:
            raise RuntimeError("this FileTransaction has already been committed or rolled back")


def _remove_created(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        _clear_attrs(path)
        path.unlink()
    elif path.is_dir():
        try:
            path.rmdir()          # only when empty: anything else was not recorded, so it is not ours
        except OSError:
            pass


def _restore_file(entry: dict) -> None:
    path = Path(entry["path"])
    blob = Path(entry["blob"])
    if not blob.is_file():
        raise OSError(f"the saved copy of {path} is missing")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.vext-restore")
    try:
        shutil.copyfile(blob, temp)
        if entry.get("mtime_ns") is not None:
            os.utime(temp, ns=(entry["mtime_ns"], entry["mtime_ns"]))
        _fsync_file(temp)
        if path.exists() or path.is_symlink():
            _clear_attrs(path)
        os.replace(temp, path)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
    _set_attrs(path, entry.get("attrs"))


def _restore(entries: list[dict]) -> list[dict]:
    """Undoes the entries newest first (a created child goes before its folder; a saved folder is
    restored after its contents). Returns the entries that could not be undone."""
    failed = []
    for entry in reversed(entries):
        try:
            if entry.get("state") == "created":
                _remove_created(Path(entry["path"]))
            elif entry.get("kind") == "dir":
                path = Path(entry["path"])
                path.mkdir(parents=True, exist_ok=True)
                _set_attrs(path, entry.get("attrs"))
            else:
                _restore_file(entry)
        except OSError:
            _log.exception("FileTransaction: couldn't restore %s", entry.get("path"))
            failed.append(entry)
    return failed


def _read_journal(journal: Path) -> tuple[dict | None, list[dict]]:
    """(begin record or None, entry records). A torn last line is ignored: its change never started."""
    header, entries = None, []
    try:
        lines = journal.read_bytes().splitlines()
    except OSError:
        return None, []
    for raw in lines:
        try:
            record = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if record.get("type") == "begin" and header is None:
            header = record
        elif record.get("type") == "entry":
            entries.append({k: v for k, v in record.items() if k != "type"})
    return header, entries


def recover(root: Path | None = None) -> int:
    """Rolls back transactions a previous VEXT process did not finish.

    Journals of transactions this process still has open, or whose process is still alive,
    are left alone. Returns how many interrupted transactions were restored.
    """
    base = Path(root) if root is not None else TXN_ROOT
    with _recover_lock:
        if not base.is_dir():
            return 0
        restored = 0
        for child in sorted(base.iterdir()):
            if not child.is_dir():
                continue
            with _active_lock:
                if child.name in _active:
                    continue
            journal = child / _JOURNAL
            age = time.time() - child.stat().st_mtime
            header, entries = _read_journal(journal) if journal.is_file() else (None, [])
            if header is None:
                # Nothing was recorded, so nothing changed. Young folders may belong to a process just starting.
                if age > _STALE_SECONDS:
                    shutil.rmtree(child, ignore_errors=True)
                continue
            pid = int(header.get("pid") or 0)
            if pid != os.getpid() and pid and _pid_alive(pid):
                continue
            failed = _restore(entries)
            if failed:
                _log.error("FileTransaction %s: %s path(s) still need restoring; will retry", child.name, len(failed))
                continue
            try:
                journal.unlink()
            except OSError:
                _log.exception("FileTransaction %s: couldn't delete its journal", child.name)
                continue
            shutil.rmtree(child, ignore_errors=True)
            restored += 1
            _log.warning("FileTransaction %s (%s) was interrupted; %s path(s) restored",
                         child.name, header.get("label"), len(entries))
        return restored
