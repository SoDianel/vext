"""Playground's continuous Signal source, in an audio worker with no editor.

Effects use their own existing worker and audio settings. Direct monitoring uses
the same Player in an internal identity worker, so no browser audio clock or WAV
replacement is involved. Merely importing or reading status opens no device.
"""
import atexit
import itertools
import json
import math
import subprocess
import threading
import time

from app import analysis_tap, plugin_host, signal_gen


class _Direct:
    def __init__(self):
        self.proc, self.job = plugin_host._spawn_worker('--signal', [])
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.ready = threading.Event()
        self.waiters = {}
        self.ids = itertools.count(1)
        self.state = {'on': False}
        self.path = str(plugin_host.TAP_DIR / f'tap-{self.proc.pid}.bin')
        threading.Thread(target=self._read, daemon=True, name='signal-events').start()
        if not self.ready.wait(12):
            self.close()
            raise RuntimeError('The signal worker did not start')
        try:
            self.command('tap', path=self.path)
        except (OSError, RuntimeError):
            self.close()
            raise

    def _read(self):
        try:
            for line in self.proc.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                kind = event.get('event')
                with self.lock:
                    self._apply_event(kind, event)
        finally:
            with self.lock:
                self.state['on'] = False
                for waiter in self.waiters.values():
                    waiter.update(error='The signal worker closed')
                    waiter['done'].set()
            self.ready.set()

    def _apply_event(self, kind, event) -> None:
        if kind == 'loaded':
            self.ready.set()
        elif kind == 'signal_started':
            self.state = {'on': True, **event.get('audio', {}), 'note': event.get('note', '')}
        elif kind == 'signal':
            self.state.update({k: v for k, v in event.items() if k != 'event'})
        elif kind in ('signal_stopped', 'closed'):
            self.state['on'] = False
        elif kind == 'error':
            self.state.update(on=False, error=event.get('message'))
        elif kind == 'ack':
            waiter = self.waiters.get(event.get('id'))
            if waiter:
                waiter['error'] = event.get('error')
                waiter['done'].set()

    def command(self, command, **fields):
        number = next(self.ids)
        waiter = {'done': threading.Event(), 'error': None}
        with self.lock:
            self.waiters[number] = waiter
        try:
            with self.write_lock:
                self.proc.stdin.write(json.dumps({'cmd': command, 'id': number, **fields}) + '\n')
                self.proc.stdin.flush()
            if not waiter['done'].wait(12):
                raise RuntimeError('The signal audio worker did not respond')
            if waiter['error']:
                raise RuntimeError(waiter['error'])
        finally:
            with self.lock:
                self.waiters.pop(number, None)

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def close(self):
        if self.proc.poll() is None:
            try:
                self.command('quit')
                self.proc.wait(timeout=4)
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                plugin_host.kill_tree(self.proc)
        if self.job:
            self.job.close()
        analysis_tap.release(self.path)
        threading.Thread(target=analysis_tap.remove, args=(self.path,), daemon=True).start()


_lock = threading.RLock()
_direct = None
_target = None
_on = False
_patch = signal_gen.clean_patch({})
_error = None


def _session():
    return plugin_host._session(_target) if _target is not None else None


def _stop():
    global _on
    try:
        # Inspect the producer even if a lost Start acknowledgement left the
        # coordinator off: Stop must still release an actually opened device.
        if _target is not None:
            session = _session()
            if session and session.alive() and session.snapshot().get('source_kind') == 'signal':
                session.command('signal', on=False)
        elif _direct and _direct.proc.poll() is None:
            _direct.command('signal', on=False)
    finally:
        _on = False
        analysis_tap.set_signal_path(None)


def _start_signal(plugin_id, settings):
    global _direct
    from app import browser_direct
    browser_direct.stop_stream()
    if plugin_id is not None:
        plugin_host.set_signal(plugin_id, _patch, True, settings)
    else:
        if _direct is None or _direct.proc.poll() is not None:
            if _direct:
                _direct.close()
            _direct = _Direct()
        _direct.command('signal', on=True, patch=_patch, **settings)
        analysis_tap.set_signal_path(_direct.path)


def control(patch=None, on=None, plugin_id=None, audio=None):
    global _direct, _target, _on, _patch, _error
    clean = signal_gen.clean_patch(patch) if patch is not None and on is not False else None
    with _lock:
        if on is False:
            _stop()
            return status()
        if clean is not None:
            _patch = clean
        desired = _on if on is None else bool(on)
        if not desired:
            return status()
        if _on and plugin_id != _target:
            _stop()
        _target, _error = plugin_id, None
        settings = dict(audio or {})
        settings['samplerate'] = int(_patch['rate'])
        try:
            _start_signal(plugin_id, settings)
            _on = True
        except Exception as exc:
            try:
                _stop()
            except (OSError, RuntimeError):
                pass
            _on, _error = False, str(exc)
            analysis_tap.set_signal_path(None)
            raise
        return status()


def _add_signal_readings(details, result, path, preview):
    for name in ('peak_out', 'rms'):
        value = details.get(name, 0)
        result['peak_db' if name == 'peak_out' else 'rms_db'] = round(20 * math.log10(value), 1) if value > 0 else None
    if preview and _on:
        reader = analysis_tap.read_path(path)
        if reader:
            header = reader.header()
            _, r, mode, _, _, before, _ = reader.read(header['gen'], max(0, header['written'] - 4096), 4096)
            if mode == analysis_tap.SIGNAL and len(before):
                result['preview'] = signal_gen.preview(before.T, r)


def _effect_signal_status():
    global _on
    session = _session()
    state = session.snapshot() if session else {}
    details = {**(state.get('audio') or {}), **(state.get('signal') or {})}
    _on = state.get('source_kind') == 'signal' and bool((state.get('signal') or {}).get('on'))
    path, through = (session.tap_path, state.get('plugin_name')) if session else (None, None)
    if state.get('error'):
        details['error'] = state['error']
    return details, path, through


def status(preview=False):
    global _on
    with _lock:
        details, path, through = {}, None, None
        if _on and _target is not None:
            details, path, through = _effect_signal_status()
        elif _on and _direct:
            details, path = _direct.snapshot(), _direct.path
            _on = bool(details.get('on'))
        rate = int(details.get('rate') or _patch['rate'])
        result = {'on': _on, 'rate': rate, 'through': through, 'plugin_id': _target,
                  'seconds': details.get('frames_out', 0) / rate, 'error': details.get('error') or _error,
                  'latency_ms': details.get('latency_ms'), 'xruns': details.get('xruns', 0),
                  'clipped': bool(details.get('clipped')), 'note': details.get('note', '')}
        _add_signal_readings(details, result, path, preview)
        return result


def close():
    global _direct
    with _lock:
        try:
            _stop()
        except (OSError, RuntimeError):
            pass
        if _direct:
            _direct.close()
            _direct = None


def reconfigure(audio):
    """The direct source follows Configuration changes like plugin workers do."""
    with _lock:
        if _on and _target is None:
            control(_patch, True, None, audio)


atexit.register(close)
