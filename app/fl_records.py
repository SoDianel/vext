"""FL's Installed records are the authority for database organization and pictures."""
import ntpath
import re
from pathlib import Path

from app import db, metadata
from app.config import FL_PLUGIN_DB_ROOT, detect_fl_studio_root
from app.hosting import waves


def fields(path):
    try:
        raw = Path(path).read_bytes()
        text = raw.decode('utf-16' if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig', errors='replace')
    except OSError:
        return {}
    result = {}
    for line in text.splitlines():
        key, sep, value = line.partition('=')
        if sep:
            result[key.strip().lower()] = value.strip()
    return result


def _waves_key(name):
    """FL writes a Waves plugin's "/" as "-" ("PS22 Split Mono-Stereo"), so names meet on letters and digits."""
    return re.sub(r'[^a-z0-9]', '', (name or '').casefold())


def is_support_library(filename, folders=()):
    """A DLL FL recorded as a plugin that has no VST2 entry point (iZotope's iZRelay core). When
    FL's path no longer exists (the plugin folder moved), the same file name is looked for in
    `folders` (the VST2 scan folders)."""
    path = Path((filename or '').strip().strip('"'))
    if path.suffix.lower() != '.dll':
        return False
    candidates = [path] if path.is_file() else [hit for folder in folders if Path(folder).is_dir()
                                                for hit in Path(folder).glob('*/' + path.name)]
    return bool(candidates) and all(metadata.lacks_vst2_entry(c) for c in candidates)


def binary_key(filename, fl_root=''):
    filename = (filename or '').strip().strip('"')
    native = '%flpath%' in filename.lower()
    if native:
        filename = re.sub(r'%flpath%[\\/]*', lambda _: fl_root.rstrip('\\/') + '\\', filename, flags=re.I)
    value = ntpath.normpath(filename.replace('/', '\\')).casefold()
    bundle = re.search(r'(?i)^(.+?\.(?:vst3|aaxplugin))(?:\\|$)', value)
    if bundle:
        return bundle.group(1)
    return ntpath.dirname(value) if native else value


def installed(conn, section=None, fl_root=None):
    root = Path(db.get_setting(conn, 'fl_plugin_db_root', FL_PLUGIN_DB_ROOT))
    if fl_root is None:
        fl_root, _ = detect_fl_studio_root(db.get_setting(conn, 'fl_studio_root', ''))
    result = []
    for group in ('Effects', 'Generators'):
        folder = root / group
        if (section and section != group) or not folder.is_dir():
            continue
        for nfo in sorted(folder.rglob('*.nfo')):
            if any(p.casefold() == 'new' for p in nfo.relative_to(folder).parts[:-1]):
                continue
            info = fields(nfo)
            filename = info.get('ps_file_filename_0')
            if not filename:
                continue
            result.append({'nfo': nfo, 'fst': nfo.with_suffix('.fst'), 'section': group,
                           'name': info.get('ps_name') or nfo.stem, 'filename': filename,
                           'binary_key': binary_key(filename, fl_root), 'fields': info})
    return result


def _waves_bundles(rows):
    bundles = {}
    for row in rows:
        if row['format'] == 'WAVES':
            group = bundles.setdefault(waves.bundle_version(row['host_path']), {'names': {}, 'bundles': {}})
            if waves.is_variant(row['host_path']):
                group['names'][_waves_key(row['name'])] = row
            else:
                group['bundles'][waves.bundle_name(row['host_path'])] = row
    return bundles


def context(conn, *, include_installed=True):
    rows = db.all_plugins(conn)
    by_path, by_filename = {}, {}
    for row in rows:
        key = binary_key(row['host_path'])
        by_path.setdefault(key, []).append(row)
        by_filename.setdefault(ntpath.basename(key), []).append(row)
    current = {key: list(value) for key, value in by_path.items()}
    by_id = {r['id']: r for r in rows}
    for path, pid in conn.execute('SELECT host_path, plugin_id FROM plugin_locations'):
        row = by_id.get(pid)
        if row is not None:
            key = binary_key(path)
            if all(r['id'] != pid for r in by_path.get(key, [])):
                by_path.setdefault(key, []).append(row)
    fl_root, _ = detect_fl_studio_root(db.get_setting(conn, 'fl_studio_root', ''))
    records = installed(conn, fl_root=fl_root) if include_installed else []
    by_key, by_stem = {}, {}
    for record in records:
        by_key.setdefault((record['section'], record['binary_key']), []).append(record)
        by_stem.setdefault((record['section'], record['nfo'].stem.casefold()), []).append(record)
    bundles = _waves_bundles(rows)
    return {'records': records, 'by_path': by_path, 'by_filename': by_filename, 'waves': bundles,
            'current': current, 'fl_root': fl_root, 'by_key': by_key, 'by_stem': by_stem,
            'root': Path(db.get_setting(conn, 'fl_plugin_db_root', FL_PLUGIN_DB_ROOT)).parent,
            'by_nfo': {str(r['nfo']).casefold(): r for r in records}}


def match(conn, record, index=None):
    """Match the binary from .nfo; a display name or manual link is never an identity."""
    key = record['binary_key']
    index = context(conn) if index is None else index
    # Every Waves plugin FL lists ("C1 comp Mono") is a class of one WaveShell file, so the
    # shell's version and the plugin's name pick the row: VEXT lists the same plugins. A bundle
    # whose shell plugins weren't listed is one row, found through the bundle that owns the
    # name (hosting/waves.py:owner).
    version = waves.shell_version(record['filename'])
    if version:
        group = index['waves'].get(version, {'names': {}, 'bundles': {}})
        row = group['names'].get(_waves_key(record['name']))
        if row is None:
            row = group['bundles'].get(waves.owner(list(group['bundles']), record['name']) or '')
        return row
    exact = index['current'].get(key) or index['by_path'].get(key, [])
    if len(exact) == 1:
        return exact[0]
    # Old VEXT versions moved binaries without recording aliases. The field's
    # exact filename is a fallback only when that old location no longer exists.
    if Path(record['filename'].strip('"')).exists():
        return None
    candidates = index['by_filename'].get(ntpath.basename(key), [])
    return candidates[0] if len(candidates) == 1 else None


def _own_record(hits, fst):
    """Records sharing one binary (a plugin shell's classes): the one named like the .fst."""
    named = [r for r in hits if r['nfo'].stem.casefold() == fst.stem.casefold()]
    return named or hits


def _indexed_fst(fst, index):
    try:
        section = fst.relative_to(index['root']).parts[0]
    except (ValueError, IndexError):
        return None
    own = fields(fst.with_suffix('.nfo'))
    if own.get('ps_file_filename_0'):
        key = binary_key(own['ps_file_filename_0'], index['fl_root'])
        hits = _own_record(index['by_key'].get((section, key), []), fst)
    else:
        hits = index['by_stem'].get((section, fst.stem.casefold()), [])
    return hits[0] if len({r['binary_key'] for r in hits}) == 1 else None


def _fst_hits(conn, fst, records, section, own):
    if own.get('ps_file_filename_0'):
        fl_root, _ = detect_fl_studio_root(db.get_setting(conn, 'fl_studio_root', ''))
        key = binary_key(own['ps_file_filename_0'], fl_root)
        hits = _own_record([r for r in records if r['binary_key'] == key and (not section or r['section'] == section)], fst)
    else:
        hits = [r for r in records if r['nfo'].stem.casefold() == fst.stem.casefold()
                and (not section or r['section'] == section)]
    return hits


def for_fst(conn, fst, records=None, index=None):
    """Resolve a browse entry through its .nfo or its single Installed scan record."""
    fst = Path(fst)
    if index is not None:
        return _indexed_fst(fst, index)
    records = installed(conn) if records is None else records
    section = next((s for s in ('Effects', 'Generators') if s.casefold() in
                    [p.casefold() for p in fst.parts]), None)
    own = fields(fst.with_suffix('.nfo'))
    hits = _fst_hits(conn, fst, records, section, own)
    keys = {r['binary_key'] for r in hits}
    return hits[0] if len(keys) == 1 else None


def copy_nfo(source, dest):
    """Keep FL scan identity with the browse copy, preserving its existing Bitmap."""
    source, dest = Path(source), Path(dest)
    info = fields(dest)
    info.update({k: v for k, v in fields(source).items() if k != 'bitmap'})
    if dest.exists():
        from app.fl_reorganize import _set_hidden
        _set_hidden(dest, False)
    dest.write_text(''.join(f'{"Bitmap" if k == "bitmap" else k}={v}\n' for k, v in info.items()), encoding='utf-8')
