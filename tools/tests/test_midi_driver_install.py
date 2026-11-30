"""Tests for the VEXT MIDI port driver installer launcher. Nothing here runs a real helper.

The helper process is replaced by a fake subprocess.run; no test touches HKLM, Program Files
or a real elevated process. VEXT_ROOT points at a temp directory.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-midi-install-tests-')

import pytest
from fastapi import HTTPException

from app import db, fl_launch
from app.hosting import midi_driver_install, midi_driver_state, midi_host_lib

UNKNOWN = {'state': 'unknown', 'error': 'stub'}
INSTALLED = {'state': 'installed_ok', 'detail': '', 'restart_apps_required': True,
             'pending_cleanup': False, 'processes': [], 'exit_code': 0}


def make_payload(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for name in midi_driver_install.REQUIRED_PAYLOAD_FILES:
        (path / name).write_bytes(b'stub')
    return path


def make_helper(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'not really an exe; subprocess.run is faked')
    return path


@pytest.fixture
def stub_state(monkeypatch):
    monkeypatch.setattr(midi_driver_state, 'driver_state', lambda timeout=3.0: dict(INSTALLED))
    monkeypatch.setattr(midi_driver_state, '_reset_cache', lambda: None)
    return monkeypatch


@pytest.fixture
def helper(tmp_path, stub_state):
    exe = make_helper(tmp_path / 'helper' / midi_host_lib.SETUP_NAME)
    payload = make_payload(tmp_path / 'payload')
    stub_state.setattr(midi_driver_install, 'find_setup_exe', lambda: exe)
    stub_state.setattr(midi_driver_install, 'payload_dir', lambda: payload)
    return {'exe': exe, 'payload': payload, 'calls': []}


def fake_run(monkeypatch, calls, returncode=0, report=None, stdout=None, stderr=b'', raises=None):
    def run(args, **kwargs):
        calls.append(list(args))
        if raises is not None:
            raise raises
        out = stdout if stdout is not None else json.dumps(report if report is not None else {'ok': True, 'error': None}).encode()
        return subprocess.CompletedProcess(args, returncode, stdout=out, stderr=stderr)
    monkeypatch.setattr(midi_driver_install.subprocess, 'run', run)


def test_payload_resolution_order(tmp_path, monkeypatch):
    env_payload = make_payload(tmp_path / 'env')
    packaged = make_payload(tmp_path / 'app' / 'vextmidi' / 'payload')
    fake_exe = tmp_path / 'app' / 'VEXT.exe'
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, 'executable', str(fake_exe))
    monkeypatch.setattr(midi_host_lib, 'ROOT', tmp_path / 'no-dev-tree')

    monkeypatch.delenv(midi_driver_install.ENV_PAYLOAD, raising=False)
    assert midi_driver_install.payload_dir() == packaged, 'packaged layout is used when no env override'

    monkeypatch.setenv(midi_driver_install.ENV_PAYLOAD, str(env_payload))
    assert midi_driver_install.payload_dir() == env_payload, 'env override wins'

    monkeypatch.setenv(midi_driver_install.ENV_PAYLOAD, str(tmp_path / 'missing'))
    assert midi_driver_install.payload_dir() == packaged, 'an invalid env override falls through'

    (packaged / 'vextmidi32.dll').unlink()
    assert midi_driver_install.payload_dir() is None, 'a payload without every file is not used'


def test_missing_helper_is_a_clear_error_not_an_exception(stub_state):
    stub_state.setattr(midi_driver_install, 'find_setup_exe', lambda: None)
    stub_state.setattr(midi_driver_install, 'payload_dir', lambda: Path('unused'))
    for call in (midi_driver_install.install, midi_driver_install.repair, midi_driver_install.uninstall):
        result = call()
        assert result['ok'] is False and result['declined'] is False
        assert 'not found' in result['error']
        assert set(result) == {'ok', 'declined', 'state', 'error', 'restart_note'}


def test_missing_payload_stops_install_before_any_process(stub_state):
    calls = []
    stub_state.setattr(midi_driver_install, 'payload_dir', lambda: None)
    stub_state.setattr(midi_driver_install.subprocess, 'run', lambda args, **kw: calls.append(args))
    result = midi_driver_install.install()
    assert result['ok'] is False and 'missing' in result['error']
    assert calls == [], 'no helper process starts without a payload'


def test_install_runs_helper_with_payload_and_json(monkeypatch, helper):
    fake_run(monkeypatch, helper['calls'], report={'ok': True, 'state': 'installed_ok', 'error': None,
                                                   'restart_apps_required': True})
    result = midi_driver_install.install()
    assert helper['calls'] == [[str(helper['exe']), 'install', '--payload', str(helper['payload']), '--json']]
    assert result['ok'] is True and result['declined'] is False and result['error'] is None
    assert 'Restart FL Studio so it sees the VEXT port.' == result['restart_note']
    assert result['state']['state'] == 'installed_ok'


def test_uac_cancel_is_declined_not_an_error(monkeypatch, helper):
    report = {'ok': False, 'state': 'not_installed', 'error': {'code': 'elevation_denied', 'message': 'cancelled'}}
    fake_run(monkeypatch, helper['calls'], returncode=3, report=report)
    result = midi_driver_install.install()
    assert result['ok'] is False
    assert result['declined'] is True
    assert 'declined' in result['error']


def test_uninstall_and_repair_commands(monkeypatch, helper):
    fake_run(monkeypatch, helper['calls'], report={'ok': True, 'pending_cleanup': True, 'error': None})
    monkeypatch.setattr(midi_driver_state, 'driver_state',
                        lambda timeout=3.0: {'state': 'not_installed', 'pending_cleanup': True})
    result = midi_driver_install.uninstall()
    assert helper['calls'][-1] == [str(helper['exe']), 'uninstall', '--json']
    assert result['ok'] is True and 'Close FL Studio' in result['restart_note']

    monkeypatch.setattr(midi_driver_state, 'driver_state', lambda timeout=3.0: dict(INSTALLED))
    midi_driver_install.repair()
    assert helper['calls'][-1] == [str(helper['exe']), 'repair', '--payload', str(helper['payload']), '--json']


def state_sequence(monkeypatch, *states):
    """driver_state() returns the given states one read after another; the last one repeats."""
    queue = [dict(s) for s in states]

    def read(timeout=3.0):
        return dict(queue.pop(0) if len(queue) > 1 else queue[0])
    monkeypatch.setattr(midi_driver_state, 'driver_state', read)


NOT_INSTALLED = {'state': 'not_installed', 'detail': '', 'pending_cleanup': False}


def test_repair_of_a_missing_port_runs_install(monkeypatch, helper):
    fake_run(monkeypatch, helper['calls'], report={'ok': True, 'error': None})
    state_sequence(monkeypatch, NOT_INSTALLED, INSTALLED)
    result = midi_driver_install.repair()
    assert helper['calls'] == [[str(helper['exe']), 'install', '--payload', str(helper['payload']), '--json']]
    assert result['ok'] is True and result['state']['state'] == 'installed_ok'


def test_helper_ok_but_port_still_missing_is_an_error(monkeypatch, helper):
    fake_run(monkeypatch, helper['calls'], report={'ok': True, 'error': None})
    state_sequence(monkeypatch, {'state': 'not_installed', 'detail': 'driver file locked'})
    result = midi_driver_install.install()
    assert result['ok'] is False and result['declined'] is False
    assert result['error'] == ('The helper finished but the MIDI port is not installed '
                               '(state=not_installed): driver file locked')
    assert result['restart_note'] == ''
    assert result['state']['state'] == 'not_installed'


def test_uninstall_is_verified_against_the_real_state(monkeypatch, helper):
    fake_run(monkeypatch, helper['calls'], report={'ok': True, 'pending_cleanup': False, 'error': None})
    state_sequence(monkeypatch, INSTALLED)
    result = midi_driver_install.uninstall()
    assert result['ok'] is False
    assert result['error'].startswith('The helper finished but the MIDI port is not removed (state=installed_ok)')


def test_declined_repair_changes_nothing_and_reports_state(monkeypatch, helper):
    report = {'ok': False, 'state': 'not_installed', 'error': {'code': 'elevation_denied', 'message': 'cancelled'}}
    fake_run(monkeypatch, helper['calls'], returncode=3, report=report)
    state_sequence(monkeypatch, NOT_INSTALLED)
    result = midi_driver_install.repair()
    assert helper['calls'][-1][1] == 'install', 'repair of a missing port asks for the install'
    assert result['ok'] is False and result['declined'] is True
    assert result['state']['state'] == 'not_installed'


def test_failed_report_becomes_error_text(monkeypatch, helper):
    report = {'ok': False, 'error': {'code': 'payload_hash_mismatch', 'message': 'hash differs', 'detail': 'vextmidi64.dll'}}
    fake_run(monkeypatch, helper['calls'], returncode=4, report=report)
    result = midi_driver_install.install()
    assert result['ok'] is False and result['declined'] is False
    assert 'hash differs' in result['error'] and 'vextmidi64.dll' in result['error']


def test_timeout_and_os_errors_never_raise(monkeypatch, helper):
    fake_run(monkeypatch, helper['calls'], raises=subprocess.TimeoutExpired(['x'], 120))
    result = midi_driver_install.install(timeout=120)
    assert result['ok'] is False and 'did not finish within 120 s' in result['error']

    fake_run(monkeypatch, helper['calls'], raises=OSError('access denied'))
    result = midi_driver_install.repair()
    assert result['ok'] is False and 'could not be started' in result['error']


def test_non_json_output_is_an_error(monkeypatch, helper):
    fake_run(monkeypatch, helper['calls'], returncode=1, stdout=b'garbage', stderr=b'boom')
    result = midi_driver_install.install()
    assert result['ok'] is False and result['error'] == 'boom'


def test_exit_zero_without_report_is_trusted_when_real_state_matches(monkeypatch, helper):
    fake_run(monkeypatch, helper['calls'], returncode=0, stdout=b'', stderr=b'')
    result = midi_driver_install.install()  # stub_state reports installed_ok
    assert result['ok'] is True and result['declined'] is False and result['error'] is None
    assert result['restart_note'] == 'Restart FL Studio so it sees the VEXT port.'
    assert result['state']['state'] == 'installed_ok'

    result = midi_driver_install.repair()
    assert result['ok'] is True and result['error'] is None


def test_exit_zero_without_report_is_uninstalled_when_real_state_says_so(monkeypatch, helper):
    monkeypatch.setattr(midi_driver_state, 'driver_state',
                        lambda timeout=3.0: {'state': 'not_installed', 'pending_cleanup': False})
    fake_run(monkeypatch, helper['calls'], returncode=0, stdout=b'', stderr=b'')
    result = midi_driver_install.uninstall()
    assert result['ok'] is True and result['error'] is None
    assert result['restart_note'] == 'Restart FL Studio so it stops using the VEXT port.'

    monkeypatch.setattr(midi_driver_state, 'driver_state',
                        lambda timeout=3.0: {'state': 'not_installed', 'pending_cleanup': True})
    result = midi_driver_install.uninstall()
    assert result['ok'] is True and 'Close FL Studio' in result['restart_note']


def test_exit_zero_without_report_stays_an_error_when_state_disagrees(monkeypatch, helper):
    fake_run(monkeypatch, helper['calls'], returncode=0, stdout=b'', stderr=b'')
    monkeypatch.setattr(midi_driver_state, 'driver_state',
                        lambda timeout=3.0: {'state': 'not_installed'})
    result = midi_driver_install.install()
    assert result['ok'] is False and result['declined'] is False
    assert 'exited with code 0 and printed no report' in result['error']
    assert result['state']['state'] == 'not_installed'

    monkeypatch.setattr(midi_driver_state, 'driver_state',
                        lambda timeout=3.0: {'state': 'installed_ok'})
    result = midi_driver_install.uninstall()
    assert result['ok'] is False and 'printed no report' in result['error']


def test_busy_lock_refuses_a_second_change(helper):
    assert midi_driver_install._lock.acquire(blocking=False)
    try:
        result = midi_driver_install.uninstall()
    finally:
        midi_driver_install._lock.release()
    assert result['ok'] is False and 'already running' in result['error']


def test_api_requires_confirmation_and_a_known_action(stub_state):
    from app import fl_launch_api

    calls = []
    stub_state.setattr(midi_driver_install, 'install', lambda timeout=0: calls.append('install') or {})
    with pytest.raises(HTTPException) as unconfirmed:
        fl_launch_api.midi_driver(fl_launch_api.MidiDriverBody(action='install', confirmed=False))
    assert unconfirmed.value.status_code == 400
    with pytest.raises(HTTPException) as unknown:
        fl_launch_api.midi_driver(fl_launch_api.MidiDriverBody(action='format-c', confirmed=True))
    assert unknown.value.status_code == 400
    assert calls == [], 'nothing runs without confirmation'


def test_setup_info_stays_valid_when_helper_is_missing(tmp_path, stub_state):
    stub_state.setattr(midi_driver_state, 'driver_state', lambda timeout=3.0: dict(UNKNOWN))
    stub_state.setattr(midi_driver_install, 'find_setup_exe', lambda: None)
    stub_state.setattr(fl_launch, 'roots', lambda conn: (tmp_path / 'Installed' / 'a' / 'b' / 'c', tmp_path))
    stub_state.setattr(fl_launch, 'status', lambda: {})
    stub_state.setattr(db, 'get_setting', lambda conn, key, default=None: default)
    info = fl_launch.setup_info(None)
    assert info['midi_driver']['state'] == 'unknown'
    assert info['midi_driver']['helper_found'] is False
    assert info['midi_driver']['installed'] is False
    assert 'script_path' in info


def test_setup_info_survives_a_crashing_state_read(tmp_path, stub_state):
    def boom(timeout=3.0):
        raise RuntimeError('status exploded')
    stub_state.setattr(midi_driver_state, 'driver_state', boom)
    info = fl_launch._midi_driver_info()
    assert info['state'] == 'unknown' and info['installed'] is False and info['helper_found'] is False
