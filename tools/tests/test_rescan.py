"""Metadata > Re-scan and Re-analyze: plugins read from disk again, one job, no pictures or links touched."""
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-rescan-tests-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from app import db, metadata_jobs, scan_service, scanner
from app.config import ScanRoot


@pytest.fixture
def catalog(tmp_path):
    path = str(tmp_path / 'db.sqlite')
    db.init_db(path)
    folder = tmp_path / 'VST3'
    folder.mkdir()
    with db.connect(path) as conn:
        db.seed_categories(conn)
        db.seed_plugin_types(conn)
        db.add_scan_root(conn, str(folder), 'VST3', 'effect', ('.vst3',), True)
    return path, folder


def store(conn, folder, name):
    file = folder / f'{name}.vst3'
    file.write_bytes(b'fixture ' * 10)
    root = ScanRoot(str(folder), str(folder), 'VST3', 'effect', ('.vst3',), True)
    rec = scanner._process_entry(file, root)
    pid, _ = scan_service._store_record(conn, rec, {'by_path': {}, 'by_filename': {}, 'waves_versions': set()}, set())
    return pid, file


def test_wave5_list_waves_shells_deduplicates_versions_and_remembers_failure(monkeypatch):
    from types import SimpleNamespace
    from app import plugin_host
    monkeypatch.setattr(scan_service, '_unlistable_shells', set())
    roots = [SimpleNamespace(format=fmt, host_path=name) for fmt, name in [
        ('VST3', 'skip'), ('WAVES', 'missing'), ('WAVES', 'vst2'), ('WAVES', 'cached'),
        ('WAVES', 'failed'), ('WAVES', 'failed'), ('WAVES', 'good')]]
    monkeypatch.setattr(scanner, 'plugin_entries', lambda root: [(root.host_path, 'entry'), ('must-not-read', '')])
    monkeypatch.setattr(scan_service.waves, 'bundle_version', lambda host: host)
    monkeypatch.setattr(scan_service.waves, 'find_shell', lambda host: None if host == 'missing' else (host, 'VST2' if host == 'vst2' else 'VST3'))
    monkeypatch.setattr(scan_service.waves, 'cached_shell_names', lambda shell: [] if shell == 'cached' else None)
    calls, logs = [], []
    monkeypatch.setattr(plugin_host, 'list_shell_names', lambda shell: calls.append(shell) or (['A'] if shell == 'good' else None))
    scan_service._list_waves_shells(roots, logs.append)
    assert calls == ['failed', 'good'] and scan_service._unlistable_shells == {'failed'}
    assert len(logs) == 4 and "couldn't be listed" in logs[1] and '1 plugin(s)' in logs[-1]
    scan_service._list_waves_shells(roots, logs.append)
    assert calls == ['failed', 'good', 'good']


def test_wave5_analyze_scopes_changes_and_preserves_manual_types(catalog, monkeypatch):
    path, folder = catalog
    with db.connect(path) as conn:
        wanted, _ = store(conn, folder, 'Target')
        manual, _ = store(conn, folder, 'Manual')
        outside, _ = store(conn, folder, 'Outside')
        conn.execute("UPDATE plugins SET vendor='raw', vendor_source='metadata', plugin_type='unknown' WHERE id IN (?,?)", (wanted, outside))
        db.update_plugin_manual(conn, manual, {'vendor': 'manual', 'plugin_type': 'synth'})
        monkeypatch.setattr(scan_service.vendors_catalog, 'canonicalize', lambda value: 'Canonical' if value == 'raw' else value)
        calls = []
        monkeypatch.setattr(scan_service.enrichment, 'apply', lambda conn, want: calls.append(want) or {'filled': 0, 'ambiguous': 0})
        monkeypatch.setattr(scan_service.curated_catalog, 'lookup', lambda fmt, name: (['effect:Delay'], 'Fixture description'))
        monkeypatch.setattr(scan_service.vendor_org, 'vendor_from_path', lambda *args: 'Fallback')
        monkeypatch.setattr(scan_service.dedup, 'siblings_of', lambda *args: [])
        monkeypatch.setattr(scan_service.categorizer, 'categorize_name', lambda name: [])
        # Use an actual seeded slug so the resulting type is derived by the real DB helpers.
        slug = conn.execute("SELECT slug FROM categories WHERE slug NOT LIKE 'instrument%' LIMIT 1").fetchone()[0]
        monkeypatch.setattr(scan_service.curated_catalog, 'lookup', lambda fmt, name: ([slug], 'Fixture description'))
        result = scan_service.analyze(conn, [wanted, manual], all_roots=[])
        assert result == {'enrich': {'filled': 0, 'ambiguous': 0}, 'heuristic_tagged': 0,
                          'canonicalized': 1, 'path_vendor_filled': 0, 'curated_tagged': 2,
                          'propagated': 0, 'type_derived': 1}
        assert calls == [{wanted, manual}]
        assert db.get_plugin(conn, wanted)['vendor'] == 'Canonical'
        assert db.get_plugin(conn, wanted)['plugin_type'] == 'effect'
        assert db.get_plugin(conn, manual)['plugin_type'] == 'synth'
        assert db.get_plugin(conn, outside)['vendor'] == 'raw'
        assert outside not in db.category_slugs_by_plugin(conn)


def test_rescan_rereads_the_file_and_reports_what_changed(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        pid, file = store(conn, folder, 'Delay One')
        file.write_bytes(b'a much longer fixture ' * 50)
        changed = scan_service.Rescan(conn).one(conn, pid)
        assert changed['size_bytes'][1] > changed['size_bytes'][0]


def test_rescan_fails_a_missing_file_and_skips_quarantined_and_unknown_rows(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        pid, file = store(conn, folder, 'Gone')
        rescan = scan_service.Rescan(conn)
        file.unlink()
        with pytest.raises(ValueError, match="isn't there any more"):
            rescan.one(conn, pid)
        with pytest.raises(metadata_jobs.ItemSkipped):
            rescan.one(conn, 99999)
        rescan.quarantined.add(db.get_plugin(conn, pid)['host_path'].lower())
        with pytest.raises(metadata_jobs.ItemSkipped, match='quarantine'):
            rescan.one(conn, pid)


def test_rescan_never_touches_pictures_links_or_owner_values(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        pid, file = store(conn, folder, 'Mine')
        db.update_plugin_manual(conn, pid, {'vendor': 'My Vendor', 'store_url': 'https://example.test/mine'})
        scan_service.Rescan(conn).one(conn, pid)
        row = db.get_plugin(conn, pid)
        assert row['vendor'] == 'My Vendor' and row['vendor_source'] == 'manual'
        assert row['store_url'] == 'https://example.test/mine'


def test_finish_drops_a_suggestion_that_the_catalog_now_agrees_with(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        pid, _ = store(conn, folder, 'Agrees')
        db.update_plugin_manual(conn, pid, {'vendor': 'Acme', 'plugin_type': 'effect'})
        db.upsert_enrichment_suggestion(conn, pid, {'vendor': 'acme', 'plugin_type': 'effect', 'confidence': 'high'})
        assert scan_service.drop_moot_suggestions(conn, [pid]) == 2
        assert conn.execute("SELECT COUNT(*) FROM enrichment_suggestions WHERE plugin_id=?", (pid,)).fetchone()[0] == 0
        # a suggestion that differs stays
        db.upsert_enrichment_suggestion(conn, pid, {'vendor': 'Other Co', 'confidence': 'high'})
        assert scan_service.drop_moot_suggestions(conn, [pid]) == 0
        assert conn.execute("SELECT vendor FROM enrichment_suggestions WHERE plugin_id=?", (pid,)).fetchone()[0] == 'Other Co'


def test_a_rescan_job_runs_every_item_then_the_analysis_once(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        ids = [store(conn, folder, n)[0] for n in ('One', 'Two', 'Three')]
    finished = []
    holder = {}

    def runner(conn, pid):
        holder.setdefault('rescan', scan_service.Rescan(conn)).one(conn, pid)

    def finalize(conn, done):
        finished.append(list(done))
        holder['rescan'].finish(conn, done)

    job = metadata_jobs.start('rescan', 'vendor', ids, runner, db_path=path, finalize=finalize)
    end = time.time() + 20
    while time.time() < end and metadata_jobs.snapshot(job)['running']:
        time.sleep(0.05)
    snap = metadata_jobs.snapshot(job)
    assert snap['state'] == 'done' and snap['counts']['done'] == 3
    assert finished == [ids]                                   # once, with everything that finished


def test_reanalyze_helper_runs_the_passes_over_the_ids_only(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        a, _ = store(conn, folder, 'Reverb Plate')
        b, _ = store(conn, folder, 'Reverb Hall')
        conn.execute("UPDATE plugins SET vendor_note='stale' WHERE id IN (?, ?)", (a, b))
        scan_service.refresh_analysis(conn, [a])
        assert db.get_plugin(conn, a)['vendor_note'] is None    # (blank vendor + a note) is forgotten for a
        assert db.get_plugin(conn, b)['vendor_note'] == 'stale'

