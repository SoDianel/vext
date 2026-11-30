"""Which WaveShell a Waves plugin opens through: the shell that offers it, not always the newest.

Fake install in tmp_path: a Plug-Ins V17 folder with bundles, a WaveShells V17 folder with a 17.1 and a
17.8 shell, and a Common VST3 folder. The shells' plugin lists are stubs (names_of), never a real load.
"""
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-waves-shell-tests-')   # never the live DB or status files
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest

from app import host_worker as hw
from app import plugin_host as ph
from app.hosting import deps, waves
from app.scanner import normalize_name

NEWEST = 'WaveShell1-VST3 17.8_x64.vst3'
OLDER = 'WaveShell1-VST3 17.1_x64.vst3'
NAMES = {
    NEWEST: ['Rogue Pre Focus Mono', 'Rogue Pre Focus Stereo'],
    OLDER: ['AudioTrack', 'VComp Stereo', 'VEQ3 Stereo'],
}


@pytest.fixture
def install(tmp_path, monkeypatch):
    base = tmp_path / 'Waves'
    bundles = base / 'Plug-Ins V17'
    (bundles / 'AudioTrack.bundle').mkdir(parents=True)
    (bundles / 'Rogue Pre Focus.bundle').mkdir()
    shells = base / 'WaveShells V17'
    shells.mkdir()
    common = tmp_path / 'Common' / 'VST3'
    common.mkdir(parents=True)
    monkeypatch.setenv('CommonProgramFiles', str(tmp_path / 'Common'))
    for name in NAMES:
        (shells / name).write_bytes(b'shell ' + name.encode())
    return SimpleNamespace(bundles=bundles, shells=shells, common=common)


def bundle(install, name):
    return str(install.bundles / f'{name}.bundle')


def shell_path(install, name):
    return str(install.shells / name)


def names_stub(fail=(), table=None):
    """names_of: the plugin list of a shell file (by file name); `fail` shells raise."""
    table = NAMES if table is None else table

    def names_of(shell):
        key = os.path.basename(shell)
        if key in fail:
            raise RuntimeError('shell does not load')
        return list(table.get(key, []))
    return names_of


def test_candidates_are_every_shell_newest_first(install):
    found = waves.candidate_shells(bundle(install, 'AudioTrack'))
    assert [os.path.basename(p) for p, _ in found] == [NEWEST, OLDER]
    assert {fmt for _, fmt in found} == {'VST3'}
    assert waves.find_shell(bundle(install, 'AudioTrack')) == found[0]   # find_shell keeps answering the newest


def test_find_shell_for_picks_the_shell_that_offers_the_plugin(install):
    assert waves.find_shell_for(bundle(install, 'AudioTrack'), names_stub()) == (shell_path(install, OLDER), 'VST3')
    rogue = waves.variant_path(bundle(install, 'Rogue Pre Focus'), 'Rogue Pre Focus Mono')
    assert waves.find_shell_for(rogue, names_stub()) == (shell_path(install, NEWEST), 'VST3')


def test_find_shell_for_falls_back_to_the_newest_when_no_shell_offers_it(install):
    newest = (shell_path(install, NEWEST), 'VST3')
    assert waves.find_shell_for(bundle(install, 'Vx'), names_stub()) == newest
    assert waves.find_shell_for(bundle(install, 'AudioTrack'), names_stub(table={})) == newest


def test_a_shell_that_fails_to_list_is_skipped(install):
    older = (shell_path(install, OLDER), 'VST3')
    assert waves.find_shell_for(bundle(install, 'AudioTrack'), names_stub(fail=(NEWEST,))) == older
    newest = (shell_path(install, NEWEST), 'VST3')
    assert waves.find_shell_for(bundle(install, 'Vx'), names_stub(fail=(NEWEST, OLDER))) == newest


def test_a_copy_in_common_vst3_with_the_same_name_and_size_counts_once(install):
    (install.common / NEWEST).write_bytes((install.shells / NEWEST).read_bytes())   # identical copy
    found = [p for p, _ in waves.candidate_shells(bundle(install, 'AudioTrack'))]
    assert found == [shell_path(install, NEWEST), shell_path(install, OLDER)]   # the WaveShells copy wins


def test_a_different_copy_in_common_vst3_is_another_shell(install):
    (install.common / OLDER).write_bytes(b'another build of 17.1, a longer file than the shell')
    found = [os.path.basename(p) for p, _ in waves.candidate_shells(bundle(install, 'AudioTrack'))]
    assert found == [NEWEST, OLDER, OLDER]


def test_expand_records_takes_each_bundle_from_the_shell_that_offers_it(install):
    recs = [{'name': 'AudioTrack', 'normalized_name': normalize_name('AudioTrack'),
             'host_path': bundle(install, 'AudioTrack'), 'size_bytes': 10},
            {'name': 'Rogue Pre Focus', 'normalized_name': normalize_name('Rogue Pre Focus'),
             'host_path': bundle(install, 'Rogue Pre Focus'), 'size_bytes': 20}]
    out = waves.expand_records(recs, names_stub())
    assert {r['name'] for r in out} == {'AudioTrack', 'Rogue Pre Focus Mono', 'Rogue Pre Focus Stereo'}
    assert {r['size_bytes'] for r in out} == {10, 20}


def test_launch_opens_the_shell_that_offers_the_plugin_and_names_the_others(install, monkeypatch):
    older, newest = shell_path(install, OLDER), shell_path(install, NEWEST)
    monkeypatch.setattr(ph, 'list_shell_names', lambda shell, refresh=False: names_stub()(shell))
    path, args = ph.launch_target(bundle(install, 'AudioTrack'), 'WAVES')
    assert path == older
    assert args[args.index('--waves') + 1] == 'AudioTrack'
    assert args[args.index('--waves-shells') + 1] == newest
    path, args = ph.launch_target(bundle(install, 'Rogue Pre Focus'), 'WAVES')
    assert path == newest and args[args.index('--waves-shells') + 1] == older


def test_a_shell_file_that_is_missing_is_never_listed(install, monkeypatch):
    calls = []
    monkeypatch.setattr(ph, 'list_shell_names', lambda shell, refresh=False: calls.append(shell))
    assert ph._choice_names(str(install.shells / 'gone.vst3')) is None
    assert calls == []


def test_the_plugin_host_issue_lists_what_was_checked(install):
    cache = {}
    for name, names in NAMES.items():
        path = install.shells / name
        st = path.stat()
        cache[f'{str(path).lower()}|{st.st_size}|{int(st.st_mtime)}'] = names
    issue = ph._waves_host_issue(bundle(install, 'Vx'), cache)
    assert issue['code'] == 'not_licensed'
    assert 'checked WaveShell1-VST3 17.8 (lists 2 plugins), WaveShell1-VST3 17.1 (lists 3 plugins)' in issue['reason']
    assert ph._waves_host_issue(bundle(install, 'AudioTrack'), cache) is None   # offered by the older shell
    unlisted = {k: v for k, v in cache.items() if '17.1' not in k}
    assert ph._waves_host_issue(bundle(install, 'Vx'), unlisted) is None       # a shell not listed yet: no claim


# ---------- the worker: the shell a row opens through, then the other shells of its version ----------

@pytest.fixture
def worker(install, monkeypatch):
    state = SimpleNamespace(listed=[], fail=set())
    monkeypatch.setattr(deps, 'vst3_binary', lambda p: p)
    monkeypatch.setattr(hw, '_add_dll_dirs', lambda path: None)

    def shell_names(binary, cache):
        key = os.path.basename(binary)
        state.listed.append(key)
        if key in state.fail:
            raise OSError('cannot load the shell')
        return list(NAMES.get(key, []))
    monkeypatch.setattr(hw, '_shell_names', shell_names)
    state.newest, state.older = shell_path(install, NEWEST), shell_path(install, OLDER)
    return state


def opts(**kw):
    return {'waves': 'AudioTrack', 'cache': 'C:/cache', 'waves-shells': None, **kw}


def test_worker_uses_the_given_shell_when_it_offers_the_plugin(worker):
    shell, binary, name = hw._waves_pick(worker.older, worker.older, opts(**{'waves-shells': worker.newest}))
    assert (shell, binary, name) == (worker.older, worker.older, 'AudioTrack')
    assert worker.listed == [OLDER]


def test_worker_tries_the_other_shells_when_the_given_one_lacks_the_plugin(worker):
    shell, binary, name = hw._waves_pick(worker.newest, worker.newest, opts(**{'waves-shells': worker.older}))
    assert (shell, binary, name) == (worker.older, worker.older, 'AudioTrack')
    assert worker.listed == [NEWEST, OLDER]


def test_worker_not_licensed_names_every_shell_checked(worker):
    with pytest.raises(hw.LoadError) as caught:
        hw._waves_pick(worker.newest, worker.newest, opts(waves='Gone', **{'waves-shells': worker.older}))
    msg = str(caught.value)
    assert caught.value.code == 'not_licensed' and "doesn't offer 'Gone'" in msg
    assert 'WaveShell1-VST3 17.8 (lists 2 plugins)' in msg and 'WaveShell1-VST3 17.1 (lists 3 plugins)' in msg


def test_worker_skips_an_alternate_that_cannot_be_listed(worker):
    worker.fail.add(NEWEST)
    with pytest.raises(hw.LoadError) as caught:
        hw._waves_pick(worker.older, worker.older, opts(waves='Vx', **{'waves-shells': worker.newest}))
    assert caught.value.code == 'not_licensed' and "couldn't be listed" in str(caught.value)


def test_worker_given_shell_failure_is_not_hidden(worker):
    worker.fail.add(NEWEST)
    with pytest.raises(OSError):
        hw._waves_pick(worker.newest, worker.newest, opts(**{'waves-shells': worker.older}))


def test_worker_capture_module_names_are_used_for_the_given_shell(worker):
    shell, binary, name = hw._waves_pick(worker.newest, worker.newest, opts(**{'waves-shells': worker.older}),
                                         given_names=['Rogue Pre Focus Mono'])
    assert (shell, name) == (worker.older, 'AudioTrack')
    assert worker.listed == [OLDER]   # the given shell was not listed again: its names came from the module


def test_worker_without_alternates_reports_the_one_shell(worker):
    with pytest.raises(hw.LoadError) as caught:
        hw._waves_pick(worker.newest, worker.newest, opts(waves='Gone'))
    assert caught.value.code == 'not_licensed' and 'WaveShell1-VST3 17.8 (lists 2 plugins)' in str(caught.value)
    assert worker.listed == [NEWEST]


# ---------- the ARA family's shells (WaveShell1-VST3-ARA): tried last, when no other shell offers the plugin ----------

ARA = 'WaveShell1-VST3-ARA 17.1_x64.vst3'


def add_ara(install, name=ARA, data=b'ara shell'):
    (install.shells / name).write_bytes(data)
    return shell_path(install, name)


def test_shell_version_reads_the_ara_family_too():
    assert waves.shell_version(r'C:\Program Files\Common Files\VST3\Waves\WaveShell1-VST3-ARA 17.1_x64.vst3') == '17'


def test_the_ara_shell_is_the_last_candidate(install):
    add_ara(install)
    found = [os.path.basename(p) for p, _ in waves.candidate_shells(bundle(install, 'AudioTrack'))]
    assert found == [NEWEST, OLDER, ARA]
    assert waves.find_shell(bundle(install, 'AudioTrack')) == (shell_path(install, NEWEST), 'VST3')


def test_ara_shells_sort_last_even_when_newer(install):
    add_ara(install)
    add_ara(install, 'WaveShell1-VST3-ARA 17.9_x64.vst3', b'newer ara shell')
    found = [os.path.basename(p) for p, _ in waves.candidate_shells(bundle(install, 'AudioTrack'))]
    assert found == [NEWEST, OLDER, 'WaveShell1-VST3-ARA 17.9_x64.vst3', ARA]


def test_find_shell_for_uses_the_ara_shell_only_when_no_other_shell_offers_the_plugin(install):
    add_ara(install)
    (install.bundles / 'Sync Vx.bundle').mkdir()
    table = {**NAMES, ARA: ['Sync Vx Stereo', 'AudioTrack Mono']}
    assert waves.find_shell_for(bundle(install, 'Sync Vx'), names_stub(table=table)) == (shell_path(install, ARA), 'VST3')
    assert waves.find_shell_for(bundle(install, 'AudioTrack'), names_stub(table=table)) == (shell_path(install, OLDER), 'VST3')


def test_an_ara_copy_in_common_vst3_with_the_same_name_and_size_counts_once(install):
    ara = add_ara(install)
    (install.common / ARA).write_bytes(b'ara shell')   # identical copy
    found = [p for p, _ in waves.candidate_shells(bundle(install, 'AudioTrack'))]
    assert found == [shell_path(install, NEWEST), shell_path(install, OLDER), ara]


def test_a_bundle_only_the_ara_shell_offers_expands_to_its_shell_plugin(install):
    add_ara(install)
    (install.bundles / 'Sync Vx.bundle').mkdir()
    table = {**NAMES, ARA: ['Sync Vx Stereo']}
    recs = [{'name': 'Sync Vx', 'normalized_name': normalize_name('Sync Vx'),
             'host_path': bundle(install, 'Sync Vx'), 'size_bytes': 7}]
    out = waves.expand_records(recs, names_stub(table=table))
    assert [r['name'] for r in out] == ['Sync Vx Stereo']
    assert out[0]['host_path'] == waves.variant_path(bundle(install, 'Sync Vx'), 'Sync Vx Stereo')


def test_launch_lists_the_ara_shell_last_among_the_alternates(install, monkeypatch):
    ara = add_ara(install)
    (install.bundles / 'Sync Vx.bundle').mkdir()
    table = {**NAMES, ARA: ['Sync Vx Stereo']}
    monkeypatch.setattr(ph, 'list_shell_names', lambda shell, refresh=False: names_stub(table=table)(shell))
    path, args = ph.launch_target(bundle(install, 'AudioTrack'), 'WAVES')
    assert path == shell_path(install, OLDER)
    assert args[args.index('--waves-shells') + 1] == f'{shell_path(install, NEWEST)}|{ara}'
    path, args = ph.launch_target(bundle(install, 'Sync Vx'), 'WAVES')
    assert path == ara
    assert args[args.index('--waves-shells') + 1] == f'{shell_path(install, NEWEST)}|{shell_path(install, OLDER)}'


def test_worker_tries_the_ara_shell_last(worker, install, monkeypatch):
    ara = add_ara(install)
    table = {**NAMES, ARA: ['Sync Vx Stereo']}
    listed = []

    def shell_names(binary, cache):
        key = os.path.basename(binary)
        listed.append(key)
        return list(table.get(key, []))
    monkeypatch.setattr(hw, '_shell_names', shell_names)
    shell, binary, name = hw._waves_pick(worker.newest, worker.newest,
                                         opts(waves='Sync Vx', **{'waves-shells': f'{worker.older}|{ara}'}))
    assert (shell, name) == (ara, 'Sync Vx Stereo')
    assert listed == [NEWEST, OLDER, ARA]


# ---------- stale bus_layout records: the old pedalboard host's channel check (before the native host) ----------

OLD_TEXT = "its channel layout isn't supported (it doesn't take stereo audio)"
NATIVE_TEXT = "its channel layout isn't supported (it has no audio input or output)"


@pytest.fixture
def status(tmp_path, monkeypatch):
    """Writes a host-status.json in a temp folder (never the real one) and makes the plugin_host cache reread it."""
    path = tmp_path / 'host-status.json'
    monkeypatch.setattr(ph, 'STATUS_FILE', path)

    def write(entries):
        path.write_text(json.dumps(entries), encoding='utf-8')
        monkeypatch.setattr(ph, '_status', None)
    write({})
    return write


def listed_cache(install, table):
    """shell-names.json's content for the shells of `table` (file names -> plugin names)."""
    cache = {}
    for name, names in table.items():
        path = install.shells / name
        st = path.stat()
        cache[f'{str(path).lower()}|{st.st_size}|{int(st.st_mtime)}'] = names
    return cache


def waves_row(install, bundle_name, shell_name):
    return {'format': 'WAVES', 'host_path': waves.variant_path(bundle(install, bundle_name), shell_name),
            'status': 'ok', 'status_reason': None, 'bitness': 64}


def test_an_old_host_bus_layout_record_is_dropped_and_does_not_block_a_waves_plugin(install, status):
    (install.bundles / 'Doppler.bundle').mkdir()
    row = waves_row(install, 'Doppler', 'Doppler Mono')
    status({row['host_path'].lower(): {'ok': False, 'code': 'bus_layout', 'reason': OLD_TEXT,
                                       'at': '2026-11-20T10:00:00', 'mtime': None, 'load_s': None}})
    cache = listed_cache(install, {NEWEST: ['Doppler Mono', 'Doppler Stereo'], OLDER: ['AudioTrack']})
    assert ph.last_result(row['host_path']) is None
    assert ph.host_issue(row, frozenset(), cache) is None


def test_the_old_text_is_dropped_even_when_it_is_dated_today(tmp_path, status):
    key = str(tmp_path / 'Old.vst3').lower()
    status({key: {'ok': False, 'code': 'bus_layout', 'reason': OLD_TEXT, 'at': '2026-11-28T09:00:00', 'mtime': None}})
    assert ph.last_result(key) is None


def test_a_bus_layout_record_from_before_today_is_dropped(tmp_path, status):
    key = str(tmp_path / 'Earlier.vst3').lower()
    status({key: {'ok': False, 'code': 'bus_layout', 'reason': NATIVE_TEXT, 'at': '2026-11-27T23:59:59',
                  'mtime': None}})
    assert ph.last_result(key) is None


def test_a_native_host_bus_layout_record_from_today_still_reports_it_with_a_retry(tmp_path, status):
    plugin = tmp_path / 'Synth.vst3'
    plugin.write_bytes(b'plugin')
    status({str(plugin).lower(): {'ok': False, 'code': 'bus_layout', 'reason': NATIVE_TEXT,
                                  'at': '2026-11-28T09:00:00', 'mtime': ph._file_time(str(plugin))}})
    row = {'format': 'VST3', 'host_path': str(plugin), 'status': 'ok', 'status_reason': None, 'bitness': 64}
    issue = ph.host_issue(row, frozenset(), {})
    assert issue['code'] == 'bus_layout' and issue['retry'] is True and issue['at'] == '2026-11-28T09:00:00'
    assert 'bus_layout' in ph.RETRY_CODES


def test_a_bus_layout_failure_with_no_file_time_is_never_current(tmp_path, status):
    gone = str(tmp_path / 'Gone.vst3')   # the file doesn't exist: its time is unknown
    status({gone.lower(): {'ok': False, 'code': 'bus_layout', 'reason': NATIVE_TEXT,
                           'at': '2026-11-28T09:00:00', 'mtime': None}})
    assert ph.last_result(gone) is None
    status({gone.lower(): {'ok': False, 'code': 'failed', 'reason': 'x', 'at': '2026-11-28T09:00:00', 'mtime': None}})
    assert ph.last_result(gone)['code'] == 'failed'   # other failures keep their old rule


def test_a_waves_shell_plugin_is_timed_by_its_bundle(install):
    (install.bundles / 'Doppler.bundle').mkdir()
    variant = waves.variant_path(bundle(install, 'Doppler'), 'Doppler Mono')
    assert ph._file_time(bundle(install, 'Doppler')) is not None
    assert ph._file_time(variant) == ph._file_time(bundle(install, 'Doppler'))
