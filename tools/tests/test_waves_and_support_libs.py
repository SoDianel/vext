"""Waves shell plugins map to their bundle in FL's records; AAX names; support DLLs. Fixtures only."""
import os
import sys
import tempfile
from pathlib import Path

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-waves-tests-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from app import fl_records, metadata, scanner
from app.hosting import waves

V13 = ['C1', 'C4', 'L1', 'LinEQ', 'PAZ', 'PS22', 'Q10', 'IR-L', 'PuigChild', 'PuigTec', 'OKDriver', 'WavesTune LT', 'WavesTune']


@pytest.mark.parametrize('shell_name, bundle', [
    ('C1 comp Mono', 'C1'), ('C1 gate Stereo', 'C1'), ('C1 comp-sc Stereo', 'C1'),
    ('C4 Mono', 'C4'), ('L1+ Ultramaximizer Stereo', 'L1'), ('LinEQ Lowband Mono', 'LinEQ'),
    ('Q1 Mono', 'Q10'), ('Q8 Stereo', 'Q10'), ('Q10 Stereo', 'Q10'),
    ('PAZ- Frequency Stereo', 'PAZ'), ('PS22 XSplit Mono/Stereo', 'PS22'), ('IR-L efficient Stereo', 'IR-L'),
    ('PuigChild 660 Mono', 'PuigChild'), ('PuigTec MEQ5 Stereo', 'PuigTec'), ('OneKnob Driver Mono', 'OKDriver'),
    ('Waves Tune LT Stereo', 'WavesTune LT'),
])
def test_shell_plugin_belongs_to_its_bundle(shell_name, bundle):
    assert waves.owner(V13, shell_name) == bundle


def test_plugin_no_installed_bundle_owns_is_unowned():
    assert waves.owner(V13, 'Renaissance Reverb Stereo') is None


def test_shell_version_reads_the_shell_file_name_only():
    assert waves.shell_version(r'C:\Program Files\Common Files\VST3\Waves\WaveShell1-VST3 13.0_x64.vst3') == '13'
    assert waves.shell_version(r'C:\Program Files\VstPlugins\WaveShell1-VST 17.1_x64.dll') == '17'
    assert waves.shell_version(r'C:\Program Files\Common Files\VST3\Wavesfactory\Flash.vst3') is None


def record(name, filename):
    return {'name': name, 'filename': filename, 'binary_key': filename.casefold(), 'section': 'Effects'}


def test_fl_waves_records_match_the_bundle_of_their_shell_version():
    c1_13, c1_17 = {'id': 1}, {'id': 2}
    index = {'waves': {'13': {'names': {}, 'bundles': {'C1': c1_13}},
                       '17': {'names': {}, 'bundles': {'C1': c1_17}}}}
    shell13 = r'C:\Program Files\Common Files\VST3\Waves\WaveShell1-VST3 13.0_x64.vst3'
    shell17 = r'C:\Program Files\Common Files\VST3\Waves\WaveShell1-VST3 17.1_x64.vst3'
    assert fl_records.match(None, record('C1 comp Mono', shell13), index) is c1_13
    assert fl_records.match(None, record('C1 gate Stereo', shell17), index) is c1_17
    assert fl_records.match(None, record('AudioTrack Mono', shell13), index) is None


def test_browse_entry_resolves_to_the_record_named_like_it():
    class Nfo:
        def __init__(self, stem): self.stem = stem
    hits = [{'nfo': Nfo('AudioTrack Mono')}, {'nfo': Nfo('C1 comp Mono')}]
    assert fl_records._own_record(hits, Path('C1 comp Mono.fst')) == [hits[1]]
    assert fl_records._own_record(hits, Path('Other.fst')) == hits


def test_avid_aax_plugins_are_named_by_their_file_not_by_pro_tools():
    assert scanner._clean_name('Pro Tools', 'ChannelStrip') == 'ChannelStrip'
    assert scanner._clean_name('Pro Tools', 'DownMixer') == 'DownMixer'
    assert scanner._clean_name('Splice', 'Splice') == 'Splice'


def test_dll_without_a_vst2_entry_point_is_a_support_library():
    kernel32 = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'kernel32.dll'
    assert metadata.lacks_vst2_entry(kernel32) is True


def test_unreadable_or_missing_files_are_left_to_the_host(tmp_path):
    junk = tmp_path / 'not-a-pe.dll'
    junk.write_bytes(b'junk')
    assert metadata.lacks_vst2_entry(junk) is False
    assert metadata.lacks_vst2_entry(tmp_path / 'missing.dll') is False


def test_dll_with_vstpluginmain_is_kept(tmp_path, monkeypatch):
    class Sym:
        def __init__(self, name): self.name = name

    class Export:
        symbols = [Sym(b'PluginHookCallback'), Sym(b'VSTPluginMain'), Sym(b'main')]

    class FakePE:
        DIRECTORY_ENTRY_EXPORT = Export()
        def __init__(self, *a, **k): pass
        def parse_data_directories(self, **k): pass
        def close(self): pass

    dll = tmp_path / 'plugin.dll'
    dll.write_bytes(b'x')
    monkeypatch.setattr(metadata.pefile, 'PE', FakePE)
    metadata._lacks_vst2_entry.cache_clear()
    assert metadata.lacks_vst2_entry(dll) is False
    FakePE.DIRECTORY_ENTRY_EXPORT.symbols = [Sym(b'PluginCoreCallback')]
    metadata._lacks_vst2_entry.cache_clear()
    assert metadata.lacks_vst2_entry(dll) is True


def test_fl_waves_record_matches_the_row_of_the_same_shell_plugin_name():
    mono, stereo = {'id': 1, 'name': 'C1 comp Mono'}, {'id': 2, 'name': 'C1 comp Stereo'}
    ms = {'id': 3, 'name': 'PS22 Split Mono/Stereo'}
    index = {'waves': {'13': {'names': {fl_records._waves_key(r['name']): r for r in (mono, stereo, ms)},
                              'bundles': {}}}}
    shell = r'C:\Program Files\Common Files\VST3\Waves\WaveShell1-VST3 13.0_x64.vst3'
    assert fl_records.match(None, record('C1 comp Stereo', shell), index) is stereo
    assert fl_records.match(None, record('C1 comp Mono', shell), index) is mono
    assert fl_records.match(None, record('PS22 Split Mono-Stereo', shell), index) is ms   # FL writes "/" as "-"
    assert fl_records.match(None, record('C1 gate Mono', shell), index) is None


def test_variant_rows_keep_their_bundle_and_get_unique_paths():
    bundle = r'C:\Program Files (x86)\Waves\Plug-Ins V13\C1.bundle'
    recs = [{'name': 'C1', 'normalized_name': 'c1', 'host_path': bundle, 'size_bytes': 100},
            {'name': 'Q10', 'normalized_name': 'q10', 'host_path': bundle.replace('C1', 'Q10'), 'size_bytes': 50},
            {'name': 'Gone', 'normalized_name': 'gone', 'host_path': bundle.replace('C1', 'Gone'), 'size_bytes': 7}]
    shell = r'C:\Program Files (x86)\Waves\WaveShells V13\WaveShell1-VST3 13.0_x64.vst3'
    waves_find = waves.find_shell
    waves.find_shell = lambda path: (shell, 'VST3')
    try:
        out = waves.expand_records(recs, lambda s: ['C1 comp Mono', 'C1 comp Stereo', 'Q1 Mono', 'PS22 Split Mono/Stereo'])
    finally:
        waves.find_shell = waves_find
    by_name = {r['name']: r for r in out}
    assert set(by_name) == {'C1 comp Mono', 'C1 comp Stereo', 'Q1 Mono', 'Gone'}   # PS22: no bundle owns it; Gone: stays a bundle row
    assert by_name['C1 comp Mono']['host_path'] == bundle + '\\C1 comp Mono'
    assert by_name['Q1 Mono']['host_path'].endswith(r'Q10.bundle\Q1 Mono')
    assert by_name['Gone']['host_path'].endswith('Gone.bundle')
    assert by_name['C1 comp Mono']['normalized_name'] == 'c1compmono'
    assert (by_name['C1 comp Mono']['size_bytes'], by_name['C1 comp Stereo']['size_bytes']) == (100, 100)   # each shows its bundle's size
    assert len({r['host_path'].lower() for r in out}) == len(out)


def test_a_shell_not_listed_yet_leaves_the_bundles_as_they_are():
    bundle = r'C:\Program Files (x86)\Waves\Plug-Ins V13\C1.bundle'
    recs = [{'name': 'C1', 'normalized_name': 'c1', 'host_path': bundle, 'size_bytes': 1}]
    assert waves.expand_records(recs, lambda shell: None) == recs


def test_a_shell_plugin_opens_by_its_own_name_and_exists_through_its_bundle():
    path = waves.variant_path(r'C:\Program Files (x86)\Waves\Plug-Ins V13\C1.bundle', 'C1 comp Mono')
    assert waves.plugin_name(path) == 'C1 comp Mono' and waves.bundle_name(path) == 'C1'
    assert waves.bundle_path(path).endswith('C1.bundle') and waves.bundle_version(path) == '13'
    assert waves.pick('C1 comp Mono', ['C1 comp Stereo', 'C1 comp Mono']) == 'C1 comp Mono'
    assert waves.pick('C1', ['C1 comp Stereo', 'C1 comp Mono']) == 'C1 comp Stereo'   # a bundle still takes Stereo first
    assert waves.split_variant(waves.variant_path(r'C:\W\Plug-Ins V13\PS22.bundle', 'PS22 Split Mono/Stereo'))[1] == 'PS22 Split Mono/Stereo'


def test_watcher_sees_a_waves_plugin_through_its_bundle(tmp_path):
    from app import db, plugin_watch
    path = str(tmp_path / 'db.sqlite')
    db.init_db(path)
    bundle = r'C:\Program Files (x86)\Waves\Plug-Ins V13\C1.bundle'
    with db.connect(path) as conn:
        conn.execute("INSERT INTO plugins(name, normalized_name, vendor, vendor_source, format, host_path, status, scanned_at, size_bytes) "
                     "VALUES('C1 comp Mono','c1compmono','Waves Audio','default','WAVES',?,'ok','today',0)",
                     (waves.variant_path(bundle, 'C1 comp Mono'),))
        known, _ignored, _quarantined = plugin_watch._catalog_paths(conn)
    # the folder listing holds the bundle, so it must not look like an uncataloged install
    assert bundle.lower() in known
    assert not plugin_watch.needs_scan({}, {r'c:\program files (x86)\waves\plug-ins v13': {bundle.lower(): 1}},
                                       known, set(), set())


def test_a_waves_plugin_is_never_proposed_for_quarantine():
    from app import dedup
    rows = [{'id': 1, 'name': 'C1 comp Mono', 'normalized_name': 'c1compmono', 'vendor': 'Waves Audio', 'format': 'WAVES', 'bitness': None,
             'link_group': None, 'host_path': waves.variant_path(r'C:\W\Plug-Ins V13\C1.bundle', 'C1 comp Mono')},
            {'id': 2, 'name': 'C1 comp Mono', 'normalized_name': 'c1compmono', 'vendor': 'Waves Audio', 'format': 'WAVES', 'bitness': None,
             'link_group': None, 'host_path': waves.variant_path(r'C:\W\Plug-Ins V17\C1.bundle', 'C1 comp Mono')}]
    assert dedup.superseded_candidates(rows) == []


def test_opening_a_waves_plugin_asks_the_shell_for_that_plugin(monkeypatch, tmp_path):
    from app import plugin_host
    shell = r'C:\W\WaveShells V13\WaveShell1-VST3 13.0_x64.vst3'
    monkeypatch.setenv('CommonProgramFiles', str(tmp_path / 'Common'))   # no real Common VST3 shell may be listed
    monkeypatch.setattr(plugin_host.waves, 'find_shell', lambda path: (shell, 'VST3'))
    path, args = plugin_host.launch_target(waves.variant_path(r'C:\W\Plug-Ins V13\C1.bundle', 'C1 comp Mono'), 'WAVES')
    assert path == shell and args[args.index('--waves') + 1] == 'C1 comp Mono'
    _, args = plugin_host.launch_target(r'C:\W\Plug-Ins V13\C1.bundle', 'WAVES')   # an unlisted bundle: by its name
    assert args[args.index('--waves') + 1] == 'C1'


# ---------- keeping the Waves plugins current by itself (app/waves_watch.py) ----------

@pytest.fixture
def waves_install(tmp_path, monkeypatch):
    """A fake Waves install: a Plug-Ins folder with bundles, a shell, and a license file."""
    base = tmp_path / 'Waves'
    root = base / 'Plug-Ins V13'
    (root / 'C1.bundle').mkdir(parents=True)
    (base / 'WaveShells V13').mkdir()
    shell = base / 'WaveShells V13' / 'WaveShell1-VST3 13.0_x64.vst3'
    shell.write_bytes(b'shell')
    licenses = tmp_path / 'ProgramData' / 'Waves Audio' / 'Licenses'
    licenses.mkdir(parents=True)
    (licenses / 'a.wle').write_bytes(b'license one')
    monkeypatch.setenv('ProgramData', str(tmp_path / 'ProgramData'))
    monkeypatch.setenv('CommonProgramFiles', str(tmp_path / 'Common'))   # the machine's own Common VST3 copies stay out
    return root, shell, licenses / 'a.wle'


def test_signature_changes_with_a_license_an_install_or_a_shell_update(waves_install):
    root, shell, lic = waves_install
    first = waves.signature([str(root)])
    assert first and waves.signature([str(root)]) == first            # stable while nothing changes
    lic.write_bytes(b'license one and another')                       # a plugin was licensed
    second = waves.signature([str(root)])
    assert second != first
    (root / 'Q10.bundle').mkdir()                                     # a plugin was installed
    third = waves.signature([str(root)])
    assert third != second
    shell.write_bytes(b'a newer shell')                               # Waves Central updated the shell
    assert waves.signature([str(root)]) not in (first, second, third)
    assert waves.signature([str(root.parent / 'Plug-Ins V99')]) == ''  # no Waves here: nothing to watch


def test_a_license_change_lists_the_shell_again_and_asks_for_a_scan_only_if_the_plugins_differ(waves_install, monkeypatch):
    from app import waves_watch
    root, shell, lic = waves_install
    listed = {'before': ['C1 comp Mono'], 'after': ['C1 comp Mono', 'C1 comp Stereo']}
    calls = []
    monkeypatch.setattr(waves, 'cached_shell_names', lambda s: listed['before'])
    monkeypatch.setattr(waves_watch.plugin_host, 'list_shell_names',
                        lambda s, refresh=False: calls.append((s, refresh)) or listed['after'])
    stored = waves.signature([str(root)])
    assert waves_watch.check([str(root)], stored) is None             # nothing changed: nothing listed
    assert calls == []
    lic.write_bytes(b'license one and another')
    sig, changed = waves_watch.check([str(root)], stored)
    assert calls == [(str(shell), True)] and changed and sig == waves.signature([str(root)])
    listed['before'] = listed['after']                                 # same plugins offered again: no scan needed
    assert waves_watch.check([str(root)], stored)[1] is False


def test_a_shell_that_cannot_be_listed_is_not_remembered_as_checked(waves_install, monkeypatch):
    from app import waves_watch
    root, shell, lic = waves_install
    monkeypatch.setattr(waves, 'cached_shell_names', lambda s: ['C1 comp Mono'])
    monkeypatch.setattr(waves_watch.plugin_host, 'list_shell_names', lambda s, refresh=False: None)
    lic.write_bytes(b'changed')
    assert waves_watch.check([str(root)], 'old') is None             # tried again later, scan not asked for


# ---------- sizes: every Waves plugin shows its bundle's size, totals count a bundle once ----------

def test_every_waves_plugin_carries_its_bundles_size_and_totals_count_it_once():
    from app import db
    bundle = r'C:\W\Plug-Ins V13\C1.bundle'
    shell = r'C:\W\WaveShells V13\WaveShell1-VST3 13.0_x64.vst3'
    waves_find = waves.find_shell
    waves.find_shell = lambda path: (shell, 'VST3')
    try:
        out = waves.expand_records([{'name': 'C1', 'normalized_name': 'c1', 'host_path': bundle, 'size_bytes': 30}],
                                   lambda s: ['C1 comp Mono', 'C1 comp Stereo', 'C1 gate Mono'])
    finally:
        waves.find_shell = waves_find
    assert [r['size_bytes'] for r in out] == [30, 30, 30]
    rows = [{**r, 'format': 'WAVES'} for r in out] + [{'host_path': r'C:\x\A.vst3', 'format': 'VST3', 'size_bytes': 5}]
    assert db.unique_size(rows) == 35                                    # the bundle once, plus the plugin
    shared = db.size_shared_counts(rows)
    assert shared[db.disk_key(rows[0])] == 3 and shared[db.disk_key(rows[3])] == 1


def test_sizes_of_existing_waves_rows_are_filled_in_once(tmp_path):
    from app import db
    path = str(tmp_path / 'db.sqlite')
    db.init_db(path)
    bundle = r'C:\W\Plug-Ins V13\C1.bundle'
    with db.connect(path) as conn:
        for n, size in (('C1 comp Mono', 30), ('C1 comp Stereo', 0), ('C1 gate Mono', 0)):
            conn.execute("INSERT INTO plugins(name, normalized_name, vendor, vendor_source, format, host_path, status, scanned_at, size_bytes) "
                         "VALUES(?,?, 'Waves Audio','default','WAVES',?,'ok','today',?)",
                         (n, n.lower(), waves.variant_path(bundle, n), size))
        conn.execute("DELETE FROM settings WHERE key='backfill_waves_size'")
        assert db.backfill_waves_sizes(conn) == 2
        assert [r[0] for r in conn.execute("SELECT size_bytes FROM plugins ORDER BY id")] == [30, 30, 30]
        assert db.backfill_waves_sizes(conn) == 0                         # once


# ---------- plugin_type_basis and the analysis passes (scan_service.analyze) ----------

def _plugin(conn, name, fmt, path, ptype, basis, categories=None, source='scan'):
    return conn.execute(
        "INSERT INTO plugins(name, normalized_name, vendor, vendor_source, format, host_path, plugin_type, plugin_type_source, "
        "plugin_type_basis, categories, status, scanned_at, size_bytes) VALUES(?,?, 'V','moduleinfo',?,?,?,?,?,?,'ok','today',1)",
        (name, name.lower(), fmt, path, ptype, source, basis, categories)).lastrowid


def test_sure_categories_replace_a_type_that_only_came_from_the_folder(tmp_path):
    from app import db, scan_service
    path = str(tmp_path / 'db.sqlite')
    db.init_db(path)
    with db.connect(path) as conn:
        db.seed_categories(conn)
        synth = _plugin(conn, 'Waves Synth', 'WAVES', r'C:\W\Plug-Ins V13\S.bundle\Waves Synth', 'effect', 'root_default')
        guessed = _plugin(conn, 'Bass Rider', 'WAVES', r'C:\W\Plug-Ins V13\B.bundle\Bass Rider', 'effect', 'root_default')
        manual = _plugin(conn, 'Mine', 'VST3', r'C:\x\Mine.vst3', 'effect', 'manual', source='manual')
        db.set_plugin_categories(conn, synth, ['instrument'], source='curated')
        db.set_plugin_categories(conn, guessed, ['instrument'], source='heuristic')   # a guess: never overrides
        db.set_plugin_categories(conn, manual, ['instrument'], source='moduleinfo')
        scan_service.analyze(conn)
        types = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, plugin_type, plugin_type_basis FROM plugins")}
    assert types[synth] == ('synth', 'categories')
    assert types[guessed] == ('effect', 'root_default')
    assert types[manual] == ('effect', 'manual')


def test_reanalyze_forgets_what_the_passes_guessed_and_leaves_the_owner_alone(tmp_path):
    from app import db, scan_service
    path = str(tmp_path / 'db.sqlite')
    db.init_db(path)
    with db.connect(path) as conn:
        db.seed_categories(conn)
        pid = _plugin(conn, 'Some Delay', 'VST3', r'C:\x\Some Delay.vst3', 'effect', 'categories')
        mine = _plugin(conn, 'Owner Typed', 'VST3', r'C:\x\Owner.vst3', 'synth', 'manual', source='manual')
        db.set_plugin_categories(conn, pid, ['delay'], source='heuristic')
        db.set_plugin_categories(conn, mine, ['reverb'], source='manual')
        other = _plugin(conn, 'Untouched', 'VST3', r'C:\x\Untouched.vst3', 'effect', 'categories')
        db.set_plugin_categories(conn, other, ['eq'], source='heuristic')
        conn.execute("UPDATE plugins SET vendor_note='old note', vendor=NULL WHERE id=?", (pid,))
        scan_service.analyze(conn, [pid, mine], refresh=True)
        assert conn.execute("SELECT vendor_note FROM plugins WHERE id=?", (pid,)).fetchone()[0] is None
        # the manual categories and type of `mine` survive; `other` was outside the ids, so untouched
        assert [r[0] for r in conn.execute("SELECT source FROM plugin_categories WHERE plugin_id=?", (mine,))] == ['manual']
        assert conn.execute("SELECT plugin_type FROM plugins WHERE id=?", (mine,)).fetchone()[0] == 'synth'
        assert [r[0] for r in conn.execute("SELECT source FROM plugin_categories WHERE plugin_id=?", (other,))] == ['heuristic']
        # the delay's guessed category came back from the heuristic, and its type was derived again
        assert [r[0] for r in conn.execute("SELECT source FROM plugin_categories WHERE plugin_id=?", (pid,))] == ['heuristic']
        assert tuple(conn.execute("SELECT plugin_type, plugin_type_basis FROM plugins WHERE id=?", (pid,)).fetchone()) == ('effect', 'categories')


def test_type_basis_of_existing_plugins_is_filled_in_once(tmp_path):
    from app import db
    path = str(tmp_path / 'db.sqlite')
    db.init_db(path)
    with db.connect(path) as conn:
        a = _plugin(conn, 'A', 'VST3', r'C:\x\A.vst3', 'effect', None, categories='Fx|Delay')
        b = _plugin(conn, 'B', 'VST3', r'C:\x\B.vst3', 'synth', None, source='manual')
        c = _plugin(conn, 'C', 'FL-NATIVE', r'C:\x\C', 'effect', None)
        d = _plugin(conn, 'D', 'VST3', r'C:\x\D.vst3', 'unknown', None)
        conn.execute("DELETE FROM settings WHERE key='backfill_type_basis'")
        assert db.backfill_type_basis(conn) == 3
        got = {r[0]: r[1] for r in conn.execute("SELECT id, plugin_type_basis FROM plugins")}
        assert got == {a: 'moduleinfo', b: 'manual', c: 'fl_folder', d: None}
        assert db.backfill_type_basis(conn) == 0
