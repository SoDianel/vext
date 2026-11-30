"""Picture write paths: set_picture / undo / remove, the replace rules of apply, relocation, no Waves
inheritance in the scan, and the one-time provenance backfill. Every file is a temporary fixture."""
import inspect
import io
import os
import sys
import tempfile
from pathlib import Path

WORK = tempfile.mkdtemp(prefix='vext-picture-writes-tests-')
os.environ['VEXT_ROOT'] = WORK
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from PIL import Image
from app import db, pictures, plugin_host, plugin_locations as loc, scan_service
from app.config import IMAGES_DIR, PROJECT_ROOT

assert Path(PROJECT_ROOT).resolve() == Path(WORK).resolve()

BUNDLE = 'C:\\Waves\\Plug-Ins\\C1.bundle'
V_COMP_STEREO = BUNDLE + '\\C1 comp Stereo'
V_COMP_MONO = BUNDLE + '\\C1 comp Mono'
V_GATE_STEREO = BUNDLE + '\\C1 gate Stereo'


def png(color, size=(80, 60)):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, 'PNG')
    return buf.getvalue()


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / 'db.sqlite'
    db.init_db(path)
    for f in list(Path(IMAGES_DIR).glob('*')) if Path(IMAGES_DIR).is_dir() else []:
        f.unlink()
    with db.connect(path) as conn:
        db.seed_categories(conn)
        yield conn


def add(conn, host_path, name='Plug', fmt='VST3'):
    return conn.execute(
        "INSERT INTO plugins(name, normalized_name, vendor, vendor_source, format, host_path, status, scanned_at, "
        "size_bytes) VALUES(?,?, 'V','manual',?,?,'ok','today',1)", (name, name.lower(), fmt, host_path)).lastrowid


def image_file(host_path):
    return Path(plugin_host.image_path(host_path))


def put_file(host_path, data):
    f = image_file(host_path)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(data)
    return f


def meta(conn, host_path):
    return conn.execute("SELECT source, provenance, copied_from, owner_set, sha1, mtime FROM picture_meta WHERE key=?",
                        (pictures._key(host_path),)).fetchone()


def history_files(host_path):
    folder = pictures.BACKUPS_DIR / pictures._key(host_path)
    return sorted(folder.glob('*.png')) if folder.is_dir() else []


# ---------- set_picture, history, undo, remove ----------

def test_set_picture_backs_up_keeps_newest_five_and_records(catalog):
    conn = catalog
    hp = 'C:\\P\\Plug.vst3'
    add(conn, hp)
    colors = ['red', 'green', 'blue', 'yellow', 'white', 'black', 'purple', 'orange']
    for c in colors:
        pictures.set_picture(conn, hp, png(c), source='capture', owner_set=1, reason='capture')
    assert image_file(hp).read_bytes() == png('orange')
    files = history_files(hp)
    assert len(files) == 5 and len(pictures.picture_history(conn, hp)) == 5
    assert conn.execute("SELECT COUNT(*) FROM picture_history WHERE key=?", (pictures._key(hp),)).fetchone()[0] == 5
    assert {f.read_bytes() for f in files} == {png(c) for c in colors[2:7]}
    # Backups never live under IMAGES_DIR (the watcher scans it).
    assert Path(IMAGES_DIR).resolve() not in files[0].resolve().parents
    row = meta(conn, hp)
    assert row[0] == 'capture' and row[3] == 1 and row[4] == pictures._sha1(png('orange'))
    info = pictures.picture_info(conn, hp)
    assert info['source'] == 'capture' and info['owner_set'] == 1 and info['provenance'] == 'own'
    assert pictures.picture_history(conn, hp)[0]['reason'] == 'capture'


def test_stamp_changes_even_within_the_same_second(catalog):
    conn = catalog
    hp = 'C:\\P\\Stamp.vst3'
    add(conn, hp)
    a = pictures.set_picture(conn, hp, png('red'), source='capture', owner_set=1, reason='capture')['stamp']
    b = pictures.set_picture(conn, hp, png('blue'), source='capture', owner_set=1, reason='capture')['stamp']
    assert b != a and pictures.picture_info(conn, hp)['stamp'] == b


def test_set_picture_variants_are_dropped(catalog):
    conn = catalog
    hp = 'C:\\P\\Variants.vst3'
    add(conn, hp)
    pictures.set_picture(conn, hp, png('red'), source='capture', owner_set=1, reason='capture')
    thumb = pictures.thumb_path(str(image_file(hp)))
    assert os.path.exists(thumb)
    pictures.set_picture(conn, hp, png('blue'), source='capture', owner_set=1, reason='capture')
    assert not os.path.exists(thumb)


def test_failed_atomic_replace_keeps_current_picture_and_cleans_temp(catalog, monkeypatch):
    conn = catalog
    hp = 'C:\\P\\FailedSwap.vst3'
    add(conn, hp)
    pictures.set_picture(conn, hp, png('red'), source='capture', owner_set=1, reason='capture')
    before = pictures.picture_info(conn, hp)
    target = image_file(hp)
    replace = os.replace

    def fail_destination(src, dst):
        if os.fspath(dst) == str(target):
            raise OSError('destination is locked')
        return replace(src, dst)

    monkeypatch.setattr(os, 'replace', fail_destination)
    with pytest.raises(OSError, match='locked'):
        pictures.set_picture(conn, hp, png('blue'), source='auto-capture', owner_set=0, reason='capture')
    assert target.read_bytes() == png('red')
    assert pictures.picture_info(conn, hp) == before
    assert not list(target.parent.glob(target.name + '.*.tmp'))


def test_undo_selected_history_is_limited_to_this_plugin(catalog):
    conn = catalog
    hp, other = 'C:\\P\\SelectedHistory.vst3', 'C:\\P\\OtherHistory.vst3'
    add(conn, hp)
    add(conn, other)
    for color in ('red', 'green', 'blue'):
        pictures.set_picture(conn, hp, png(color), source='capture', owner_set=1, reason='capture')
    pictures.set_picture(conn, other, png('white'), source='capture', owner_set=1, reason='capture')
    pictures.set_picture(conn, other, png('black'), source='capture', owner_set=1, reason='capture')
    oldest = pictures.picture_history(conn, hp)[-1]['id']
    foreign = pictures.picture_history(conn, other)[0]['id']
    with pytest.raises(ValueError):
        pictures.undo_picture(conn, hp, foreign)
    pictures.undo_picture(conn, hp, oldest)
    assert image_file(hp).read_bytes() == png('red')
    assert image_file(other).read_bytes() == png('black')


def test_history_api_serves_backups_and_restores_a_selected_picture(catalog, monkeypatch):
    conn = catalog
    hp = 'C:\\P\\HistoryAPI.vst3'
    pid = add(conn, hp)
    for color in ('red', 'green', 'blue'):
        pictures.set_picture(conn, hp, png(color), source='capture', owner_set=1, reason='capture')
    selected = pictures.picture_history(conn, hp)[-1]['id']
    path = conn.execute('PRAGMA database_list').fetchone()[2]
    conn.commit()
    from fastapi.testclient import TestClient
    from app import security, web

    monkeypatch.setattr(web, 'DB_PATH', path)
    client = TestClient(web.app, base_url='http://127.0.0.1:8000',
                        headers={security.TOKEN_HEADER: security.TOKEN})
    listed = client.get(f'/api/pictures/{pid}/history')
    assert listed.status_code == 200 and len(listed.json()) == 2
    assert client.get(f'/api/pictures/history/{selected}/image').content == png('red')
    thumb = client.get(f'/api/pictures/history/{selected}/image?variant=thumb')
    assert thumb.status_code == 200 and thumb.headers['content-type'] == 'image/jpeg'
    assert client.get('/api/pictures/history/999999/image').status_code == 404
    restored = client.post(f'/api/pictures/{pid}/undo', json={'history_id': selected})
    assert restored.status_code == 200 and image_file(hp).read_bytes() == png('red')


def test_undo_restores_bytes_and_record_and_is_undoable(catalog):
    conn = catalog
    hp = 'C:\\P\\Undo.vst3'
    add(conn, hp)
    pictures.set_picture(conn, hp, png('red'), source='web', owner_set=1, url='https://x.test/a.png',
                         page_url='https://x.test/', reason='apply')
    pictures.set_picture(conn, hp, png('blue'), source='auto-capture', owner_set=0, reason='capture')
    out = pictures.undo_picture(conn, hp)
    assert out['source'] == 'web' and image_file(hp).read_bytes() == png('red')
    info = pictures.picture_info(conn, hp)
    assert (info['source'], info['url'], info['page_url'], info['owner_set']) == ('web', 'https://x.test/a.png',
                                                                                 'https://x.test/', 1)
    hist = pictures.picture_history(conn, hp)
    assert len(hist) == 1 and hist[0]['reason'] == 'undo' and hist[0]['source'] == 'auto-capture'
    pictures.undo_picture(conn, hp)             # undoing is undoable
    assert image_file(hp).read_bytes() == png('blue')
    assert pictures.picture_info(conn, hp)['owner_set'] == 0
    pictures.undo_picture(conn, hp)
    assert image_file(hp).read_bytes() == png('red') and len(pictures.picture_history(conn, hp)) == 1


def test_undo_with_nothing_raises(catalog):
    conn = catalog
    hp = 'C:\\P\\Nothing.vst3'
    add(conn, hp)
    with pytest.raises(ValueError):
        pictures.undo_picture(conn, hp)


def test_remove_backs_up_then_undo_brings_it_back(catalog):
    conn = catalog
    hp = 'C:\\P\\Remove.vst3'
    add(conn, hp)
    pictures.set_picture(conn, hp, png('red'), source='capture', owner_set=1, reason='capture')
    assert pictures.remove_picture(conn, hp, 'delete') is True
    assert not image_file(hp).exists() and meta(conn, hp) is None
    assert len(history_files(hp)) == 1 and pictures.picture_history(conn, hp)[0]['reason'] == 'delete'
    assert pictures.remove_picture(conn, hp, 'delete') is False
    pictures.undo_picture(conn, hp)
    assert image_file(hp).read_bytes() == png('red') and meta(conn, hp)[3] == 1


def test_failed_backup_prevents_replace_and_remove(catalog, monkeypatch):
    conn = catalog
    hp = 'C:\\P\\Fail.vst3'
    add(conn, hp)
    pictures.set_picture(conn, hp, png('red'), source='capture', owner_set=1, reason='capture')

    def boom(*a, **k):
        raise OSError('disk full')
    monkeypatch.setattr(pictures.shutil, 'copyfile', boom)
    with pytest.raises(OSError):
        pictures.set_picture(conn, hp, png('blue'), source='capture', owner_set=1, reason='capture')
    with pytest.raises(OSError):
        pictures.remove_picture(conn, hp, 'delete')
    assert image_file(hp).read_bytes() == png('red')


def test_clearing_backups_in_storage_does_not_break_history(catalog):
    conn = catalog
    hp = 'C:\\P\\Cleared.vst3'
    add(conn, hp)
    pictures.set_picture(conn, hp, png('red'), source='capture', owner_set=1, reason='capture')
    pictures.set_picture(conn, hp, png('blue'), source='capture', owner_set=1, reason='capture')
    from app import storage
    r = storage.clear(['picture-backups'], None)
    assert r['freed'] > 0 and pictures.picture_history(conn, hp) == []
    with pytest.raises(ValueError):
        pictures.undo_picture(conn, hp)
    pictures.set_picture(conn, hp, png('green'), source='capture', owner_set=1, reason='capture')  # dir is recreated
    assert len(history_files(hp)) == 1


def test_adopting_the_file_already_in_place_only_records_it(catalog):
    conn = catalog
    hp = 'C:\\P\\Adopt.vst3'
    add(conn, hp)
    put_file(hp, png('red'))
    pictures.set_picture(conn, hp, str(image_file(hp)), source='auto-capture', owner_set=0, reason='capture')
    assert history_files(hp) == []
    info = pictures.picture_info(conn, hp)
    assert info['source'] == 'auto-capture' and info['owner_set'] == 0


def test_record_source_wrapper_still_matches_the_file(catalog):
    conn = catalog
    hp = 'C:\\P\\Wrapper.vst3'
    add(conn, hp)
    put_file(hp, png('red'))
    pictures.record_source(conn, hp, 'web', 'https://x.test/i.png')
    info = pictures.picture_info(conn, hp)
    assert info['source'] == 'web' and info['url'] == 'https://x.test/i.png' and info['owner_set'] == 1
    put_file(hp, png('blue'))
    os.utime(image_file(hp), (os.path.getmtime(image_file(hp)) + 50,) * 2)    # replaced outside VEXT
    info = pictures.picture_info(conn, hp)
    assert info['source'] == 'capture' and info['owner_set'] == 1


# ---------- apply rules (spec 7.6) and crop ----------

def suggest(conn, pid, color, origin='ai', n=1):
    pictures.SUGGESTIONS_DIR.mkdir(parents=True, exist_ok=True)
    fname = f'{pid}-{n}-{origin}.png'
    (pictures.SUGGESTIONS_DIR / fname).write_bytes(png(color))
    return conn.execute(
        """INSERT INTO picture_suggestions (plugin_id, n, file, image_url, page_url, kind, note, width, height,
                                             bytes, agent, created_at, tier, origin)
           VALUES (?, ?, ?, 'https://x.test/c.png', 'https://x.test/', 'x', '', 80, 60, 10, NULL, 'now',
                   'verified', ?)""", (pid, n, fname, origin)).lastrowid


def test_apply_rules(catalog):
    conn = catalog
    hp = 'C:\\P\\Apply.vst3'
    pid = add(conn, hp)
    # None: sets it, owner's choice.
    pictures.apply_suggestion(conn, suggest(conn, pid, 'red', n=1))
    info = pictures.picture_info(conn, hp)
    assert info['source'] == 'web' and info['owner_set'] == 1 and image_file(hp).read_bytes() == png('red')
    # Owner-chosen: refused without replace, replaced with it (and backed up).
    sid = suggest(conn, pid, 'blue', n=2)
    with pytest.raises(FileExistsError):
        pictures.apply_suggestion(conn, sid)
    assert image_file(hp).read_bytes() == png('red')
    pictures.apply_suggestion(conn, sid, replace=True)
    assert image_file(hp).read_bytes() == png('blue') and len(history_files(hp)) == 1
    # The owner's link replaces, recorded as 'link'.
    pictures.apply_suggestion(conn, suggest(conn, pid, 'green', origin='link', n=3))
    assert pictures.picture_info(conn, hp)['source'] == 'link' and image_file(hp).read_bytes() == png('green')
    # Own automatic picture: replaced freely.
    pictures.set_picture(conn, hp, png('white'), source='auto-capture', owner_set=0, reason='capture')
    pictures.apply_suggestion(conn, suggest(conn, pid, 'black', n=4))
    assert image_file(hp).read_bytes() == png('black') and pictures.picture_info(conn, hp)['owner_set'] == 1
    # Carried over / shared layout: replaced freely.
    for prov in ('bundle', 'layout'):
        pictures.set_picture(conn, hp, png('white'), source='capture', provenance=prov, copied_from='abc',
                             owner_set=0, reason='capture')
        pictures.apply_suggestion(conn, suggest(conn, pid, 'purple', n=5))
        assert image_file(hp).read_bytes() == png('purple')
        assert pictures.picture_info(conn, hp)['provenance'] == 'own'


def test_crop_backs_up_and_keeps_provenance_owner_set(catalog):
    conn = catalog
    hp = 'C:\\P\\Crop.vst3'
    add(conn, hp)
    pictures.set_picture(conn, hp, png('red', (100, 80)), source='web', url='https://x.test/a.png', owner_set=0,
                         provenance='bundle', copied_from='abc', reason='capture')
    out = pictures.crop_picture(conn, hp, (0, 0, 50, 40))
    assert (out['width'], out['height']) == (50, 40)
    info = pictures.picture_info(conn, hp)
    assert (info['source'], info['url'], info['provenance'], info['copied_from'], info['owner_set']) == (
        'web', 'https://x.test/a.png', 'bundle', 'abc', 1)
    assert len(history_files(hp)) == 1 and info['stamp'] == out['stamp']


# ---------- relocation copies the record whole ----------

def test_copy_picture_carries_provenance_columns(catalog):
    conn = catalog
    old, new = 'C:\\P\\Old.vst3', 'C:\\P\\Sub\\New.vst3'
    add(conn, old)
    pictures.set_picture(conn, old, png('red'), source='web', provenance='layout', copied_from='sibling',
                         owner_set=0, url='https://x.test/a.png', reason='capture')
    assert loc.copy_picture(conn, old, new) is True
    info = pictures.picture_info(conn, new)
    assert (info['source'], info['provenance'], info['copied_from'], info['owner_set'], info['url']) == (
        'web', 'layout', 'sibling', 0, 'https://x.test/a.png')
    assert meta(conn, new)[4] == pictures._sha1(png('red'))


# ---------- the scan no longer gives a Waves variant its bundle's picture ----------

def test_scan_does_not_copy_a_bundle_picture_to_variants(catalog):
    conn = catalog
    source = inspect.getsource(scan_service)
    assert 'waves_variants' not in source and 'copy_picture' not in source.replace('plugin_locations.recover', '')
    add(conn, BUNDLE, name='C1', fmt='WAVES')
    put_file(BUNDLE, png('red'))
    pid = add(conn, V_COMP_STEREO, name='C1 comp Stereo', fmt='WAVES')
    rec = dict(db.get_plugin(conn, pid))
    scan_service._store_record(conn, rec, {}, set())
    assert not image_file(V_COMP_STEREO).exists()
    assert not pictures.has_picture(V_COMP_STEREO)


# ---------- P1 provenance backfill ----------

def reset_backfill(conn):
    conn.execute("DELETE FROM settings WHERE key='backfill_picture_provenance'")
    conn.execute("DELETE FROM picture_meta")


def test_backfill_marks_bundle_copies_and_protects_hand_captures(catalog, monkeypatch):
    conn = catalog
    for hp in (BUNDLE, V_COMP_STEREO, V_COMP_MONO, V_GATE_STEREO):
        add(conn, hp, fmt='WAVES')
    put_file(BUNDLE, png('red'))                    # the bundle's old picture
    put_file(V_COMP_STEREO, png('red'))              # a carried-over copy
    put_file(V_COMP_MONO, png('red'))                # a carried-over copy
    put_file(V_GATE_STEREO, png('blue'))             # captured since: different bytes
    web, auto, hand, snap = 'C:\\P\\Web.vst3', 'C:\\P\\Auto.vst3', 'C:\\P\\Hand.vst3', 'C:\\P\\Snap.vst3'
    for hp in (web, auto, hand, snap):
        add(conn, hp)
    for hp in (web, auto, hand):
        put_file(hp, png('green'))
    put_file(snap, png('white'))
    reset_backfill(conn)
    pictures.record_source(conn, web, 'web', 'https://x.test/a.png', owner_set=0)
    pictures.record_source(conn, snap, 'vst3-snapshot', owner_set=1)
    monkeypatch.setattr(plugin_host, '_picture_results', lambda: {auto.lower(): {'ok': True}})
    counts = db.backfill_picture_provenance(conn)
    for hp in (V_COMP_STEREO, V_COMP_MONO):
        row = meta(conn, hp)
        assert row[1] == 'bundle' and row[2] == pictures._key(BUNDLE) and row[3] == 0
        assert pictures.picture_info(conn, hp)['provenance'] == 'bundle'   # mtime matches the file
    row = meta(conn, V_GATE_STEREO)
    assert row[1] == 'own' and row[0] == 'capture' and row[3] == 1         # no record, not a bundle copy
    assert meta(conn, BUNDLE)[1] == 'own'                                   # the bundle's own row is not a variant
    assert meta(conn, web)[0] == 'web' and meta(conn, web)[3] == 1         # applied by the owner
    assert meta(conn, auto)[0] == 'auto-capture' and meta(conn, auto)[3] == 0
    assert meta(conn, hand)[0] == 'capture' and meta(conn, hand)[3] == 1   # protected
    assert meta(conn, snap)[0] == 'vst3-snapshot' and meta(conn, snap)[3] == 0
    for hp in (web, auto, hand, snap, V_GATE_STEREO):
        assert pictures.picture_info(conn, hp)['source'] == meta(conn, hp)[0]
    assert counts['bundle'] == 2
    # Idempotent: the settings key stops a second run (an owner change survives it).
    conn.execute("UPDATE picture_meta SET owner_set=0 WHERE key=?", (pictures._key(hand),))
    assert db.backfill_picture_provenance(conn) == {'bundle': 0, 'auto': 0, 'owner': 0}
    assert meta(conn, hand)[3] == 0


def test_backfill_without_the_bundle_picture_uses_identical_bytes_across_layout_bases(catalog):
    conn = catalog
    other = BUNDLE.replace('C1', 'Q10')
    mono_a, stereo_a, stereo_b, lone = (BUNDLE + '\\C1 comp Mono', BUNDLE + '\\C1 comp Stereo',
                                       BUNDLE + '\\C1 gate Stereo', other + '\\Q10 Stereo')
    for hp in (mono_a, stereo_a, stereo_b, lone):
        add(conn, hp, fmt='WAVES')
    put_file(mono_a, png('red'))
    put_file(stereo_a, png('red'))        # same layout base as mono_a, bytes shared
    put_file(stereo_b, png('red'))        # other base, same bytes: the bundle picture was copied
    put_file(lone, png('red'))            # another bundle: nothing to compare with
    reset_backfill(conn)
    db.backfill_picture_provenance(conn)
    for hp in (mono_a, stereo_a, stereo_b):
        row = meta(conn, hp)
        assert row[1] == 'bundle' and row[2] == pictures._key(BUNDLE) and row[3] == 0
    assert meta(conn, lone)[1] == 'own' and meta(conn, lone)[3] == 1


def test_backfill_leaves_mono_stereo_siblings_of_one_plugin_alone(catalog):
    conn = catalog
    a, b = BUNDLE + '\\C1 comp Mono', BUNDLE + '\\C1 comp Stereo'
    for hp in (a, b):
        add(conn, hp, fmt='WAVES')
        put_file(hp, png('red'))
    reset_backfill(conn)
    db.backfill_picture_provenance(conn)
    assert meta(conn, a)[1] == 'own' and meta(conn, b)[1] == 'own'
