"""Plugin moves preserve artwork and metadata. Every file is a temporary fixture."""
import os
import shutil
import sys
import tempfile
from pathlib import Path

WORK = tempfile.mkdtemp(prefix='vext-locations-tests-')
os.environ['VEXT_ROOT'] = WORK
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from PIL import Image
from app import db, pictures, plugin_host, plugin_locations as loc, scan_service
from app.config import PROJECT_ROOT, ScanRoot

assert Path(PROJECT_ROOT).resolve() == Path(WORK).resolve()


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / 'db.sqlite'
    db.init_db(path)
    with db.connect(path) as conn:
        db.seed_categories(conn)
        yield conn


def add(conn, path, name='Relocated', fmt='VST3'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'fixture, never loaded')
    pid = conn.execute("INSERT INTO plugins(name, normalized_name, vendor, vendor_source, format, host_path, status, scanned_at, size_bytes) VALUES(?,?, 'Owner vendor','manual',?,?,'ok','today',?)",
                       (name, name.lower(), fmt, str(path), path.stat().st_size)).lastrowid
    image = Path(plugin_host.image_path(str(path)))
    image.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', (80, 60), 'green').save(image)
    pictures.record_source(conn, str(path), 'web', 'https://example.test/image.png')
    return pid, image


def test_reorganize_action_keeps_png_provenance_categories_and_id(catalog, tmp_path):
    conn = catalog
    old, new = tmp_path / 'Plugin.vst3', tmp_path / 'Vendor' / 'Plugin.vst3'
    pid, image = add(conn, old)
    slug = conn.execute('SELECT slug FROM categories LIMIT 1').fetchone()[0]
    db.set_plugin_categories_manual(conn, pid, [slug])
    aid = db.create_action(conn, pid, 'reorganize', 'fixture')
    new.parent.mkdir(); old.rename(new)
    db.mark_action_applied(conn, aid, str(new))
    assert db.get_plugin(conn, pid)['host_path'] == str(new)
    assert Path(plugin_host.image_path(str(new))).read_bytes() == image.read_bytes()
    assert pictures.picture_info(conn, str(new))['source'] == 'web'
    assert pictures.picture_info(conn, str(new))['url'] == 'https://example.test/image.png'
    assert db.category_slugs_by_plugin(conn)[pid] == [slug]


def test_external_move_then_rescan_preserves_catalog_row_and_manual_metadata(catalog, tmp_path):
    conn = catalog
    old, new = tmp_path / 'Plugin.vst3', tmp_path / 'Different vendor' / 'Plugin.vst3'
    pid, image = add(conn, old)
    loc.seed(conn)
    new.parent.mkdir(); old.rename(new)
    rec = dict(db.get_plugin(conn, pid)); rec['host_path'] = str(new)
    assert loc.reconcile(conn, [rec]) == 1
    rec['vendor'] = 'Binary default'; rec['vendor_source'] = 'binary'
    assert db.upsert_plugin(conn, rec) == pid
    assert db.get_plugin(conn, pid)['vendor'] == 'Owner vendor'
    assert Path(plugin_host.image_path(str(new))).read_bytes() == image.read_bytes()
    assert conn.execute('SELECT plugin_id FROM plugin_locations WHERE host_path=?', (str(old),)).fetchone()[0] == pid


def test_copy_does_not_steal_identity_from_existing_original(catalog, tmp_path):
    conn = catalog
    old, new = tmp_path / 'One' / 'Plugin.vst3', tmp_path / 'Two' / 'Plugin.vst3'
    pid, _ = add(conn, old); loc.seed(conn)
    new.parent.mkdir(); shutil.copy2(old, new)
    rec = dict(db.get_plugin(conn, pid)); rec['host_path'] = str(new)
    assert loc.reconcile(conn, [rec]) == 0
    assert db.get_plugin(conn, pid)['host_path'] == str(old)


def test_ambiguous_copy_move_is_not_guessed(catalog, tmp_path):
    conn = catalog
    old, a, b = tmp_path / 'Old' / 'Plugin.vst3', tmp_path / 'A' / 'Plugin.vst3', tmp_path / 'B' / 'Plugin.vst3'
    pid, _ = add(conn, old); loc.seed(conn)
    a.parent.mkdir(); b.parent.mkdir(); shutil.copy2(old, a); shutil.copy2(old, b); old.unlink()
    records = [dict(db.get_plugin(conn, pid), host_path=str(p)) for p in (a, b)]
    assert loc.reconcile(conn, records) == 0


def test_older_vext_move_recovers_existing_root_keyed_image(catalog, tmp_path, monkeypatch):
    conn = catalog
    old, new = tmp_path / 'VST3' / 'Plugin.vst3', tmp_path / 'VST3' / 'Vendor' / 'Plugin.vst3'
    pid, image = add(conn, old)
    new.parent.mkdir(); old.rename(new)
    conn.execute('UPDATE plugins SET host_path=? WHERE id=?', (str(new), pid))
    root = ScanRoot(str(old.parent), str(old.parent), 'VST3', 'effect', ('.vst3',), True)
    monkeypatch.setattr(db, 'scan_roots_as_objects', lambda c: [root])
    assert loc.recover_pictures(conn) == 1
    assert Path(plugin_host.image_path(str(new))).read_bytes() == image.read_bytes()
    assert loc.recover_pictures(conn) == 0


def test_aax_auto_filter_retains_rows_and_clears_only_legacy_flags(catalog, tmp_path, monkeypatch):
    conn = catalog
    pid, _ = add(conn, tmp_path / 'A.aaxplugin', fmt='AAX')
    add(conn, tmp_path / 'A.vst3')
    conn.execute("UPDATE plugins SET status='needs_review',status_reason=? WHERE id=?", (scan_service.AAX_REVIEW_REASON, pid))
    scan_service.apply_aax_rule(conn, False)
    assert db.get_plugin(conn, pid)['status'] == 'ok'
    monkeypatch.setattr(scan_service, 'pro_tools_present', lambda c: False)
    assert [r['format'] for r in db.catalog_plugins(conn)] == ['VST3']
    assert len(db.all_plugins(conn)) == 2
    monkeypatch.setattr(scan_service, 'pro_tools_present', lambda c: True)
    assert {r['format'] for r in db.catalog_plugins(conn)} == {'VST3', 'AAX'}
    conn.execute("UPDATE plugins SET status='corrupted', status_reason='Actual file damage' WHERE id=?", (pid,))
    scan_service.apply_aax_rule(conn, False)
    assert db.get_plugin(conn, pid)['status_reason'] == 'Actual file damage'
