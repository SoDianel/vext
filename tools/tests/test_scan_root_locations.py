"""Standard VST/VST2 folders and shared scan roots. Every database is a temporary fixture."""
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-scan-roots-tests-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from app import config, db


OLD = r'C:\Old'


def test_seed_keeps_manual_and_disabled_rows_and_retires_removed_keys(catalog, monkeypatch):
    from types import SimpleNamespace
    locations = [SimpleNamespace(key='test-key', label='Test', host_path=r'C:\Detected',
                                format='VST3', default_type='unknown', extensions=('.vst3',), recurse_vendor_dirs=True)]
    monkeypatch.setattr(config, 'detect_locations', lambda override: locations)
    db.seed_scan_roots(catalog)
    catalog.execute("UPDATE scan_roots SET enabled=0 WHERE location_key='test-key'")
    locations[0].host_path = r'C:\NewDetected'
    db.seed_scan_roots(catalog)
    row = catalog.execute("SELECT host_path, enabled FROM scan_roots WHERE location_key='test-key'").fetchone()
    assert tuple(row) == (r'C:\NewDetected', 0)
    catalog.execute("UPDATE scan_roots SET source='manual', host_path=? WHERE location_key='test-key'", (OLD,))
    locations[0].host_path = r'C:\ThirdDetected'
    db.seed_scan_roots(catalog)
    row = catalog.execute("SELECT host_path, detected_path, enabled FROM scan_roots WHERE location_key='test-key'").fetchone()
    assert tuple(row) == (OLD, r'C:\ThirdDetected', 0)
    locations.clear()
    db.seed_scan_roots(catalog)
    assert catalog.execute("SELECT location_key FROM scan_roots WHERE host_path=?", (OLD,)).fetchone()[0] is None


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / 'db.sqlite'
    db.init_db(path)
    with db.connect(path) as conn:
        yield conn


def test_vst_and_vst2_default_to_steinberg_folder_per_architecture():
    paths = {loc.key: loc.host_path for loc in config.detect_locations()}
    x64 = os.path.join(config.PROGRAM_FILES, 'Steinberg', 'VstPlugins')
    x32 = os.path.join(config.PROGRAM_FILES_X86, 'Steinberg', 'VstPlugins')
    assert paths['vst_x64'] == paths['vst2_x64'] == x64
    assert paths['vst_x32'] == paths['vst2_x32'] == x32
    assert x64 != x32


def test_shared_folder_is_scanned_once_and_all_rows_are_kept(catalog):
    db.seed_scan_roots(catalog)
    rows = [r for r in db.list_scan_roots(catalog) if r['location_key'] in
            ('vst_x64', 'vst2_x64', 'vst_x32', 'vst2_x32')]
    assert len(rows) == 4
    vst2 = [r for r in db.scan_roots_as_objects(catalog) if r.format == 'VST2']
    assert len(vst2) == 2
    assert len({r.host_path.lower() for r in vst2}) == 2


def test_old_unique_host_path_table_is_rebuilt_without_losing_rows(tmp_path):
    path = tmp_path / 'old.sqlite'
    conn = sqlite3.connect(path)
    conn.executescript(db.SCHEMA.replace('host_path           TEXT NOT NULL,\n    format              TEXT NOT NULL,          -- VST3',
                                         'host_path           TEXT NOT NULL UNIQUE,\n    format              TEXT NOT NULL,          -- VST3'))
    conn.execute("INSERT INTO scan_roots (host_path, format, extensions, source, added_at) VALUES ('C:\\Old', 'VST2', '.dll', 'custom', 'x')")
    conn.commit()
    conn.close()
    db.init_db(path)
    with db.connect(path) as conn:
        assert 'UNIQUE' not in conn.execute("SELECT sql FROM sqlite_master WHERE name='scan_roots'").fetchone()[0].split('host_path')[1].split(',')[0]
        assert conn.execute("SELECT host_path FROM scan_roots WHERE host_path=?", (OLD,)).fetchone()
        conn.execute("INSERT INTO scan_roots (host_path, format, source, added_at) VALUES (?, 'VST2', 'custom', 'x')", (OLD,))


def test_duplicate_builtin_rows_with_one_key_are_collapsed(catalog):
    db.seed_scan_roots(catalog)
    catalog.execute("INSERT INTO scan_roots (host_path, format, source, added_at, location_key) "
                    "VALUES (?, 'VST2', 'builtin', 'x', 'vst_x64')", (r'C:\Program Files\Common Files\VST2',))
    db.seed_scan_roots(catalog)
    keys = [r['location_key'] for r in db.list_scan_roots(catalog) if r['location_key']]
    assert len(keys) == len(set(keys))
