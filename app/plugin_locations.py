"""Keep catalog identity and artwork when a plugin changes folders."""
import os
import shutil
import sqlite3
from collections import Counter
from pathlib import Path


def ensure_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS plugin_locations (
        host_path TEXT PRIMARY KEY COLLATE NOCASE,
        plugin_id INTEGER NOT NULL REFERENCES plugins(id) ON DELETE CASCADE,
        file_id TEXT, size INTEGER, mtime INTEGER)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_plugin_locations_id ON plugin_locations(plugin_id)")


def stamp(path):
    try:
        stat = Path(path).stat()
        return (f'{stat.st_dev}:{stat.st_ino}' if stat.st_ino else None,
                stat.st_size, stat.st_mtime_ns)
    except OSError:
        return None


def remember(conn, plugin_id, host_path):
    info = stamp(host_path)
    if info:
        conn.execute("INSERT OR REPLACE INTO plugin_locations VALUES (?, ?, ?, ?, ?)",
                     (host_path, plugin_id, *info))


def seed(conn):
    ensure_table(conn)
    for pid, path in conn.execute("SELECT id, host_path FROM plugins").fetchall():
        remember(conn, pid, path)


def copy_picture(conn, old_path, new_path):
    from app import plugin_host
    source = Path(plugin_host.image_path(old_path))
    target = Path(plugin_host.image_path(new_path))
    if source == target or not source.is_file() or target.is_file():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    # Keep the old key too: existing backups and archived metadata can still use it.
    shutil.copy2(source, target)
    # The record goes whole (provenance, copied_from, owner_set, sha1 included): a relocated picture
    # keeps what it was. copy2 kept the mtime, so the record still matches the file.
    try:
        conn.execute("""INSERT OR IGNORE INTO picture_meta
            (key, source, url, page_url, mtime, set_at, provenance, copied_from, owner_set, sha1)
            SELECT ?, source, url, page_url, mtime, set_at, provenance, copied_from, owner_set, sha1
            FROM picture_meta WHERE key=?""", (target.stem, source.stem))
    except sqlite3.OperationalError:   # a database that predates the picture columns
        conn.execute("""INSERT OR IGNORE INTO picture_meta
            (key, source, url, page_url, mtime, set_at)
            SELECT ?, source, url, page_url, mtime, set_at FROM picture_meta WHERE key=?""",
                     (target.stem, source.stem))
    return True


def relocate(conn, plugin_id, new_path):
    old = conn.execute("SELECT host_path FROM plugins WHERE id=?", (plugin_id,)).fetchone()
    if not old or old[0] == new_path:
        return
    old_path = old[0]
    # Preserve an alias even when the source was moved before we saw the change.
    conn.execute("INSERT OR IGNORE INTO plugin_locations(host_path, plugin_id) VALUES (?, ?)",
                 (old_path, plugin_id))
    copy_picture(conn, old_path, new_path)
    conn.execute("DELETE FROM plugins WHERE host_path=? AND id!=?", (new_path, plugin_id))
    conn.execute("UPDATE plugins SET host_path=? WHERE id=?", (new_path, plugin_id))
    remember(conn, plugin_id, new_path)


def _relocation_candidates(conn, record, info, counts):
    candidates = {}
    for pid, path, file_id, size, mtime, fmt in conn.execute("""
            SELECT p.id, p.host_path, l.file_id, l.size, l.mtime, p.format
            FROM plugins p JOIN plugin_locations l ON l.host_path=p.host_path COLLATE NOCASE
            WHERE p.format=?""", (record['format'],)).fetchall():
        if os.path.exists(path):
            continue
        same_id = info[0] and file_id == info[0]
        fingerprint = (fmt, Path(path).name.lower(), (size, mtime))
        same_copy = (Path(path).name.lower() == Path(record['host_path']).name.lower()
                     and (size, mtime) == info[1:] and counts[fingerprint] == 1)
        if same_id or same_copy:
            candidates[pid] = path
    return candidates


def reconcile(conn, records):
    """Pair disappeared paths with new files, never with an ambiguous copy.

    Windows file IDs survive moves. For a cross-volume move, an identical
    filename, format, size and nanosecond timestamp must be unique on both sides.
    """
    ensure_table(conn)
    known = {p.lower() for (p,) in conn.execute("SELECT host_path FROM plugins")}
    pending = [(r, stamp(r['host_path'])) for r in records if r['host_path'].lower() not in known]
    counts = Counter((r['format'], Path(r['host_path']).name.lower(), s[1:])
                     for r, s in pending if s)
    moved = 0
    for record, info in pending:
        if not info:
            continue
        candidates = _relocation_candidates(conn, record, info, counts)
        if len(candidates) == 1:
            relocate(conn, next(iter(candidates)), record['host_path'])
            moved += 1
    return moved


def _available_pictures(conn, pid, path, fmt, unique, roots, plugin_host):
    candidates = {p for (p,) in conn.execute(
        "SELECT host_path FROM plugin_locations WHERE plugin_id=?", (pid,))}
    if unique[(fmt, Path(path).name.lower())] == 1:
        for root in roots:
            if root.format == fmt:
                candidates.add(str(Path(root.host_path) / Path(path).name))
    available = [p for p in candidates if p.lower() != path.lower()
                 and not os.path.exists(p) and Path(plugin_host.image_path(p)).is_file()]
    return available


def recover_pictures(conn):
    """Recover old path-keyed pictures, including moves made by older VEXT builds."""
    from app import db, plugin_host
    ensure_table(conn)
    rows = conn.execute("SELECT id, host_path, format FROM plugins").fetchall()
    unique = Counter((fmt, Path(path).name.lower()) for _, path, fmt in rows)
    roots = db.scan_roots_as_objects(conn)
    recovered = 0
    for pid, path, fmt in rows:
        if Path(plugin_host.image_path(path)).is_file():
            continue
        available = _available_pictures(conn, pid, path, fmt, unique, roots, plugin_host)
        # Several distinct old images need an explicit choice; never guess.
        if len(available) == 1 and copy_picture(conn, available[0], path):
            recovered += 1
    return recovered
