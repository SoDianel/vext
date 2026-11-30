"""Per-backend VEXT virtual MIDI port, never started by import or inspection."""
import os
import threading

from app import logbuf

STOPPED_MESSAGE = 'VEXT virtual MIDI is stopped.'
UNAVAILABLE_HINT = ('Build or ship the VEXT MIDI host library (vextmidi_host.dll), or install the '
                    'VEXT MIDI port from Configuration > MIDI, or select an external MIDI output.')


NAME = 'VEXT'
_lock = threading.RLock()
_cable = None
_attempted = False
_state = 'stopped'
_message = STOPPED_MESSAGE


def _log_failure(message):
    global _state, _message
    with _lock:
        _state = 'fault'
        _message = str(message)[:400]
    logbuf.add('backend', 'VEXT virtual MIDI stopped: ' + _message, 'warning')


def start():
    global _cable, _attempted, _state, _message
    with _lock:
        if not _attempted:
            _attempted = True
            _start_locked()
    return status()


def _start_locked():
    global _cable, _state, _message
    if os.environ.get('VEXT_VIRTUAL_MIDI', '').strip().lower() in ('0', 'off', 'false'):
        _state, _message = 'disabled', 'VEXT virtual MIDI is disabled. Select an external MIDI output instead.'
        return
    try:
        from app.hosting.virtual_midi import Cable, native
        _cable = Cable(native(), NAME, on_fault=_log_failure)
        if _cable.muted:
            _state, _message = 'fault', _cable.problem
        else:
            _state, _message = 'active', 'VEXT owns the VEXT MIDI port. Other apps can select its input.'
    except Exception as exc:  # Driver or host failures must not prevent backend startup.
        _state = 'unavailable'
        _message = ('Could not create VEXT MIDI port: ' + str(exc) + '. ' + UNAVAILABLE_HINT)[:400]
        logbuf.add('backend', _message, 'warning')


def status():
    with _lock:
        cable = _cable
        muted = bool(cable and cable.muted)
        result = {'name': NAME, 'state': 'fault' if muted else _state, 'owned': cable is not None,
                  'message': (cable.problem if muted else _message),
                  'received': cable.received if cable else 0, 'sent': cable.sent if cable else 0,
                  'ignored': getattr(cable, 'ignored', 0) if cable else 0,
                  'failures': cable.failures if cable else 0, 'overflows': cable.overflows if cable else 0}
    # Outside the lock: the driver query runs a short subprocess (cached for a few seconds).
    from app.hosting import midi_driver_state
    result['driver'] = midi_driver_state.driver_state()
    return result


def authorize_for_port(port, request_id):
    """Authorize this request only when VEXT owns the selected virtual cable."""
    with _lock:
        if not _cable or not isinstance(port, str) or port.casefold() != NAME.casefold():
            return False
        if _state != 'active' or _cable.muted:
            raise OSError('The VEXT virtual MIDI port is not available.')
        _cable.authorize(request_id)
        return True


def revoke_for_port(port, request_id):
    with _lock:
        if _cable and isinstance(port, str) and port.casefold() == NAME.casefold():
            _cable.revoke(request_id)


def stop():
    global _cable, _attempted, _state, _message
    with _lock:
        cable = _cable
        if cable is None:
            _attempted = False
            _state, _message = 'stopped', STOPPED_MESSAGE
            return
    # The reader can report failure while close waits for it; don't hold the manager lock.
    try:
        cable.close()
    except Exception as exc:
        _log_failure('Could not stop VEXT MIDI safely: ' + str(exc))
        return
    with _lock:
        if _cable is cable:
            _cable = None
            _attempted = False
            _state, _message = 'stopped', STOPPED_MESSAGE
