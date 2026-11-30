"""Driver state from `vextmidi-setup.exe status --json`: read-only, bounded, never raises."""

import json
import os
import subprocess
import sys

import pytest

from app.hosting import midi_driver_state as state
from app.hosting import midi_host_lib


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(midi_host_lib, 'ROOT', tmp_path / 'repo')  # no dev build trees
    monkeypatch.setattr(sys, 'frozen', False, raising=False)
    monkeypatch.delenv(state.ENV_SETUP, raising=False)
    state._reset_cache()
    yield
    state._reset_cache()


def fake_setup(tmp_path, output_text, name='fake-setup'):
    """A .cmd that prints `output_text` (written to a file so quoting cannot break it)."""
    out = tmp_path / (name + '.out')
    out.write_text(output_text, encoding='utf-8')
    exe = tmp_path / (name + '.cmd')
    exe.write_text('@echo off\r\ntype "%s"\r\n' % out, encoding='ascii')
    return exe


def point_at(monkeypatch, exe):
    monkeypatch.setenv(state.ENV_SETUP, str(exe))


def test_reports_state_fields_from_status_json(tmp_path, monkeypatch):
    payload = {'ok': True, 'state': 'installed_ok', 'restart_apps_required': True,
               'pending_cleanup': False, 'processes': [{'name': 'Reaper.exe', 'pid': 12}]}
    point_at(monkeypatch, fake_setup(tmp_path, json.dumps(payload)))
    result = state.driver_state()
    assert result['state'] == 'installed_ok'
    assert result['restart_apps_required'] is True
    assert result['pending_cleanup'] is False
    assert result['processes'] == [{'name': 'Reaper.exe', 'pid': 12}]
    assert result['detail'] == '' and result['exit_code'] == 0
    assert 'error' not in result


def test_only_status_json_is_ever_run(tmp_path, monkeypatch):
    point_at(monkeypatch, fake_setup(tmp_path, '{"state":"not_installed"}'))
    calls = []
    real_run = subprocess.run

    def spy(args, **kwargs):
        calls.append((list(args), kwargs))
        return real_run(args, **kwargs)

    monkeypatch.setattr(state.subprocess, 'run', spy)
    assert state.driver_state()['state'] == 'not_installed'
    args, kwargs = calls[0]
    assert args[1:] == ['status', '--json']
    assert kwargs.get('shell') in (None, False)
    assert kwargs.get('timeout') == 3.0
    assert kwargs.get('creationflags') == state.CREATE_NO_WINDOW
    assert all(word not in ' '.join(args) for word in ('install', 'uninstall', 'repair'))


def test_missing_executable_is_unknown_not_an_exception(tmp_path, monkeypatch):
    point_at(monkeypatch, tmp_path / 'absent' / 'vextmidi-setup.exe')
    result = state.driver_state()
    assert result['state'] == 'unknown'
    assert 'not found' in result['error']


def test_dev_build_tree_is_searched_newest_first(tmp_path, monkeypatch):
    root = tmp_path / 'repo'
    dev = root / 'desktop' / 'vextmidi'
    for name in ('target-a1', 'target-b2'):
        (dev / name / 'release').mkdir(parents=True)
        (dev / name / 'release' / midi_host_lib.SETUP_NAME).write_bytes(b'x')
    os.utime(dev / 'target-a1' / 'release' / midi_host_lib.SETUP_NAME, (1_000_000, 1_000_000))
    os.utime(dev / 'target-b2' / 'release' / midi_host_lib.SETUP_NAME, (2_000_000, 2_000_000))
    monkeypatch.setattr(midi_host_lib, 'ROOT', root)
    assert state.find_setup_exe() == dev / 'target-b2' / 'release' / midi_host_lib.SETUP_NAME


def test_packaged_layout_helper_is_found_and_run(tmp_path, monkeypatch):
    app_dir = tmp_path / 'app'
    packaged = app_dir / midi_host_lib.PACKAGED_DIR_NAME / midi_host_lib.SETUP_NAME
    packaged.parent.mkdir(parents=True)
    packaged.write_bytes(b'fake helper; subprocess.run is faked')
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, 'executable', str(app_dir / 'VEXT.exe'))
    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, stdout=b'{"state":"installed_ok"}', stderr=b'')

    monkeypatch.setattr(state.subprocess, 'run', fake_run)
    assert state.find_setup_exe() == packaged
    result = state.driver_state()
    assert result['state'] == 'installed_ok'
    assert calls == [[str(packaged), 'status', '--json']]


def test_timeout_is_unknown(tmp_path, monkeypatch):
    point_at(monkeypatch, fake_setup(tmp_path, '{"state":"installed_ok"}'))

    def slow(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd='status', timeout=0.5)

    monkeypatch.setattr(state.subprocess, 'run', slow)
    result = state.driver_state(timeout=0.5)
    assert result['state'] == 'unknown' and 'did not answer within 0.5 s' in result['error']


def test_start_failure_is_unknown(tmp_path, monkeypatch):
    point_at(monkeypatch, fake_setup(tmp_path, '{"state":"installed_ok"}'))
    monkeypatch.setattr(state.subprocess, 'run', lambda *a, **k: (_ for _ in ()).throw(OSError('denied')))
    result = state.driver_state()
    assert result['state'] == 'unknown' and 'denied' in result['error']


@pytest.mark.parametrize('output', ['', 'not json at all', '["installed_ok"]', '{"state": 3}', '{}'])
def test_garbage_or_incomplete_output_is_unknown(tmp_path, monkeypatch, output):
    point_at(monkeypatch, fake_setup(tmp_path, output))
    result = state.driver_state()
    assert result['state'] == 'unknown' and result['error']


def test_unexpected_failure_never_raises(monkeypatch):
    def boom():
        raise RuntimeError('fixture')

    monkeypatch.setattr(state, '_query', lambda timeout: boom())
    result = state.driver_state()
    assert result == {'state': 'unknown', 'error': 'status failed: fixture'}


def test_result_is_cached_for_a_few_seconds(tmp_path, monkeypatch):
    point_at(monkeypatch, fake_setup(tmp_path, '{"state":"installed_ok"}'))
    runs = []
    real_run = subprocess.run

    def counting(*args, **kwargs):
        runs.append(1)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(state.subprocess, 'run', counting)
    first = state.driver_state()
    second = state.driver_state()
    assert first == second and len(runs) == 1
    first['state'] = 'mutated'  # callers get a copy, not the cache entry
    assert state.driver_state()['state'] == 'installed_ok'
    state._reset_cache()
    state.driver_state()
    assert len(runs) == 2
