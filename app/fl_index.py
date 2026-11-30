"""Background, checksum-driven FL browser index. Owns only Plugin database/VEXT."""
import hashlib
import json
import shutil
import tempfile
import subprocess
import sys
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from app import db, fl_records
from app.config import DB_PATH, FL_PLUGIN_DB_ROOT

_lock = threading.Lock()
_state = {'state': 'pending', 'message': 'Waiting to check FL plugins'}
_MARKER = '.vext-index.json'


def status():
    with _lock:
        return dict(_state)


def _digest(root):
    digest = hashlib.sha256()
    for path in sorted(root.rglob('*')):
        if path.is_file() and path.name != _MARKER:
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _stage_index_record(record: dict, indexed_fst: Path, source: Path, stage: Path) -> tuple[str, dict]:
    shutil.copy2(record['fst'], indexed_fst)
    fields = {k: v for k, v in record['fields'].items() if k != 'bitmap'}
    indexed_fst.with_suffix('.nfo').write_text(''.join(f'{k}={v}\n' for k, v in fields.items()), encoding='utf-8')
    return record['fst'].relative_to(source.parent).as_posix(), {
        'path': 'VEXT/' + indexed_fst.relative_to(stage).as_posix(),
        'fst_sha256': hashlib.sha256(record['fst'].read_bytes()).hexdigest(),
        'source_nfo_sha256': hashlib.sha256(record['nfo'].read_bytes()).hexdigest(),
        'indexed_nfo_sha256': hashlib.sha256(indexed_fst.with_suffix('.nfo').read_bytes()).hexdigest(),
    }


def _stage_index_group(batch: list[dict], folder: Path, source: Path, stage: Path, entries: dict) -> int:
    used = set()
    for record in batch:
        stem = record['fst'].stem
        name, number = stem, 1
        while name.casefold() in used:
            number += 1
            name = f'{stem} ({number})'
        used.add(name.casefold())
        key, value = _stage_index_record(record, folder / (name + '.fst'), source, stage)
        entries[key] = value
    return len(batch)


def _stage_index(records: list[dict], source: Path, stage: Path) -> tuple[int, int, dict, dict]:
    count = groups = 0
    entries = {}
    group_names = {"Effects": [], "Generators": []}
    for section in ('Effects', 'Generators'):
        rows = sorted((r for r in records if r['section'] == section),
                      key=lambda r: (r['name'].casefold(), str(r['nfo']).casefold()))
        for start in range(0, len(rows), 30):
            batch = rows[start:start + 30]
            label = lambda s: ''.join(c for c in s if c.isalnum())[:3] or '#'
            folder = stage / section / f'{start // 30 + 1:02d} {label(batch[0]["name"])}-{label(batch[-1]["name"])}'
            folder.mkdir(parents=True)
            group_names[section].append(folder.name)
            count += _stage_index_group(batch, folder, source, stage, entries)
            groups += 1
    return count, groups, entries, group_names


def rebuild(conn, force=False):
    source = Path(db.get_setting(conn, 'fl_plugin_db_root', FL_PLUGIN_DB_ROOT)).resolve()
    if not source.is_dir():
        return {'state': 'unavailable', 'message': 'Set the FL Installed database folder in Configuration > DAWs.'}
    target = source.parent / 'VEXT'
    if target.is_symlink():
        raise ValueError('VEXT index must be a local folder, not a symbolic link.')
    records = [r for r in fl_records.installed(conn) if r['fst'].is_file()]
    # Hash the actual scan records and presets, excluding FL's temporary New folder.
    signature = _records_signature(records, source)
    marker = target / _MARKER
    previous = json.loads(marker.read_text(encoding='utf-8')) if marker.is_file() else {}
    if target.exists() and not previous.get('managed_by_vext'):
        raise ValueError('The VEXT folder already exists and is not a managed index. Rename it before indexing.')
    if not force and previous.get('signature') == signature and previous.get('output') == _digest(target):
        return {**previous, 'state': 'current', 'message': 'FL plugin index is up to date'}
    stage = Path(tempfile.mkdtemp(prefix='.vext-index-', dir=source.parent))
    old = None
    committed = False
    try:
        count, groups, entries, group_names = _stage_index(records, source, stage)
        # A scan that changes while copying must be retried, never committed as current.
        _check_scan_signature(conn, source, signature)
        result = {'managed_by_vext': True, 'schema_version': 2, 'entries': entries, 'group_names': group_names,
                  'signature': signature, 'output': _digest(stage),
                  'plugins': count, 'groups': groups, 'updated_at': datetime.now(timezone.utc).isoformat()}
        (stage / _MARKER).write_text(json.dumps(result), encoding='utf-8')
        if target.exists():
            old = stage.with_name(stage.name + '-previous')
            target.rename(old)
        try:
            stage.rename(target)
        except Exception:
            if old:
                old.rename(target)
            raise
        committed = True
        return {**result, 'state': 'current', 'message': 'FL plugin index is up to date'}
    finally:
        # These paths are created above, always directly inside the configured database.
        _remove_index_staging(stage, old, committed, source)


def start(force=False, database=None):
    with _lock:
        if _state['state'] == 'indexing':
            return dict(_state)
        _state.update(state='indexing', message='Indexing FL plugins…')
    def worker():
        try:
            command = ([sys.executable, '--fl-index'] if getattr(sys, 'frozen', False)
                       else [sys.executable, '-m', 'app.fl_index'])
            completed = subprocess.run(command + [str(Path(database or DB_PATH).resolve()), 'force' if force else 'check'],
                                       capture_output=True, text=True, encoding='utf-8', timeout=600,
                                       cwd=str(Path(__file__).resolve().parent.parent),
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            if completed.returncode:
                raise RuntimeError(completed.stderr.strip() or 'FL indexing process failed')
            result = json.loads(completed.stdout.strip().splitlines()[-1])
        except Exception as exc:
            result = {'state': 'error', 'message': str(exc)}
        with _lock:
            _state.clear()
            _state.update(result)
    threading.Thread(target=worker, name='fl-plugin-index', daemon=True).start()
    return status()


def main(args):
    try:
        with db.connect(args[0]) as conn:
            result = rebuild(conn, len(args) > 1 and args[1] == 'force')
    except Exception as exc:
        result = {'state': 'error', 'message': str(exc)}
    print(json.dumps({k: v for k, v in result.items() if k not in ('entries', 'group_names')}, ensure_ascii=True))
    return 0




def _remove_index_staging(stage, old, committed, source):
    for folder in (stage, old if committed else None):
        if folder and folder.exists() and folder.resolve().parent == source.parent:
            shutil.rmtree(folder)


def _check_scan_signature(conn, source, signature):
    check = hashlib.sha256(b'vext-alphabetical-v2:30')
    for record in [r for r in fl_records.installed(conn) if r['fst'].is_file()]:
        for path in (record['nfo'], record['fst']):
            check.update(path.relative_to(source).as_posix().encode())
            check.update(path.read_bytes())
    if check.hexdigest() != signature:
        raise ValueError('FL scan changed during indexing. Re-index when the scan finishes.')


def _records_signature(records, source):
    digest = hashlib.sha256(b'vext-alphabetical-v2:30')
    for record in records:
        for path in (record['nfo'], record['fst']):
            digest.update(path.relative_to(source).as_posix().encode())
            digest.update(path.read_bytes())
    signature = digest.hexdigest()
    return signature


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
