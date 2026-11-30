"""FL database tests use isolated records and PNGs, never installed plugins or FL."""
import os
import sys
import tempfile
from pathlib import Path

WORK = tempfile.mkdtemp(prefix='vext-fl-database-tests-')
os.environ['VEXT_ROOT'] = WORK
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from PIL import Image
from app import db, file_txn, fl_records, fl_reorganize as fr, plugin_host, scan_service, scanner
from app.config import PROJECT_ROOT

assert Path(PROJECT_ROOT).resolve() == Path(WORK).resolve()


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    path = tmp_path / 'catalog.db'
    db.init_db(path)
    with db.connect(path) as conn:
        db.seed_categories(conn)
        root = tmp_path / 'Plugin database'
        db.set_setting(conn, 'fl_plugin_db_root', str(root / 'Installed'))
        monkeypatch.setattr(scan_service, 'pro_tools_present', lambda c: False)
        yield conn, root, path


def plugin(conn, path, name='Actual plugin', vendor='Acme', fmt='VST3'):
    cur = conn.execute("INSERT INTO plugins(name,normalized_name,vendor,format,host_path,status,scanned_at,bitness) VALUES(?,?,?,?,?,'ok','today',64)",
                       (name, scanner.normalize_name(name), vendor, fmt, str(path)))
    return cur.lastrowid


def record(root, section, name, binary, sub='VST3', extra=''):
    nfo = root / 'Installed' / section / sub / (name + '.nfo')
    nfo.parent.mkdir(parents=True, exist_ok=True)
    nfo.write_text(f'ps_name={name}\nps_files=1\nps_file_filename_0={binary}\nps_file_vendorname_0=Acme\n{extra}', encoding='utf-8')
    nfo.with_suffix('.fst').write_bytes(b'FL scanned preset')
    return nfo


def picture(path, color='red'):
    target = Path(plugin_host.image_path(str(path)))
    target.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', (480, 300), color).save(target)
    return target


def browse(root, section, name, extra=''):
    fst = root / section / 'Existing' / (name + '.fst')
    fst.parent.mkdir(parents=True, exist_ok=True)
    fst.write_bytes(b'Preset')
    if extra:
        fst.with_suffix('.nfo').write_text(extra, encoding='utf-8')
    return fst


def test_wave5_place_disabled_missing_kept_current_updated_and_deduplicated(catalog):
    conn, root, _ = catalog
    fst = browse(root, 'Effects', 'Branches')
    host = root / 'plugins' / 'Branches.vst3'
    src = picture(host)
    disabled = fr._Pictures(root, False, False, 128)
    disabled.place(fst, str(src))
    assert not any(disabled.counts.values())
    missing = fr._Pictures(root, True, False, 128)
    missing.place(fst, None); missing.place(fst, str(src))
    assert missing.counts['missing'] == 1 and not fst.with_suffix('.png').exists()
    Image.new('RGB', (30, 20), 'blue').save(fst.with_suffix('.png'))
    foreign = fst.with_suffix('.png').read_bytes()
    kept = fr._Pictures(root, True, False, 128)
    kept.place(fst, str(src))
    assert kept.counts['kept'] == 1 and fst.with_suffix('.png').read_bytes() == foreign
    written = fr._Pictures(root, True, True, 128)
    written.place(fst, str(src)); written.place(fst, str(src))
    assert written.counts['updated'] == 1
    assert fst.with_suffix('.png').read_bytes() != foreign        # replaced in place
    assert not no_backup_folders(root)                           # and no copy left next to it
    fr._set_hidden(fst.with_suffix('.nfo'), False)
    fst.with_suffix('.nfo').write_text('ps_name=Keep identity\n', encoding='utf-8')
    current = fr._Pictures(root, True, False, 128)
    current.place(fst, str(src))
    assert current.counts['current'] == 1 and fr._bitmap_of(fst.with_suffix('.nfo')) == fst.with_suffix('.png').name


def test_wave5_entry_check_missing_broken_nonstandard_and_stale(catalog, monkeypatch):
    conn, root, _ = catalog
    fst = browse(root, 'Effects', 'Diagnostics')
    index = fl_records.context(conn)
    entry = fr._entry_check(conn, 'Effects', root / 'Effects', fst, index, [])
    assert entry['issues'] == ['no .nfo', 'no picture'] and entry['plugin_id'] is None
    fst.with_suffix('.nfo').write_text('Bitmap=missing.png', encoding='utf-8')
    fst.with_suffix('.png').write_bytes(b'not png')
    monkeypatch.setattr(fr, '_is_hidden', lambda path: False)
    entry = fr._entry_check(conn, 'Effects', root / 'Effects', fst, index, [])
    assert entry['issues'] == [".nfo isn't hidden", ".nfo points to missing.png, which isn't there", ".png isn't hidden", "picture can't be read"]
    monkeypatch.setattr(fr, '_png_info', lambda path: ((40, 77), 'old:1@77'))
    monkeypatch.setattr(fr, '_stale_reason', lambda mark, row: 'changed')
    entry = fr._entry_check(conn, 'Effects', root / 'Effects', fst, index, [])
    assert entry['source'] == 'vext' and entry['can_standardize'] and entry['stale'] == 'changed'
    assert entry['issues'][-2:] == ["VEXT's picture changed since (Update)", 'picture is 77 px tall: not a standard size (Resize it)']


def test_wave5_repair_keeps_valid_external_bitmap_and_repairs_missing_target(catalog, monkeypatch):
    conn, root, _ = catalog
    one = browse(root, 'Effects', 'Missing', 'Bitmap=absent.png')
    two = browse(root, 'Effects', 'Shared', 'Bitmap=shared.png')
    for path in [one.with_suffix('.png'), two.with_suffix('.png'), two.parent / 'shared.png']:
        path.write_bytes(b'picture')
    hidden = set()
    monkeypatch.setattr(fr, '_is_hidden', lambda path: path in hidden)
    monkeypatch.setattr(fr, '_set_hidden', lambda path, value: hidden.add(path))
    assert fr.repair(conn) == {'nfo_written': 1, 'hidden': 3}
    assert fr._bitmap_of(one.with_suffix('.nfo')) == 'Missing.png'
    assert fr._bitmap_of(two.with_suffix('.nfo')) == 'shared.png'
    assert fr.repair(conn) == {'nfo_written': 0, 'hidden': 0}


def test_wave5_fix_all_pictures_counts_unknown_missing_and_write_failure(catalog, monkeypatch):
    conn, root, _ = catalog
    for name in ('Unknown', 'Missing', 'Good', 'Failure'):
        browse(root, 'Effects', name)
    src = root / 'fixture.png'; Image.new('RGB', (400, 200)).save(src)
    monkeypatch.setattr(fr, '_plugin_for_fst', lambda conn, fst, index: None if fst.stem == 'Unknown' else {'host_path': fst.stem})
    monkeypatch.setattr(fr, 'picture_for_host_path', lambda host: None if host == 'Missing' else str(src))
    monkeypatch.setattr(fl_records, 'for_fst', lambda *a, **kw: {'nfo': root / 'source.nfo'})
    def copy(source, target):
        if target.stem == 'Failure': raise OSError('fixture failure')
    monkeypatch.setattr(fl_records, 'copy_nfo', copy)
    assert fr.fix_all_pictures(conn, 128) == {'written': 1, 'current': 0, 'unknown': 1, 'no_picture': 1, 'failed': 1, 'backup': None}


def test_wave5_vext_thumbnails_only_yields_known_owned_selected_images(catalog, monkeypatch):
    conn, root, _ = catalog
    for name in ('Own', 'Foreign', 'OtherBitmap', 'Unknown', 'NotSelected', 'Missing'):
        fst = browse(root, 'Effects', name)
        if name != 'Missing': fst.with_suffix('.png').write_bytes(b'fixture')
        if name == 'OtherBitmap': fst.with_suffix('.nfo').write_text('Bitmap=other.png', encoding='utf-8')
    monkeypatch.setattr(fr, '_png_info', lambda path: ((10, 64), None if path.stem == 'Foreign' else 'mark@64'))
    monkeypatch.setattr(fr, '_plugin_for_fst', lambda conn, fst, idx: None if fst.stem == 'Unknown' else {'id': 2 if fst.stem == 'NotSelected' else 1})
    rows = list(fr._vext_thumbnails(conn, [1]))
    assert [(fst.stem, row['id'], mark, size) for fst, row, png, mark, size in rows] == [('Own', 1, 'mark@64', (10, 64))]


def test_new_is_never_a_source_or_consumed(catalog):
    conn, root, _ = catalog
    pid = plugin(conn, root / 'plugins' / 'Actual.vst3')
    record(root, 'Effects', 'Scanned', root / 'plugins' / 'Actual.vst3')
    new = record(root, 'Effects', 'Only in New', root / 'plugins' / 'Other.vst3', sub='New')
    before = {p: p.read_bytes() for p in new.parent.iterdir()}
    plan = fr.propose(conn, 'vendor')
    assert [e['ps_name'] for e in plan['Effects']['entries']] == ['Scanned']
    assert plan['Effects']['entries'][0]['plugin_id'] == pid
    fr.apply(conn, 'vendor')
    assert {p: p.read_bytes() for p in new.parent.iterdir()} == before
    assert not (root / 'Effects' / 'Only in New.fst').exists()
    assert (root / 'Effects' / 'Acme' / 'Scanned.fst').exists()


def test_image_uses_binary_field_even_when_display_name_matches_another_plugin(catalog):
    conn, root, _ = catalog
    correct = root / 'plugins' / 'Correct.vst3'
    wrong = root / 'plugins' / 'Wrong.vst3'
    pid = plugin(conn, correct, name='Different display name')
    plugin(conn, wrong, name='FL Alias')
    picture(correct, 'red'); picture(wrong, 'blue')
    record(root, 'Effects', 'FL Alias', correct)
    fst = browse(root, 'Effects', 'FL Alias')
    result = fr.fix_pictures(conn, [str(fst)], 128)
    assert result['fixed'] == 1 and result['entries'][0]['plugin_id'] == pid
    with Image.open(fst.with_suffix('.png')) as im:
        assert im.height == 128 and im.getpixel((5, 5)) == (255, 0, 0)


def test_no_name_or_manual_link_fallback_without_installed_record(catalog):
    conn, root, _ = catalog
    host = root / 'plugins' / 'Target.vst3'
    pid = plugin(conn, host, name='Same Name'); picture(host)
    fst = browse(root, 'Effects', 'Same Name')
    db.set_fl_link(conn, 'Same Name', pid)
    result = fr.fix_pictures(conn, [str(fst)], 256)
    assert result['fixed'] == 0 and result['entries'][0]['plugin_id'] is None
    assert not fst.with_suffix('.png').exists()


def test_primary_filename_is_authority_not_secondary_field(catalog):
    conn, root, _ = catalog
    host = root / 'plugins' / 'Other.vst3'
    plugin(conn, host); picture(host)
    record(root, 'Effects', 'Alias', root / 'plugins' / 'Absent.vst3', extra=f'ps_files=2\nps_file_filename_1={host}\n')
    fst = browse(root, 'Effects', 'Alias')
    assert fr.fix_pictures(conn, [str(fst)], 64)['fixed'] == 0
    inv = fr.inventory(conn)
    assert len(inv['not_in_vext']) == 1 and len(inv['not_in_fl']) == 1


def test_browse_own_nfo_overrides_a_same_stem_installed_candidate(catalog):
    conn, root, _ = catalog
    host = root / 'plugins' / 'Real.vst3'
    plugin(conn, host); picture(host)
    record(root, 'Effects', 'Alias', host)
    fst = browse(root, 'Effects', 'Alias', 'ps_file_filename_0=C:\\Absent\\Other.vst3\n')
    assert fr.fix_pictures(conn, [str(fst)], 64)['fixed'] == 0


def test_matching_is_scoped_to_effects_or_generators(catalog):
    conn, root, _ = catalog
    fx, synth = root / 'plugins' / 'Fx.vst3', root / 'plugins' / 'Synth.vst3'
    fxid, sid = plugin(conn, fx), plugin(conn, synth)
    record(root, 'Effects', 'Same', fx); record(root, 'Generators', 'Same', synth)
    fst1, fst2 = browse(root, 'Effects', 'Same'), browse(root, 'Generators', 'Same')
    inv = fr.inventory(conn)
    assert {e['fst']: e['plugin_id'] for e in inv['entries']} == {str(fst1): fxid, str(fst2): sid}


def test_ambiguous_binary_filename_is_not_guessed(catalog):
    conn, root, _ = catalog
    plugin(conn, root / 'VendorA' / 'Same.vst3')
    plugin(conn, root / 'VendorB' / 'Same.vst3')
    record(root, 'Effects', 'Same', root / 'Old' / 'Same.vst3')
    assert fr.propose(conn, 'vendor')['Effects']['entries'][0]['plugin_id'] is None


def test_existing_source_path_is_not_matched_to_another_copy(catalog):
    conn, root, _ = catalog
    host = root / 'Elsewhere' / 'Same.vst3'
    plugin(conn, host)
    old = root / 'Original' / 'Same.vst3'
    old.parent.mkdir(parents=True); old.write_bytes(b'other binary')
    record(root, 'Effects', 'Same', old)
    assert fr.propose(conn, 'vendor')['Effects']['entries'][0]['plugin_id'] is None


def test_organized_nfo_keeps_binary_identity_and_category_filing(catalog):
    conn, root, _ = catalog
    host = root / 'plugins' / 'Actual.vst3'
    pid = plugin(conn, host); picture(host)
    record(root, 'Effects', 'FL Alias', host)
    unrelated = browse(root, 'Effects', 'Custom user preset')
    slugs = [r[0] for r in conn.execute('SELECT slug FROM categories ORDER BY slug LIMIT 2')]
    db.set_plugin_categories_manual(conn, pid, slugs)
    tags = db.category_tags_by_plugin(conn)[pid]
    fr.apply(conn, 'category', thumb_height=64)
    for name, _, _ in tags:
        fst = root / 'Effects' / fr._safe_folder_name(name) / 'FL Alias.fst'
        assert fst.is_file()
        assert fl_records.fields(fst.with_suffix('.nfo'))['ps_file_filename_0'] == str(host)
        assert fr.fix_pictures(conn, [str(fst)], 128)['fixed'] == 1
    assert unrelated.read_bytes() == b'Preset'


def test_thumbnail_sizes_replace_in_place_and_keep_the_current_mark(catalog):
    conn, root, _ = catalog
    host = root / 'plugins' / 'Picture.vst3'
    plugin(conn, host); picture(host)
    record(root, 'Effects', 'Picture', host)
    fst = browse(root, 'Effects', 'Picture')
    Image.new('RGB', (77, 77), 'blue').save(fst.with_suffix('.png'))
    result = fr.fix_pictures(conn, [str(fst)], 128)
    assert result['backup'] is None and result['fixed'] == 1
    assert fr._png_info(fst.with_suffix('.png'))[0][1] == 128   # VEXT's picture now
    assert not no_backup_folders(root)
    assert fr.fix_all_pictures(conn, 128)['current'] == 1
    assert fr.resize_pictures(conn, [str(fst)], 64)['resized'] == 1
    assert fr._png_info(fst.with_suffix('.png'))[0][1] == 64


def test_waves_shell_does_not_guess_images_by_name(catalog):
    conn, root, _ = catalog
    host = root / 'Waves' / 'C4.bundle'
    plugin(conn, host, name='C4', vendor='Waves', fmt='WAVES'); picture(host)
    record(root, 'Effects', 'C4 Stereo', 'C:\\VST3\\WaveShell1-VST3 15.5_x64.vst3')
    fst = browse(root, 'Effects', 'C4 Stereo')
    assert fr.fix_pictures(conn, [str(fst)], 128)['fixed'] == 0


def test_installed_or_external_paths_cannot_be_thumbnail_targets(catalog):
    conn, root, _ = catalog
    host = root / 'plugins' / 'One.vst3'
    plugin(conn, host); picture(host)
    nfo = record(root, 'Effects', 'One', host)
    result = fr.fix_pictures(conn, [str(nfo.with_suffix('.fst')), str(root.parent / 'Outside.fst')], 128)
    assert result['fixed'] == 0 and len(result['skipped']) == 2


def test_new_changes_do_not_invalidate_preview_but_scanned_changes_do(catalog):
    conn, root, _ = catalog
    record(root, 'Effects', 'One', 'C:\\Plugins\\One.vst3')
    before = fr.revision(conn)
    record(root, 'Effects', 'New only', 'C:\\Plugins\\New.vst3', sub='New')
    assert fr.revision(conn) == before
    record(root, 'Generators', 'Two', 'C:\\Plugins\\Two.vst3')
    assert fr.revision(conn) != before


def test_api_rejects_stale_apply(catalog, monkeypatch):
    from fastapi.testclient import TestClient
    from app import web, security
    conn, root, path = catalog
    conn.commit(); monkeypatch.setattr(web, 'DB_PATH', path)
    client = TestClient(web.app, base_url='http://127.0.0.1')
    assert client.get('/api/fl-sync/inventory').status_code == 404
    record(root, 'Effects', 'One', 'C:\\Plugins\\One.vst3')
    plan = client.get('/api/fl-database/preview').json()
    headers = {security.TOKEN_HEADER: security.TOKEN}
    body = {'mode': 'vendor', 'preview_revision': plan['_revision']}
    assert client.post('/api/fl-database/apply', json=body).status_code == 403
    record(root, 'Effects', 'Two', 'C:\\Plugins\\Two.vst3')
    assert client.post('/api/fl-database/apply', headers=headers, json=body).status_code == 409
    body['preview_revision'] = client.get('/api/fl-database/preview').json()['_revision']
    assert client.post('/api/fl-database/apply', headers=headers, json=body).status_code == 200
    assert client.get('/api/fl-database/preview?scope=new').status_code == 400


def test_fl_cross_reference_excludes_new(catalog):
    from app import fl_database
    conn, root, _ = catalog
    record(root, 'Effects', 'OnlyNew', 'C:\\Plugins\\OnlyNew.vst3', sub='New')
    record(root, 'Effects', 'Scanned', 'C:\\Plugins\\Scanned.vst3')
    index = fl_database.build_index(str(root / 'Installed'))
    assert fl_database.lookup('C:\\Plugins\\OnlyNew.vst3', None, index) is None
    assert fl_database.lookup('C:\\Plugins\\Scanned.vst3', None, index)['name'] == 'Scanned'


def test_vendor_change_moves_thumbnail_and_keeps_full_nfo(catalog):
    conn, root, _ = catalog
    host = root / 'plugins' / 'Moved.vst3'
    pid = plugin(conn, host); picture(host)
    record(root, 'Effects', 'Moved', host)
    fr.apply(conn, 'vendor')
    old = root / 'Effects' / 'Acme' / 'Moved.fst'
    previous = old.with_suffix('.png').read_bytes()
    conn.execute('UPDATE plugins SET vendor=? WHERE id=?', ('New vendor', pid))
    result = fr.apply(conn, 'vendor', pictures=False)
    dest = root / 'Effects' / 'New vendor' / 'Moved.fst'
    assert dest.is_file() and not old.exists() and result['Effects']['moved'] == 1
    assert dest.with_suffix('.png').read_bytes() == previous
    assert fl_records.fields(dest.with_suffix('.nfo'))['ps_file_filename_0'] == str(host)
    assert result['Effects']['backup'] is None and result['Effects']['thumbnail_backup'] is None
    assert not no_backup_folders(root)


def test_same_timestamp_images_cannot_share_a_current_marker(catalog):
    conn, root, _ = catalog
    a, b = root / 'plugins' / 'A.vst3', root / 'plugins' / 'B.vst3'
    plugin(conn, a); plugin(conn, b)
    red, blue = picture(a, 'red'), picture(b, 'blue')
    os.utime(blue, ns=(red.stat().st_atime_ns, red.stat().st_mtime_ns))
    nfo = record(root, 'Effects', 'Alias', a)
    fst = browse(root, 'Effects', 'Alias')
    fr.fix_pictures(conn, [str(fst)], 128)
    nfo.write_text(nfo.read_text().replace(str(a), str(b)), encoding='utf-8')
    fl_records.copy_nfo(nfo, fst.with_suffix('.nfo'))
    result = fr.fix_pictures(conn, [str(fst)], 128)
    assert result['fixed'] == 1
    with Image.open(fst.with_suffix('.png')) as im:
        assert im.getpixel((5, 5)) == (0, 0, 255)


@pytest.mark.parametrize('filename', [r'%FLPath%\Plugins\Fruity\Effects\Test\Test_x64.dll',
                                      r'%FLPath%Plugins\Fruity\Effects\Test\Test_x64.dll'])
def test_native_record_macro_maps_to_its_plugin_folder(filename):
    assert fl_records.binary_key(filename, r'C:\FL') == r'c:\fl\plugins\fruity\effects\test'


def _filed(conn, root, name, color='red', section='Effects'):
    """A plugin with a picture, an Installed record and a browse-tree .fst."""
    host = root / 'plugins' / f'{name}.vst3'
    pid = plugin(conn, host, name=name)
    src = picture(host, color)
    record(root, section, name, host)
    return pid, host, src, browse(root, section, name)


def _bump(path):
    """A new picture file: the modification time moves on (the clock can be coarse)."""
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


def test_stale_thumbnails_and_refresh_touch_only_vext_thumbnails(catalog):
    conn, root, _ = catalog
    a, host_a, src_a, fst_a = _filed(conn, root, 'Alpha')
    b, host_b, src_b, fst_b = _filed(conn, root, 'Beta')
    c, host_c, src_c, fst_c = _filed(conn, root, 'Gamma')
    d, host_d, src_d, fst_d = _filed(conn, root, 'Delta')
    fr.fix_pictures(conn, [str(fst_a), str(fst_b)], 128)
    fr.fix_pictures(conn, [str(fst_d)], 64)
    Image.new('RGB', (90, 60), 'blue').save(fst_c.with_suffix('.png'))   # FL's / the owner's: no VEXT mark
    owner_bytes = fst_c.with_suffix('.png').read_bytes()
    assert fr.stale_thumbnails(conn) == []
    assert fr.inventory(conn)['counts']['stale_vext'] == 0

    Image.new('RGB', (480, 300), 'green').save(src_a); _bump(src_a)   # Alpha's picture changed
    src_b.unlink()                                                    # Beta's picture removed
    Image.new('RGB', (480, 300), 'green').save(src_c); _bump(src_c)   # Gamma's changed, but its thumbnail is not VEXT's
    stale = {s['plugin_id']: s for s in fr.stale_thumbnails(conn)}
    assert {k: v['reason'] for k, v in stale.items()} == {a: 'changed', b: 'removed'}
    assert stale[a]['fst'] == str(fst_a) and stale[a]['name'] == 'Alpha'
    assert list(s['plugin_id'] for s in fr.stale_thumbnails(conn, [b, c])) == [b]
    inv = fr.inventory(conn)
    assert inv['counts']['stale_vext'] == 2
    issues = {e['plugin_id']: e['issues'] for e in inv['entries'] if e['stale']}
    assert any('changed since' in i for i in issues[a]) and any('removed' in i for i in issues[b])

    # Alpha: rewritten at its own height (128) from the new picture; Beta and the others stay put.
    result = fr.refresh_for_plugins(conn, [a])
    assert (result['updated'], result['removed'], result['backup']) == (1, 0, None)
    with Image.open(fst_a.with_suffix('.png')) as im:
        assert im.size[1] == 128 and im.getpixel((5, 5))[:3] == (0, 128, 0)
    assert fst_b.with_suffix('.png').is_file()
    assert [s['plugin_id'] for s in fr.stale_thumbnails(conn)] == [b]

    # Delta (64 px) is current: refreshed nowhere, kept at 64.
    assert fr.refresh_for_plugins(conn, [d])['updated'] == 0
    assert fr._png_info(fst_d.with_suffix('.png'))[0][1] == 64

    # Beta: deleted, and the Bitmap line goes; the rest of its .nfo stays. No copy is kept.
    result = fr.refresh_for_plugins(conn, [b])
    assert (result['updated'], result['removed'], result['backup']) == (0, 1, None)
    assert not no_backup_folders(root)
    assert not fst_b.with_suffix('.png').exists()
    text = fst_b.with_suffix('.nfo').read_text(encoding='utf-8')
    assert 'Bitmap' not in text and 'ps_name=Beta' in text
    assert fr.stale_thumbnails(conn) == [] and fr.inventory(conn)['counts']['stale_vext'] == 0

    # Everything at once never touches a thumbnail VEXT didn't make.
    result = fr.refresh_for_plugins(conn, None)
    assert result['updated'] == result['removed'] == 0
    assert fst_c.with_suffix('.png').read_bytes() == owner_bytes
    assert fr.refresh_for_plugins(conn, [c])['kept'] == 1
    assert fst_c.with_suffix('.png').read_bytes() == owner_bytes


def test_refresh_uses_the_pixel_height_of_a_legacy_mark(catalog):
    conn, root, _ = catalog
    a, host, src, fst = _filed(conn, root, 'Legacy')
    from PIL import PngImagePlugin
    info = PngImagePlugin.PngInfo()
    info.add_text(fr._VEXT_MARK_KEY, f'{Path(src).stem}:1')   # a mark with no "@<height>", and an old picture time
    Image.new('RGB', (100, 64), 'red').save(fst.with_suffix('.png'), pnginfo=info)
    fr._write_bitmap_nfo(fst.with_suffix('.nfo'), fst.with_suffix('.png').name)
    assert [s['reason'] for s in fr.stale_thumbnails(conn)] == ['changed']
    assert fr.refresh_for_plugins(conn, [a])['updated'] == 1
    assert fr._png_info(fst.with_suffix('.png'))[0][1] == 64
    odd = fst.with_suffix('.png')
    fr._set_hidden(odd, False)  # Windows refuses truncating an existing hidden file with open('w+b').
    info = PngImagePlugin.PngInfo()
    info.add_text(fr._VEXT_MARK_KEY, f'{Path(src).stem}:1')
    Image.new('RGB', (100, 50), 'red').save(odd, pnginfo=info)   # 50 px is not a standard size: 256
    assert fr.refresh_for_plugins(conn, [a])['updated'] == 1
    assert fr._png_info(odd)[0][1] == 256


def test_stale_thumbnail_endpoints_are_explicit_only(catalog, monkeypatch):
    conn, root, path = catalog
    a, host, src, fst = _filed(conn, root, 'Endpoint')
    fr.fix_pictures(conn, [str(fst)], 128)
    Image.new('RGB', (480, 300), 'green').save(src); _bump(src)
    from app import security, web
    from fastapi.testclient import TestClient
    monkeypatch.setattr(web, 'DB_PATH', str(path))
    conn.commit()  # the HTTP endpoint reads through a separate connection
    client = TestClient(web.app, base_url='http://127.0.0.1:8000', headers={security.TOKEN_HEADER: security.TOKEN})
    listed = client.get('/api/fl-database/stale-thumbnails')
    assert listed.status_code == 200 and [s['plugin_id'] for s in listed.json()['stale']] == [a]
    assert client.get(f'/api/fl-database/stale-thumbnails?ids={a + 1}').json() == {'stale': []}
    assert client.get('/api/fl-database/stale-thumbnails?ids=x').status_code == 400
    before = fst.with_suffix('.png').read_bytes()
    assert client.get('/api/fl-database/stale-thumbnails').status_code == 200
    assert fst.with_suffix('.png').read_bytes() == before   # listing changes nothing
    done = client.post('/api/fl-database/refresh-thumbnails', json={'plugin_ids': [a]})
    assert done.status_code == 200 and done.json()['updated'] == 1
    assert client.get('/api/fl-database/stale-thumbnails').json() == {'stale': []}


def no_backup_folders(root):
    """Anything named like a backup, anywhere under FL's Plugin database folder."""
    return [p for p in root.rglob('*') if 'backup' in p.name.lower()]


def tree_state(root):
    """Every file (bytes) and folder under FL's Plugin database folder, to compare before and after a run."""
    state = {}
    for p in sorted(root.rglob('*')):
        state[p.relative_to(root).as_posix()] = None if p.is_dir() else p.read_bytes()
    return state


def _three_plugins(conn, root):
    for name in ('Alpha', 'Beta', 'Gamma'):
        host = root / 'plugins' / f'{name}.vst3'
        plugin(conn, host, name=name)
        picture(host, 'green')
        record(root, 'Effects', name, host)


def test_organization_leaves_no_backup_on_success(catalog):
    conn, root, _ = catalog
    _three_plugins(conn, root)
    result = fr.apply(conn, 'vendor')
    assert result['Effects']['applied'] == 3
    assert result['Effects']['backup'] is None and result['Effects']['thumbnail_backup'] is None
    assert all((root / 'Effects' / 'Acme' / f'{n}.fst').is_file() for n in ('Alpha', 'Beta', 'Gamma'))
    assert not no_backup_folders(root)
    assert not any(file_txn.TXN_ROOT.glob('*'))          # the private journal is gone too


def test_organization_forced_failure_in_the_middle_restores_the_whole_tree(catalog, monkeypatch):
    conn, root, _ = catalog
    _three_plugins(conn, root)
    before = tree_state(root)
    real = fr._place_browse_entry
    calls = []

    def fail_on_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise OSError('forced failure in the middle')
        return real(*args, **kwargs)

    monkeypatch.setattr(fr, '_place_browse_entry', fail_on_second)
    with pytest.raises(OSError, match='forced'):
        fr.apply(conn, 'vendor')
    assert len(calls) == 2                               # the first entry WAS filed, then undone
    assert tree_state(root) == before
    assert not no_backup_folders(root)


def test_thumbnail_replacement_forced_failure_restores_the_tree(catalog, monkeypatch):
    conn, root, _ = catalog
    for name, color in (('One', 'red'), ('Two', 'blue'), ('Three', 'yellow')):
        _filed(conn, root, name, color)
    before = tree_state(root)
    real = fr._Pictures.place
    calls = []

    def fail_on_second(self, fst, picture):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError('forced failure in the middle')
        return real(self, fst, picture)

    monkeypatch.setattr(fr._Pictures, 'place', fail_on_second)
    with pytest.raises(RuntimeError, match='forced'):
        fr.fix_all_pictures(conn, 128)
    assert tree_state(root) == before
    assert not no_backup_folders(root)


def test_resize_forced_failure_restores_the_tree(catalog, monkeypatch):
    conn, root, _ = catalog
    fsts = [_filed(conn, root, name, color)[3] for name, color in (('One', 'red'), ('Two', 'blue'))]
    before = tree_state(root)
    real = fr._resize_one
    calls = []

    def fail_on_second(fst, height, pics):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError('forced failure in the middle')
        return real(fst, height, pics)

    monkeypatch.setattr(fr, '_resize_one', fail_on_second)
    with pytest.raises(RuntimeError, match='forced'):
        fr.resize_pictures(conn, [str(f) for f in fsts], 64)
    assert tree_state(root) == before
    assert not no_backup_folders(root)
    monkeypatch.setattr(fr, '_resize_one', real)
    assert fr.resize_pictures(conn, [str(f) for f in fsts], 64)['backup'] is None
    assert not no_backup_folders(root)


def _png_bytes(image):
    import io
    buf = io.BytesIO()
    image.save(buf, 'PNG')
    return buf.getvalue()


def _native_fst(root, name):
    fst = browse(root, 'Effects', name)
    fst.with_suffix('.nfo').write_text(
        f'ps_name={name}\nps_file_filename_0=%FLPath%\Plugins\Fruity\Effects\{name}\{name}_x64.dll\n'
        f'Bitmap={name}.png\n', encoding='utf-8')
    return fst


def test_only_native_plugins_keep_their_original_thumbnail_privately(catalog):
    conn, root, _ = catalog
    native = _native_fst(root, 'Native')
    foreign = Image.new('RGB', (400, 300), 'orange')
    foreign.save(native.with_suffix('.png'))
    original = native.with_suffix('.png').read_bytes()
    pics = fr._Pictures(root, True, True, 128)
    pics.place(native, str(picture(root / 'plugins' / 'Native.vst3', 'teal')))
    assert fr.native_original_path(native).read_bytes() == original     # kept in VEXT's private folder
    assert not no_backup_folders(root)
    assert fr.native_original_path(native).is_relative_to(fr.NATIVE_ORIGINALS_DIR)

    other = browse(root, 'Effects', 'Third party')
    other.with_suffix('.nfo').write_text('ps_file_filename_0=C:\Plugins\Third.vst3\n', encoding='utf-8')
    Image.new('RGB', (40, 30), 'pink').save(other.with_suffix('.png'))
    assert fr.preserve_native_thumbnail(other, other.with_suffix('.png')) is None   # not native: nothing kept


def test_resize_of_a_native_thumbnail_is_derived_from_its_original(catalog):
    conn, root, _ = catalog
    native = _native_fst(root, 'Derived')
    Image.new('RGB', (480, 300), 'navy').save(native.with_suffix('.png'))
    original = native.with_suffix('.png').read_bytes()
    pics = fr._Pictures(root, True, True, 128)
    assert fr._resize_one(native, 128, pics) == 'resized'
    assert fr._resize_one(native, 64, pics) == 'resized'
    assert fr._png_info(native.with_suffix('.png'))[0][1] == 64
    assert fr.native_original_path(native).read_bytes() == original       # never overwritten by the resizes
    # The owner puts their own picture there: a later resize works from that picture, not the original.
    owner = Image.new('RGB', (200, 100), 'purple')
    fr._write_hidden(native.with_suffix('.png'), _png_bytes(owner))   # the thumbnail stays hidden, as FL and VEXT leave it
    assert not fr._still_native_picture(fr.native_original_path(native), native.with_suffix('.png'))
    assert fr._resize_one(native, 128, pics) == 'resized'
    with Image.open(native.with_suffix('.png')) as im:
        assert im.size == (256, 128) and im.convert('RGB').getpixel((5, 5)) == (128, 0, 128)
