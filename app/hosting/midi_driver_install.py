"""Install, repair and remove the VEXT MIDI port driver through vextmidi-setup.exe.

The helper is `asInvoker`. It changes HKLM and Program Files only for write commands,
and it asks Windows for administrator rights itself (UAC) by re-launching its own
executable elevated. VEXT therefore never runs elevated and never uses ShellExecuteEx:
VEXT starts `vextmidi-setup.exe <command> [--payload <dir>] --json` without a shell,
waits with a timeout and reads the one JSON report the helper prints on stdout. A UAC
prompt that is cancelled makes the helper exit with code 3 and error code
`elevation_denied`; that is reported as `declined`.

Nothing in this module raises. Every outcome is a dict:
    {'ok': bool, 'declined': bool, 'state': <midi_driver_state.driver_state()>,
     'error': str | None, 'restart_note': str}
Callers must reach these functions only from an endpoint that checked the user's
explicit confirmation (app/fl_launch_api.py).
"""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from app.hosting import midi_driver_state, midi_host_lib

DEFAULT_TIMEOUT = 120.0
ENV_PAYLOAD = 'VEXT_MIDI_PAYLOAD_DIR'
REQUIRED_PAYLOAD_FILES = ('manifest.json', 'vextmidi64.dll', 'vextmidi32.dll')
DECLINED_CODE = 'elevation_denied'
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
MAX_OUTPUT = 1 << 20
RESTART_NOTE = 'Restart FL Studio so it sees the VEXT port.'
UNINSTALL_NOTE = 'Restart FL Studio so it stops using the VEXT port.'
PENDING_NOTE = ('Close FL Studio to finish removing the VEXT port. Windows removes the remaining '
                'files at the next restart.')

_lock = threading.Lock()


def _exe_dir():
    return Path(sys.executable).resolve().parent


def payload_candidates():
    """Payload folders in search order (existence not checked)."""
    env = os.environ.get(ENV_PAYLOAD, '').strip()
    if env:
        yield Path(env)
    if getattr(sys, 'frozen', False):
        exe_dir = _exe_dir()
        yield exe_dir / midi_host_lib.PACKAGED_DIR_NAME / midi_host_lib.PAYLOAD_DIR_NAME
        yield exe_dir / '_internal' / midi_host_lib.PACKAGED_DIR_NAME / midi_host_lib.PAYLOAD_DIR_NAME
    yield midi_host_lib.ROOT / 'desktop' / 'vextmidi' / midi_host_lib.PAYLOAD_DIR_NAME


def payload_dir():
    """The first payload folder holding every required file, or None. Never raises."""
    for path in payload_candidates():
        try:
            if path.is_dir() and all((path / name).is_file() for name in REQUIRED_PAYLOAD_FILES):
                return path
        except OSError:
            continue
    return None


def helper_candidates():
    """Helper executable paths in search order: env override, packaged layout, dev builds."""
    env = os.environ.get(midi_driver_state.ENV_SETUP, '').strip()
    if env:
        yield Path(env)
    if getattr(sys, 'frozen', False):
        exe_dir = _exe_dir()
        yield exe_dir / midi_host_lib.PACKAGED_DIR_NAME / midi_host_lib.SETUP_NAME
        yield exe_dir / '_internal' / midi_host_lib.PACKAGED_DIR_NAME / midi_host_lib.SETUP_NAME
    yield from midi_driver_state._setup_candidates()


def find_setup_exe():
    """The helper executable, or None. Never raises."""
    for path in helper_candidates():
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def _current_state():
    midi_driver_state._reset_cache()
    return midi_driver_state.driver_state()


def _read_state():
    try:
        return _current_state()
    except Exception as exc:  # the state read must never break the caller
        return {'state': 'unknown', 'error': f'status failed: {exc}'}


def _finish(ok=False, declined=False, error=None, restart_note='', state=None):
    if state is None:
        state = _read_state()
    return {'ok': bool(ok), 'declined': bool(declined), 'state': state,
            'error': error, 'restart_note': restart_note}


def _mismatch_error(action, state):
    """The helper said ok, but the real driver state is not the one this action must produce."""
    verb = 'removed' if action == 'uninstall' else 'installed'
    text = f'The helper finished but the MIDI port is not {verb} (state={state.get("state")})'
    detail = str(state.get('detail') or state.get('error') or '').strip()
    return f'{text}: {detail}' if detail else f'{text}.'


def _parse_report(stdout):
    raw = stdout[:MAX_OUTPUT].decode('utf-8', 'replace').strip()
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _error_text(report, fallback):
    error = report.get('error') if isinstance(report, dict) else None
    if isinstance(error, dict):
        message = str(error.get('message') or error.get('code') or '')
        detail = str(error.get('detail') or '')
        text = f'{message} ({detail})' if detail else message
        return text or fallback
    return fallback


def _verify_without_report(action):
    """Exit code 0 but no report: trust the real driver state. Returns the success dict, or None."""
    midi_driver_state._reset_cache()
    state = midi_driver_state.driver_state()
    wanted = 'not_installed' if action == 'uninstall' else 'installed_ok'
    if state.get('state') != wanted:
        return None
    if action == 'uninstall':
        note = PENDING_NOTE if state.get('pending_cleanup') else UNINSTALL_NOTE
    else:
        note = RESTART_NOTE
    return {'ok': True, 'restart_note': note}


def _execute(action, extra_args, timeout):
    """Runs one helper command. Returns the keyword arguments for _finish()."""
    exe = find_setup_exe()
    if exe is None:
        return {'error': f'{midi_host_lib.SETUP_NAME} not found: this build has no MIDI port driver.'}
    command = [str(exe), action, *extra_args, '--json']
    try:
        proc = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=timeout, shell=False, creationflags=CREATE_NO_WINDOW,
                              check=False)
    except subprocess.TimeoutExpired:
        return {'error': f'Windows did not finish within {timeout:g} s. Check the status before '
                         'trying again; the administrator prompt may still be open.'}
    except OSError as exc:
        return {'error': f'{midi_host_lib.SETUP_NAME} could not be started: {exc}'}
    report = _parse_report(proc.stdout)
    if report is None:
        stderr = proc.stderr[:MAX_OUTPUT].decode('utf-8', 'replace').strip()
        fallback = stderr or f'{midi_host_lib.SETUP_NAME} exited with code {proc.returncode} ' \
                             'and printed no report.'
        if proc.returncode == 0:
            verified = _verify_without_report(action)
            if verified is not None:
                return verified
        return {'error': fallback}
    error = report.get('error') if isinstance(report.get('error'), dict) else {}
    if error.get('code') == DECLINED_CODE:
        return {'declined': True,
                'error': 'Windows administrator permission was declined. Nothing was changed.'}
    ok = report.get('ok') is True and proc.returncode == 0
    if not ok:
        return {'error': _error_text(report, f'{action} failed with exit code {proc.returncode}.')}
    if action == 'uninstall':
        note = PENDING_NOTE if report.get('pending_cleanup') else UNINSTALL_NOTE
    else:
        note = RESTART_NOTE
    return {'ok': True, 'restart_note': note}


def _run(action, extra_args, timeout):
    if not _lock.acquire(blocking=False):
        return _finish(error='Another MIDI port change is already running. Try again shortly.')
    try:
        outcome = _execute(action, extra_args, timeout)
        state = _read_state()
        wanted = 'not_installed' if action == 'uninstall' else 'installed_ok'
        if outcome.get('ok') and state.get('state') != wanted:
            return _finish(error=_mismatch_error(action, state), state=state)
        return _finish(state=state, **outcome)
    except Exception as exc:  # documented contract: never raise out of this module
        return _finish(error=f'MIDI port {action} failed: {exc}')
    finally:
        _lock.release()


def install(timeout=DEFAULT_TIMEOUT):
    payload = payload_dir()
    if payload is None:
        return _finish(error='The MIDI port driver files are missing from this build.')
    return _run('install', ['--payload', str(payload)], timeout)


def repair(timeout=DEFAULT_TIMEOUT):
    """Repairs an installed port. Repair of a port that is not installed at all is an install."""
    if _read_state().get('state') == 'not_installed':
        return install(timeout)
    payload = payload_dir()
    extra = ['--payload', str(payload)] if payload is not None else []
    return _run('repair', extra, timeout)


def uninstall(timeout=DEFAULT_TIMEOUT):
    return _run('uninstall', [], timeout)
