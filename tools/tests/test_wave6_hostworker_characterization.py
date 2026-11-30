"""Wave 6 extraction guards for app/host_worker.py: synchronous fakes, no device, plugin DLL or worker.

These tests pin the CURRENT behaviour (call order, lock/generation checks, emitted events, error text)
of the functions tools/sonarqube/wave6-plan-host-worker.md plans to split by pure extract-method. A pure
extraction must leave every assertion here unchanged; a reordering, a changed exception path or a moved
generation check should fail one of them.

Audio loops run on the test thread: the fake output stream ends a run by bumping Player._gen (what
Player.stop() does), so every loop iteration is deterministic. Module globals (emit, _com_init,
threading, time, _editor, _hold, ...) are swapped with monkeypatch and restored after each test.

Run this file on its own or with the other wave-6 files; do not collect it in the same process as
test_render_ahead.py, which replaces host_worker globals at import time.
"""
import contextlib
import io
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import numpy as np
import pytest
from app import analysis_tap, host_worker as hw

RATE, BLOCK = 1000, 4
INFO = {'driver': 'wasapi', 'device': 'dev', 'rate': RATE, 'block': BLOCK}


# ---------- shared fakes ----------

class Exit(BaseException):
    """_exit_now never returns in production; the fake raises this instead."""
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class FakeOut:
    def __init__(self, log, player, stop_after=None, xruns=(), fail_at=None, latency=0.002):
        self.log, self.player, self.stop_after, self.xruns, self.fail_at = log, player, stop_after, xruns, fail_at
        self.latency = latency
        self.writes = []

    def start(self):
        self.log.append('out.start')

    def write(self, data):
        self.writes.append(np.array(data, copy=True))
        n = len(self.writes)
        self.log.append(('out.write', n))
        if self.fail_at == n:
            raise RuntimeError('device lost')
        if self.stop_after == n:
            self.player._gen += 1  # what Player.stop() does: the loop ends at its next check
        return n in self.xruns

    def abort(self):
        self.log.append('out.abort')

    def stop(self):
        self.log.append('out.stop')

    def close(self):
        self.log.append('out.close')


class FakeTap:
    def __init__(self, log, name='tap', fail_on=()):
        self.log, self.name, self.fail_on = log, name, fail_on
        self.writes = []

    def start(self, rate, mode, has_before=True):
        self.log.append((self.name + '.start', rate, mode, has_before))

    def write(self, before, sound, bypass):
        self.writes.append((None if before is None else np.array(before, copy=True), np.array(sound, copy=True),
                            bypass))
        self.log.append((self.name + '.write', len(self.writes)))
        if len(self.writes) in self.fail_on:
            raise ValueError('ring full')

    def idle(self):
        self.log.append(self.name + '.idle')


class FakeTone:
    def __init__(self, log):
        self.log = log

    def mix(self, sound, rate):
        self.log.append(('tone', rate))
        return sound + 1.0


class FakeMidi:
    def __init__(self, log):
        self.log = log
        self.drained = []
        self.held = [60, 64]

    def listen(self, on):
        self.log.append(('midi.listen', on))

    def drain(self, now, since, block):
        self.drained.append((now, since, block))
        self.log.append('midi.drain')
        return [('event', len(self.drained))]


class FakeGains:
    def __init__(self, log):
        self.log = log

    def post(self, sound, reference, rate, balance=True):
        self.log.append(('post', reference is None, rate, balance))
        return sound * 3

    def info(self):
        return {'balance_db': 1.5, 'reduction_db': -0.5}


@pytest.fixture
def rig(monkeypatch):
    """Records emit() and the thread set-up/tear-down helpers every audio thread calls."""
    events, calls = [], []
    monkeypatch.setattr(hw, 'emit', lambda event, **fields: events.append((event, fields)))
    monkeypatch.setattr(hw, '_com_init', lambda: calls.append('com_init') or 'com')
    monkeypatch.setattr(hw, '_com_done', lambda com: calls.append(('com_done', com)))
    monkeypatch.setattr(hw, '_pro_audio_thread', lambda: calls.append('boost') or 'boost')
    monkeypatch.setattr(hw, '_normal_thread', lambda handle: calls.append(('normal', handle)))
    monkeypatch.setattr(hw, 'sounddevice_module', lambda asio=False: SimpleNamespace(asio=asio))
    monkeypatch.setattr(hw, '_test_gain', lambda: 0.5)
    return SimpleNamespace(events=events, calls=calls)


def make_player(log, plugin, open_error=None):
    player = hw.Player(plugin, None, midi=FakeMidi(log))
    player.tone, player.gains = FakeTone(log), FakeGains(log)
    player.REPORT_EVERY = -1  # a report after every block
    player._gen = 1
    player._fake_out = None

    def open_stream(sd, audio, notes):
        log.append(('open', sd.asio, audio.get('driver')))
        if open_error is not None:
            raise open_error
        notes.append('fell back')
        return player._fake_out, RATE, BLOCK, dict(INFO)
    player._open_stream = open_stream
    return player


def names(events):
    return [e for e, _ in events]


# ---------- _watch_editor ----------

class FakeTimer:
    made = []

    def __init__(self, interval, function, args=()):
        self.interval, self.function, self.args = interval, function, args
        self.daemon = False
        self.started = self.cancelled = False
        FakeTimer.made.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True


def watch_rig(monkeypatch, script, active=True, forever=False, pending=None):
    """script: [(hwnd, (w, h), stop_now)] per poll."""
    events, reveals, waits = [], [], []
    FakeTimer.made = []
    sizes = iter([s for h, s, _ in script if h])
    finds = iter([h for h, _, _ in script])
    stops = iter([s for _, _, s in script])
    editor = SimpleNamespace(find=lambda: next(finds), ready=threading.Event())
    hold = SimpleNamespace(active=active, forever=forever, _pending=pending,
                           request_reveal=lambda how: reveals.append(how))
    monkeypatch.setattr(hw, '_editor', editor)
    monkeypatch.setattr(hw, '_hold', hold)
    monkeypatch.setattr(hw, '_client_size', lambda hwnd: next(sizes))
    monkeypatch.setattr(hw, 'emit', lambda event, **f: events.append((event, f)))
    monkeypatch.setattr(hw, 'threading', SimpleNamespace(Timer=FakeTimer))
    stop = SimpleNamespace(wait=lambda t: waits.append(t) or next(stops))
    return SimpleNamespace(events=events, reveals=reveals, waits=waits, editor=editor, hold=hold, stop=stop)


def test_watch_editor_reports_sizes_pending_reveal_and_one_fallback_timer(monkeypatch):
    r = watch_rig(monkeypatch, [(None, None, False), (5, (0, 10), False), (5, (100, 50), False),
                                (5, (100, 50), False), (5, (120, 50), True)], pending='command')
    # The pending reveal is consumed on the first poll that finds a window, even a minimized one.
    r.hold._pending = 'command'
    hw._watch_editor(r.stop)
    assert r.events == [('editor', {'hwnd': 5, 'width': 100, 'height': 50, 'hidden': True}),
                        ('editor', {'hwnd': 5, 'width': 120, 'height': 50, 'hidden': True})]
    assert r.reveals == ['command'] and r.hold._pending is None
    assert len(FakeTimer.made) == 1
    timer = FakeTimer.made[0]
    assert (timer.interval, timer.function, timer.args) == (hw.REVEAL_FALLBACK_S, r.hold.request_reveal, ('timeout',))
    assert timer.daemon and timer.started and timer.cancelled
    # Fast polls until the editor is ready, slow ones after.
    assert r.waits == [0.03, 0.03, 0.25, 0.25, 0.25] and r.editor.ready.is_set()


def test_watch_editor_timer_created_after_pending_reveal_and_hidden_flag_tracks_hold(monkeypatch):
    r = watch_rig(monkeypatch, [(7, (10, 10), False), (7, (10, 10), False), (7, (10, 10), True)],
                  pending='frame')
    hw._watch_editor(r.stop)
    # Poll 1: the pending reveal (elif: no timer that poll); poll 2: the fallback timer.
    assert r.reveals == ['command'] and len(FakeTimer.made) == 1 and FakeTimer.made[0].cancelled
    assert r.events == [('editor', {'hwnd': 7, 'width': 10, 'height': 10, 'hidden': True})]


@pytest.mark.parametrize('graph, active, forever', [(True, True, False), (False, True, True), (False, False, False)])
def test_watch_editor_no_timer_for_graph_forever_or_inactive_hold(monkeypatch, graph, active, forever):
    r = watch_rig(monkeypatch, [(9, (30, 20), False), (9, (30, 20), True)], active=active, forever=forever)
    hw._watch_editor(r.stop, graph=graph)
    assert FakeTimer.made == [] and r.reveals == []
    assert r.events == [('editor', {'hwnd': 9, 'width': 30, 'height': 20, 'hidden': active})]


def test_watch_editor_stop_before_any_window(monkeypatch):
    r = watch_rig(monkeypatch, [(None, None, True)])
    hw._watch_editor(r.stop)
    assert r.events == [] and r.waits == [0.03] and FakeTimer.made == []


# ---------- Player._select_output_device ----------

def device(index, name, hostapi, rate=48000):
    return {'index': index, 'id': f'id{index}', 'name': name, 'hostapi': hostapi, 'default_samplerate': rate}


SYSTEM = device(0, 'Speakers', hw.WASAPI_HOST_NAME)


def select_rig(monkeypatch, table, asio=True):
    lookups = []

    def find(sd, wanted, driver=None):
        lookups.append((wanted, driver))
        return table.get((wanted, driver))
    monkeypatch.setattr(hw, 'find_output_device', find)
    monkeypatch.setattr(hw, 'has_asio', lambda sd: asio)
    return lookups


def test_select_output_device_asio_unavailable_uses_system(monkeypatch):
    lookups = select_rig(monkeypatch, {('', None): SYSTEM}, asio=False)
    notes = []
    assert hw.Player._select_output_device('sd', {'driver': 'asio', 'device': 'X'}, notes) == ('wasapi', SYSTEM, SYSTEM)
    assert lookups == [('', None)] and len(notes) == 1 and notes[0].startswith('ASIO applies from the next plugin')


def test_select_output_device_found_under_requested_driver(monkeypatch):
    dev = device(3, 'Interface', hw.DIRECTSOUND_HOST_NAME)
    lookups = select_rig(monkeypatch, {('', None): SYSTEM, ('Interface, ds', 'directsound'): dev})
    notes = []
    assert hw.Player._select_output_device('sd', {'driver': 'directsound', 'device': ' Interface, ds '}, notes) == \
        ('directsound', dev, SYSTEM)
    assert lookups == [('', None), ('Interface, ds', 'directsound')] and notes == []


def test_select_output_device_namesake_then_driver_default(monkeypatch):
    saved = device(4, 'Interface', 'MME')
    namesake = device(5, 'Interface', hw.DIRECTSOUND_HOST_NAME)
    lookups = select_rig(monkeypatch, {('', None): SYSTEM, ('id4', 'directsound'): saved,
                                       ('Interface', 'directsound'): namesake})
    assert hw.Player._select_output_device('sd', {'driver': 'directsound', 'device': 'id4'}, []) == \
        ('directsound', namesake, SYSTEM)
    assert lookups == [('', None), ('id4', 'directsound'), ('Interface', 'directsound')]
    # The namesake is also on the wrong host API: the driver's default device instead.
    default = device(6, 'Default DS', hw.DIRECTSOUND_HOST_NAME)
    lookups = select_rig(monkeypatch, {('', None): SYSTEM, ('id4', 'directsound'): saved,
                                       ('Interface', 'directsound'): saved, ('', 'directsound'): default})
    assert hw.Player._select_output_device('sd', {'driver': 'directsound', 'device': 'id4'}, []) == \
        ('directsound', default, SYSTEM)
    assert lookups == [('', None), ('id4', 'directsound'), ('Interface', 'directsound'), ('', 'directsound')]


def test_select_output_device_missing_falls_back_to_system_with_note(monkeypatch):
    saved = device(4, 'Interface', hw.DIRECTSOUND_HOST_NAME)
    lookups = select_rig(monkeypatch, {('', None): SYSTEM, ('Gone, 2', 'mme'): saved})
    notes = []
    # Namesake missing and no MME default: the system device, and the driver follows it to WASAPI.
    assert hw.Player._select_output_device('sd', {'driver': 'mme', 'device': 'Gone, 2'}, notes) == \
        ('wasapi', SYSTEM, SYSTEM)
    assert lookups == [('', None), ('Gone, 2', 'mme'), ('Interface', 'mme'), ('', 'mme')]
    assert notes == ["The output device 'Gone' isn't connected; playing through the system default."]


def test_select_output_device_unknown_driver_and_no_devices(monkeypatch):
    lookups = select_rig(monkeypatch, {})
    notes = []
    assert hw.Player._select_output_device('sd', {'driver': 'bogus', 'device': ''}, notes) == ('wasapi', None, None)
    assert lookups == [('', None), ('', 'wasapi')] and notes == []
    ds_system = device(1, 'DS out', hw.DIRECTSOUND_HOST_NAME)
    select_rig(monkeypatch, {('', None): ds_system})
    assert hw.Player._select_output_device('sd', {'driver': 'mme', 'device': None}, notes) == ('mme', ds_system, ds_system)
    assert notes == []


# ---------- Player._run_instrument ----------

class InstrumentPlugin:
    is_instrument = True
    accepts_midi = True

    def __init__(self, log, graph=False):
        self.log = log
        if graph:
            self.graph_taps = 'taps'
            self.graph_consume = lambda taps, sound, rate, at: log.append(('graph', taps, rate, at))


def instrument_player(rig, log, plugin, **out_kw):
    player = make_player(log, plugin)
    out = player._fake_out = FakeOut(log, player, **out_kw)
    player._tap = FakeTap(log)
    calls = []

    def process(data, rate, events):
        calls.append(len(calls) + 1)
        log.append(('process', rate, events[0][1] if events else None))
        if len(calls) == 1:
            player.bypass = True  # read at the top of the next block: bypassed = muted
        elif len(calls) == 2:
            player.bypass = False
        return np.full((2, BLOCK), 0.1 * len(calls), np.float32)
    player._process = process
    return player, out


def test_run_instrument_block_order_bypass_reports_and_gen_stop(rig):
    log = []
    player, out = instrument_player(rig, log, InstrumentPlugin(log, graph=True), stop_after=3, xruns=(2,))
    started, result = threading.Event(), {}
    player._run_instrument(1, {'driver': 'asio'}, started, result)
    block = ['midi.drain', ('process', RATE, None), ('post', True, RATE, None), ('graph', 'taps', RATE, None), None,
             ('tone', RATE), None]

    def expect(i, balance):
        steps = list(block)
        steps[1] = ('process', RATE, i)
        steps[2] = ('post', True, RATE, balance)
        steps[4] = ('tap.write', i)
        steps[6] = ('out.write', i)
        return steps
    assert log == [('open', True, 'asio'), ('midi.listen', True), 'out.start', ('tap.start', RATE, 3, False),
                   *expect(1, True), *expect(2, False), *expect(3, True),
                   ('midi.listen', False), 'out.close']
    assert result == {} and started.is_set()
    # Block 1 wet 0.1 (x3 by OUT), block 2 bypassed (silence), block 3 wet 0.3.
    np.testing.assert_allclose(out.writes[0], np.full((BLOCK, 2), (0.3 + 1) * 0.5), rtol=1e-6)
    np.testing.assert_allclose(out.writes[1], np.full((BLOCK, 2), (0 + 1) * 0.5), rtol=1e-6)
    np.testing.assert_allclose(player._tap.writes[1][1], np.zeros((2, BLOCK)))
    assert [w[0] for w in player._tap.writes] == [None, None, None] and [w[2] for w in player._tap.writes] == \
        [False, True, False]
    assert out.writes[0].dtype == np.float32 and out.writes[0].flags['C_CONTIGUOUS']
    # The last block's report is dropped: the generation changed during its write.
    assert names(rig.events) == ['instrument_started', 'instrument', 'instrument']
    assert rig.events[0][1] == {'note': 'fell back', 'audio': INFO}
    first, second = rig.events[1][1], rig.events[2][1]
    assert first == {'balance_db': 1.5, 'reduction_db': -0.5, 'peak_out': pytest.approx(0.3), 'xruns': 0,
                     'frames_out': BLOCK, 'held': 2, 'latency_ms': 2.0}
    assert second['peak_out'] == 0.0 and second['xruns'] == 1 and second['frames_out'] == 2 * BLOCK
    assert player.stream_info == INFO  # superseded run: the new generation owns the state
    assert rig.calls == ['com_init', 'boost', ('normal', 'boost'), ('com_done', 'com')]
    drained = player.midi.drained
    assert [d[2] for d in drained] == [BLOCK] * 3
    assert all(drained[i + 1][1] == drained[i][0] for i in range(2))  # since = the previous block's tick


def test_run_instrument_tap_failure_is_swallowed_and_tap_dropped(rig):
    log = []
    player, out = instrument_player(rig, log, InstrumentPlugin(log), stop_after=3)
    player._tap.fail_on = (1,)
    player._run_instrument(1, {}, threading.Event(), {})
    assert len(player._tap.writes) == 1 and len(out.writes) == 3
    assert ('graph', 'taps', RATE, None) not in log  # no graph_consume attribute: not called


def test_run_instrument_failure_mid_run_reports_error_then_stopped(rig):
    log = []
    player, out = instrument_player(rig, log, InstrumentPlugin(log), fail_at=2)
    player._mode = 'instrument'
    started, result = threading.Event(), {}
    player._run_instrument(1, {}, started, result)
    assert result == {'error': "Couldn't start the instrument sound: device lost"}
    assert names(rig.events) == ['instrument_started', 'instrument', 'error', 'instrument_stopped']
    assert rig.events[2][1] == {'message': result['error']}
    assert log[-3:] == [('midi.listen', False), 'out.close', 'tap.idle']
    assert player._mode is None and player.stream_info is None and started.is_set()


def test_run_instrument_open_failure_and_superseded_start(rig):
    log = []
    player = make_player(log, InstrumentPlugin(log), open_error=ValueError('no device'))
    player._mode = 'instrument'
    started, result = threading.Event(), {}
    player._run_instrument(1, {}, started, result)
    assert result == {'error': "Couldn't start the instrument sound: no device"}
    assert names(rig.events) == ['instrument_stopped'] and started.is_set() and player._mode is None
    assert rig.calls == ['com_init', ('normal', None), ('com_done', 'com')]
    # Superseded between opening and starting: closed, nothing said, nothing started.
    log, rig.events[:] = [], []
    player, out = instrument_player(rig, log, InstrumentPlugin(log))
    player._gen = 2
    player._run_instrument(1, {}, threading.Event(), {})
    assert log == [('open', False, None), ('midi.listen', False), 'out.close'] and rig.events == []


# ---------- Player._run_signal ----------

class FakeSynth:
    made = []

    def __init__(self, prepared, rate):
        self.prepared, self.rate = prepared, rate
        self.frames, self.clipped, self.updates, self.reads = 0, False, [], 0
        FakeSynth.made.append(self)

    def update(self, prepared):
        self.updates.append(prepared)

    def read(self, block):
        self.reads += 1
        self.frames += block
        self.clipped = self.reads == 2
        return np.full((2, block), 0.1 * self.reads, np.float32)


class SignalPlugin:
    accepts_midi = True

    def __init__(self, log, graph=True):
        self.log = log
        if graph:
            self.graph_taps = 'taps'
            self.graph_consume = lambda taps, sound, rate, at: log.append(('graph', taps, rate, at))

    def reset(self):
        self.log.append('reset')


def signal_player(rig, monkeypatch, log, plugin, through_error=None, **out_kw):
    import app.signal_stream
    FakeSynth.made = []
    monkeypatch.setattr(app.signal_stream, 'SignalStream', FakeSynth)
    player = make_player(log, plugin)
    out = player._fake_out = FakeOut(log, player, **out_kw)
    player._signal_patch = 'patch-1'
    player._tap = FakeTap(log)
    second_tap = FakeTap(log, 'tap2')
    blocks = []

    def through(before, rate, events, bypass):
        blocks.append(len(blocks) + 1)
        log.append(('through', rate, events[0][1], bypass))
        if through_error and len(blocks) == through_error:
            raise RuntimeError('plugin crashed')
        if len(blocks) == 1:
            player._tap = second_tap  # the "tap" command arrives while it plays
            player._signal_patch = 'patch-2'  # new parameters: synth.update next block
            player.bypass = True
        return before * 2
    player._through = through
    return player, out, second_tap


def test_run_signal_order_patch_update_tap_switch_reports_and_release(rig, monkeypatch):
    log = []
    player, out, tap2 = signal_player(rig, monkeypatch, log, SignalPlugin(log), stop_after=3, xruns=(3,))
    tap1 = player._tap
    started, result = threading.Event(), {}
    player._run_signal(1, {'driver': 'wasapi'}, started, result)
    synth = FakeSynth.made[0]
    assert (synth.prepared, synth.rate, synth.updates) == ('patch-1', RATE, ['patch-2'])
    assert log == [('open', False, 'wasapi'), 'reset', ('tap.start', RATE, analysis_tap.SIGNAL, True), 'out.start',
                   ('midi.listen', True),
                   'midi.drain', ('through', RATE, 1, False), ('graph', 'taps', RATE, None),
                   ('tap2.start', RATE, analysis_tap.SIGNAL, True), ('tap2.write', 1), ('tone', RATE), ('out.write', 1),
                   'midi.drain', ('through', RATE, 2, True), ('graph', 'taps', RATE, None), ('tap2.write', 2),
                   ('tone', RATE), ('out.write', 2),
                   'midi.drain', ('through', RATE, 3, True), ('graph', 'taps', RATE, None), ('tap2.write', 3),
                   ('tone', RATE), ('out.write', 3),
                   ('out.write', 4),  # the 4 ms release of the last sample
                   'out.close', ('midi.listen', False)]
    assert tap1.writes == [] and player._tap is tap2 and len(tap2.writes) == 3
    np.testing.assert_allclose(tap2.writes[0][0], np.full((2, BLOCK), 0.1), rtol=1e-6)
    np.testing.assert_allclose(tap2.writes[0][1], np.full((2, BLOCK), 0.2), rtol=1e-6)
    np.testing.assert_allclose(out.writes[0], np.full((BLOCK, 2), (0.2 + 1) * 0.5), rtol=1e-6)
    last = (0.6 + 1) * 0.5
    np.testing.assert_allclose(out.writes[3], (last * np.linspace(1, 0, 4))[:, None].repeat(2, axis=1), rtol=1e-6)
    assert result == {} and started.is_set()
    assert names(rig.events) == ['signal_started', 'signal', 'signal']
    assert rig.events[0][1] == {'audio': INFO, 'note': 'fell back'}
    first, second = rig.events[1][1], rig.events[2][1]
    assert first == {'frames_out': BLOCK, 'rate': RATE, 'peak_out': pytest.approx(0.2), 'rms': pytest.approx(0.2),
                     'clipped': False, 'xruns': 0, 'latency_ms': 2.0}
    # Block 2's synth clipped; the accumulators restart after each report.
    assert second['clipped'] is True and second['peak_out'] == pytest.approx(0.4) and second['rms'] == pytest.approx(0.4)
    assert second['frames_out'] == 2 * BLOCK
    assert rig.calls == ['com_init', 'boost', ('normal', 'boost'), ('com_done', 'com')]
    assert player.stream_info == INFO


def test_run_signal_clipped_when_peak_exceeds_one_and_tap_failure_dropped(rig, monkeypatch):
    log = []
    player, out, tap2 = signal_player(rig, monkeypatch, log, SignalPlugin(log, graph=False), stop_after=3)
    tap2.fail_on = (1,)
    player._through = lambda before, rate, events, bypass: before * 20
    player._tap = tap2  # unchanged tap: no restart
    player._run_signal(1, {}, threading.Event(), {})
    assert len(tap2.writes) == 1 and ('tap2.start', RATE, analysis_tap.SIGNAL, True) in log
    assert log.count(('tap2.start', RATE, analysis_tap.SIGNAL, True)) == 1
    assert rig.events[1][1]['clipped'] is True and rig.events[1][1]['peak_out'] == pytest.approx(2.0)


def test_run_signal_failure_mid_run_reports_and_stops_without_release(rig, monkeypatch):
    log = []
    player, out, tap2 = signal_player(rig, monkeypatch, log, SignalPlugin(log), through_error=2)
    player._mode = 'signal'
    started, result = threading.Event(), {}
    player._run_signal(1, {}, started, result)
    assert result == {'error': "Couldn't play the signal: plugin crashed"}
    assert names(rig.events) == ['signal_started', 'signal', 'error', 'signal_stopped']
    assert len(out.writes) == 1  # no release write after a failure
    assert log[-3:] == ['out.close', ('midi.listen', False), 'tap2.idle']
    assert player._mode is None and player.stream_info is None


def test_run_signal_open_failure_and_superseded_start(rig, monkeypatch):
    import app.signal_stream
    monkeypatch.setattr(app.signal_stream, 'SignalStream', FakeSynth)
    log = []
    player = make_player(log, SignalPlugin(log), open_error=OSError('busy'))
    player._mode, player._tap = 'signal', FakeTap(log)
    started, result = threading.Event(), {}
    player._run_signal(1, {}, started, result)
    assert result == {'error': "Couldn't play the signal: busy"}
    assert names(rig.events) == ['signal_stopped'] and started.is_set()
    assert log == [('open', False, None), ('midi.listen', False), 'tap.idle']
    log[:], rig.events[:] = [], []
    player, out, _ = signal_player(rig, monkeypatch, log, SignalPlugin(log))
    player._gen = 5
    player._run_signal(1, {}, threading.Event(), {})
    assert log == [('open', False, None), 'out.close', ('midi.listen', False)] and rig.events == []
    assert FakeSynth.made == []


# ---------- Player._render_live ----------

class Clock:
    def __init__(self):
        self.mono = 0.0
        self.perf = 0.0

    def monotonic(self):
        return self.mono

    def perf_counter(self):
        return self.perf


class LiveQueue:
    def __init__(self, log, stop_after, room=()):
        self.log, self.stop_after, self.room = log, stop_after, list(room)
        self.epoch, self.closed, self.target, self.starves = 7, False, 100, 0
        self.puts = []

    def wait_room(self, timeout):
        self.log.append(('wait_room', timeout))
        return self.room.pop(0) if self.room else True

    def set_target(self, value):
        self.log.append(('set_target', value))
        self.target = value

    def note_render(self, dt, n):
        self.log.append(('note_render', round(dt, 6), n))

    def grow(self, n):
        self.log.append(('grow', n))
        self.target = 300  # Auto grew it for the gap

    def put(self, chunk, epoch):
        self.puts.append((chunk, epoch))
        self.log.append(('put', epoch, bool(chunk.end)))
        if len(self.puts) == self.stop_after:
            self.closed = True


class LiveBuffer:
    def __init__(self, log, clock, script):
        self.log, self.clock, self.script = log, clock, list(script)

    def take(self, block):
        data, now = self.script.pop(0)
        self.clock.mono = now
        self.log.append(('take', block, None if data is None else float(data[0, 0])))
        return data

    def wait(self, seconds):
        self.log.append(('buffer.wait', seconds))


def block_of(value):
    return np.full((2, BLOCK), value, np.float32)


def live_rig(monkeypatch, rig, script, stop_after, graph=True, room=(), dts=None, bypass_at=None, error_at=None):
    log, clock = [], Clock()
    monkeypatch.setattr(hw, 'time', clock)
    plugin = SimpleNamespace(accepts_midi=True)
    if graph:
        plugin.graph_taps = (block_of(9), None)
    player = make_player(log, plugin)
    queue, buffer = LiveQueue(log, stop_after, room), LiveBuffer(log, clock, script)
    renders, dts = [], list(dts or [])

    def through(data, rate, events, bypass):
        renders.append(len(renders) + 1)
        log.append(('through', float(data[0, 0]), events[0][1], bypass))
        if error_at == len(renders):
            raise RuntimeError('boom')
        if bypass_at == len(renders):
            player.bypass = True
        clock.perf += dts.pop(0) if dts else 0.0
        return data * 2
    player._through = through
    # Resampling now happens in the feeder, ahead of the plugin; at equal rates it only takes blocks.
    feeder = SimpleNamespace(take_block=lambda slew_limit: buffer.take(BLOCK))
    return SimpleNamespace(log=log, clock=clock, player=player, queue=queue, buffer=buffer, feeder=feeder)


def test_render_live_gap_silence_target_restore_grow_and_chunks(monkeypatch, rig):
    script = [(block_of(1), 0.0), (None, 0.1), (None, 0.6), (block_of(2), 0.7), (None, 0.8), (block_of(3), 0.9)]
    r = live_rig(monkeypatch, rig, script, stop_after=4, room=[False], dts=[0.0, 0.1, 0.0, 0.0], bypass_at=3)
    r.player._render_live(1, r.queue, r.buffer, r.feeder, RATE, BLOCK)
    idle = ('buffer.wait', BLOCK / RATE)
    assert r.log == [
        ('wait_room', 0.05),  # no room: nothing taken
        ('wait_room', 0.05), ('take', BLOCK, 1.0), 'midi.drain', ('through', 1.0, 1, False), ('note_render', 0.0, BLOCK),
        ('put', 7, False),
        ('wait_room', 0.05), ('take', BLOCK, None), idle,  # input stopped: wait, still within LIVE_IDLE_S
        ('wait_room', 0.05), ('take', BLOCK, None), 'midi.drain', ('through', 0.0, 2, False), ('note_render', 0.1, BLOCK),
        ('grow', 204), ('put', 7, False),  # silence through the plugin; a slow block grows the target
        ('wait_room', 0.05), ('take', BLOCK, 2.0), ('set_target', 100),  # input back after a real gap: undo Auto
        'midi.drain', ('through', 2.0, 3, False), ('note_render', 0.0, BLOCK), ('put', 7, False),
        ('wait_room', 0.05), ('take', BLOCK, None), idle,  # a short gap: the target before it is remembered...
        ('wait_room', 0.05), ('take', BLOCK, 3.0),  # ...but input came back within LIVE_IDLE_S: no restore
        'midi.drain', ('through', 3.0, 4, True), ('note_render', 0.0, BLOCK), ('put', 7, False),
    ]
    chunks = [c for c, _ in r.queue.puts]
    np.testing.assert_array_equal(chunks[0].sound, block_of(2))
    np.testing.assert_array_equal(chunks[0].before, block_of(1))
    np.testing.assert_array_equal(chunks[1].before, np.zeros((2, BLOCK)))
    np.testing.assert_array_equal(chunks[0].device, chunks[0].sound)
    assert chunks[3].bypass and not chunks[2].bypass
    np.testing.assert_array_equal(chunks[3].before, block_of(3))
    assert all(c.at is None and c.n == BLOCK for c in chunks)
    taps = chunks[0].graph_taps
    assert taps[1] is None and taps[0] is not r.player.plugin.graph_taps[0]
    np.testing.assert_array_equal(taps[0], block_of(9))
    drained = r.player.midi.drained
    assert len(drained) == 4 and all(drained[i + 1][1] == drained[i][0] for i in range(3))
    assert rig.calls == ['com_init', 'boost', ('normal', 'boost'), ('com_done', 'com')] and rig.events == []


def test_render_live_bypassed_before_is_the_input_block_itself(monkeypatch, rig):
    data = block_of(4)
    r = live_rig(monkeypatch, rig, [(data, 0.0)], stop_after=1, graph=False)
    r.player.bypass = True
    r.player._render_live(1, r.queue, r.buffer, r.feeder, RATE, BLOCK)
    chunk = r.queue.puts[0][0]
    assert chunk.before is data and chunk.graph_taps is None
    np.testing.assert_array_equal(chunk.device, chunk.sound)


def test_render_live_generation_change_and_closed_queue_stop_before_rendering(monkeypatch, rig):
    r = live_rig(monkeypatch, rig, [(block_of(1), 0.0)], stop_after=1)
    r.buffer.take = lambda block: (setattr(r.player, '_gen', 2), r.log.append('take'), block_of(1))[2]
    r.player._render_live(1, r.queue, r.buffer, r.feeder, RATE, BLOCK)
    assert r.log == [('wait_room', 0.05), 'take'] and r.queue.puts == []
    r = live_rig(monkeypatch, rig, [], stop_after=1)
    r.queue.closed = True
    r.player._render_live(1, r.queue, r.buffer, r.feeder, RATE, BLOCK)
    assert r.log == []


def test_render_live_failure_reports_and_queues_end(monkeypatch, rig):
    r = live_rig(monkeypatch, rig, [(block_of(1), 0.0)], stop_after=5, error_at=1)
    r.queue.epoch = 3
    r.player._render_live(1, r.queue, r.buffer, r.feeder, RATE, BLOCK)
    assert rig.events == [('error', {'message': "Couldn't play the browser's audio: boom"})]
    (chunk, epoch), = r.queue.puts
    assert chunk.end and epoch == 3
    assert rig.calls == ['com_init', 'boost', ('normal', 'boost'), ('com_done', 'com')]


# ---------- _load_vst3 (VEXT's own host is the only VST3 route) ----------

BIN = 'C:/p/Bundle.vst3/x.vst3'


def vst3_rig(monkeypatch, binary=BIN, arches=(), shell_names=(), pick='Chosen', build=None, has_editor=True):
    from app.hosting import deps, vst3, waves, win_editor
    log = []
    monkeypatch.setattr(deps, 'vst3_binary', lambda path: log.append(('binary', path)) or binary)
    monkeypatch.setattr(deps, 'bundle_arches', lambda path: list(arches))
    monkeypatch.setattr(deps, 'wrong_arch', lambda path: None)
    monkeypatch.setattr(waves, 'pick', lambda bundle, names: log.append(('pick', bundle, list(names))) or pick)
    monkeypatch.setattr(hw, '_shell_names', lambda shell, cache: log.append(('shell', shell, cache)) or list(shell_names))
    monkeypatch.setattr(win_editor, 'MainThread', lambda: 'MT')

    class Plugin:
        name = 'Plugin name'

        def __init__(self, path, main, rate, block, hint=None, name=None):
            log.append(('plugin', path, main, rate, block, hint, name))
            if build is not None:
                raise build
            self.has_editor = has_editor

        def close(self):
            log.append('close')
    monkeypatch.setattr(vst3, 'Vst3Plugin', Plugin)
    return log


def vst3_opts(**kw):
    return {'name': None, 'waves': None, 'cache': None, 'hint': None, **kw}


@pytest.mark.parametrize('arches, code', [(['x86-win'], 'bitness'), (['x86_64-win-bad'], 'damaged')])
def test_load_vst3_bundle_without_binary(monkeypatch, arches, code):
    log = vst3_rig(monkeypatch, binary=None, arches=arches)
    with pytest.raises(hw.LoadError) as caught:
        hw._load_vst3('C:/p/Bundle.vst3', vst3_opts(), 48000, 1024)
    assert caught.value.code == code and log == [('binary', 'C:/p/Bundle.vst3')]


def test_load_vst3_plain_success_names_and_hint(monkeypatch):
    log = vst3_rig(monkeypatch)
    plugin, main, fmt, name = hw._load_vst3('B', vst3_opts(name='Named', hint='H'), 96000, 256)
    assert (main, fmt, name) == ('MT', 'VST3', 'Plugin name')
    assert log[-1] == ('plugin', BIN, 'MT', 96000, 256, 'H', 'Named')


def test_load_vst3_waves_pick_and_not_licensed(monkeypatch):
    log = vst3_rig(monkeypatch, shell_names=['A', 'B'], pick='B')
    hw._load_vst3('B', vst3_opts(waves='Bundle', cache='C:/cache'), 48000, 1024)
    assert log[1:4] == [('shell', BIN, 'C:/cache'), ('pick', 'Bundle', ['A', 'B']),
                        ('plugin', BIN, 'MT', 48000, 1024, None, 'B')]
    vst3_rig(monkeypatch, shell_names=['A', 'B', 'C'], pick=None)
    with pytest.raises(hw.LoadError) as caught:
        hw._load_vst3('B', vst3_opts(waves='Gone'), 48000, 1024)
    assert caught.value.code == 'not_licensed' and "doesn't offer 'Gone'" in str(caught.value)
    assert 'lists 3 plugins' in str(caught.value)


@pytest.mark.parametrize('error, code', [
    (RuntimeError("the plugin's component didn't initialize"), 'refused'),
    (RuntimeError('the plugin has no audio input or output'), 'bus_layout'),
    (RuntimeError('boom'), 'failed'),
])
def test_load_vst3_failures_are_explained(monkeypatch, error, code):
    vst3_rig(monkeypatch, build=error)
    with pytest.raises(hw.LoadError) as caught:
        hw._load_vst3('B', vst3_opts(), 48000, 1024)
    assert caught.value.code == code and caught.value.__suppress_context__


def test_load_vst3_windows_load_error_is_classified(monkeypatch):
    error = OSError(0, 'bad image')
    error.winerror = 193
    vst3_rig(monkeypatch, build=error)
    from app.hosting import vst2
    monkeypatch.setattr(vst2, 'describe_load_error', lambda binary, e: 'it is 32-bit')
    with pytest.raises(hw.LoadError) as caught:
        hw._load_vst3('B', vst3_opts(), 48000, 1024)
    assert (caught.value.code, str(caught.value)) == ('bitness', 'it is 32-bit')


def test_load_vst3_without_editor_closes_and_refuses(monkeypatch):
    log = vst3_rig(monkeypatch, has_editor=False)
    with pytest.raises(hw.LoadError) as caught:
        hw._load_vst3('B', vst3_opts(), 48000, 1024)
    assert caught.value.code == 'no_editor' and log[-1] == 'close'


# ---------- _load ----------

def load_rig(monkeypatch, tmp_path, ctor=None, has_editor=True, close_error=False, wrong_arch=None):
    from app.hosting import clap, deps, vst2, waves, win_editor
    log = []
    path = tmp_path / 'plugin.dll'
    path.write_bytes(b'')
    monkeypatch.setattr(hw, '_add_dll_dirs', lambda p: log.append(('dll_dirs', p)))
    monkeypatch.setattr(deps, 'wrong_arch', lambda p: log.append(('arch', p)) or wrong_arch)
    monkeypatch.setattr(win_editor, 'MainThread', lambda: log.append('main_thread') or 'MT')
    monkeypatch.setattr(waves, 'pick', lambda bundle, names: ('picked', bundle, tuple(names)))

    class Plugin:
        def __init__(self, kind, *args, **kwargs):
            log.append((kind, args, kwargs))
            if ctor is not None:
                raise ctor
            self.has_editor = has_editor
            self.name = f'{kind} name'
            self.kwargs = kwargs

        def close(self):
            log.append('close')
            if close_error:
                raise RuntimeError('close failed')
    monkeypatch.setattr(clap, 'ClapPlugin', lambda *a, **k: Plugin('clap', *a, **k))
    monkeypatch.setattr(vst2, 'Vst2Plugin', lambda *a, **k: Plugin('vst2', *a, **k))
    return log, str(path)


def load_opts(**kw):
    return {'format': None, 'name': None, 'hint': None, 'waves': None, 'rate': None, 'block': None, **kw}


def test_load_missing_file(monkeypatch, tmp_path):
    log, _ = load_rig(monkeypatch, tmp_path)
    with pytest.raises(hw.LoadError) as caught:
        hw._load(str(tmp_path / 'gone.dll'), load_opts())
    assert caught.value.code == 'missing' and log == []


def test_load_clap_and_vst2_constructors_rates_and_names(monkeypatch, tmp_path):
    log, path = load_rig(monkeypatch, tmp_path)
    plugin, main_thread, fmt, name = hw._load(path, load_opts(format='clap', name='', hint='H', rate='44100', block='256'))
    assert (main_thread, fmt, name) == ('MT', 'CLAP', 'clap name')
    assert log == [('dll_dirs', path), ('arch', path), 'main_thread',
                   ('clap', (path, 'MT', 44100, 256), {'plugin_name': None, 'hint': 'H'})]
    log[:] = []
    plugin, _, fmt, _ = hw._load(path, load_opts(name='Shell Item'))  # .dll: VST2 by extension
    assert fmt == 'VST2' and log[-1] == ('vst2', (path, 'MT', 48000, 1024), {'shell_name': 'Shell Item'})
    plugin, _, _, _ = hw._load(path, load_opts(format='VST2', waves='Bundle', name='ignored'))
    choose = plugin.kwargs['shell_name']
    assert callable(choose) and choose(['a', 'b']) == ('picked', 'Bundle', ('a', 'b'))


def test_load_vst2_wrong_arch_before_main_thread(monkeypatch, tmp_path):
    log, path = load_rig(monkeypatch, tmp_path, wrong_arch='32-bit plugin')
    with pytest.raises(hw.LoadError) as caught:
        hw._load(path, load_opts())
    assert (caught.value.code, str(caught.value)) == ('bitness', '32-bit plugin') and 'main_thread' not in log


@pytest.mark.parametrize('error, code, text', [
    (RuntimeError('a 32-bit DLL'), 'bitness', 'a 32-bit DLL'),
    (RuntimeError('missing DLL foo'), 'missing_dll', 'missing DLL foo'),
    (RuntimeError('not licensed'), 'not_licensed', 'not licensed'),
    (RuntimeError('crashed'), 'failed', 'crashed'),
    (KeyError(), 'failed', 'KeyError'),
])
def test_load_vst2_constructor_errors_are_classified(monkeypatch, tmp_path, error, code, text):
    _, path = load_rig(monkeypatch, tmp_path, ctor=error)
    with pytest.raises(hw.LoadError) as caught:
        hw._load(path, load_opts())
    assert (caught.value.code, str(caught.value)) == (code, text)
    assert caught.value.__suppress_context__ and caught.value.__cause__ is None


def test_load_vst2_load_error_passes_through_and_no_editor_closes(monkeypatch, tmp_path):
    original = hw.LoadError('shell_empty', 'no plugins')
    _, path = load_rig(monkeypatch, tmp_path, ctor=original)
    with pytest.raises(hw.LoadError) as caught:
        hw._load(path, load_opts(format='CLAP'))
    assert caught.value is original
    for close_error in (False, True):
        log, path = load_rig(monkeypatch, tmp_path, has_editor=False, close_error=close_error)
        with pytest.raises(hw.LoadError) as caught:
            hw._load(path, load_opts())
        assert caught.value.code == 'no_editor' and str(caught.value) == hw.NO_EDITOR_REASON and log[-1] == 'close'


def test_load_vst3_goes_through_the_native_host_only(monkeypatch, tmp_path):
    path = tmp_path / 'fx.vst3'
    path.write_bytes(b'')
    log = []
    monkeypatch.setattr(hw, '_add_dll_dirs', lambda p: log.append('dll_dirs'))
    monkeypatch.setattr(hw, '_load_vst3', lambda *a: log.append(('vst3', a)) or 'native result')
    opts = load_opts(rate=96000, block=128)
    assert hw._load(str(path), opts) == 'native result'
    assert log == ['dll_dirs', ('vst3', (str(path), opts, 96000, 128))]
    assert not hasattr(hw, '_MonoAdapter') and 'vst3_route' not in hw._options([])


# ---------- _capture_server ----------

class InlineThread:
    """Runs its target on start(): the capture server's threads become one deterministic sequence."""
    log = None
    alive = False

    def __init__(self, target, args=(), daemon=None):
        self.target, self.args = target, args

    def start(self):
        InlineThread.log.append(('thread', self.target.__name__))
        self.target(*self.args)

    def join(self, timeout=None):
        InlineThread.log.append(('join', self.target.__name__, timeout))

    def is_alive(self):
        return InlineThread.alive


def capture_rig(monkeypatch, requests, chosen='Chosen', show_error=None, hook=None):
    from app.hosting import deps, vst3, waves, win_editor
    log, events = [], []
    InlineThread.log, InlineThread.alive = log, False
    lines = [r if isinstance(r, str) else json.dumps(r) for r in requests]
    monkeypatch.setattr(sys, 'stdin', io.StringIO('\n'.join(lines) + '\n'))
    monkeypatch.setattr(hw, 'threading', SimpleNamespace(Thread=InlineThread, Event=threading.Event))
    monkeypatch.setattr(hw, 'emit', lambda event, **f: events.append((event, f)))

    def exit_now(code):
        log.append(('exit', code))
        raise Exit(code)
    monkeypatch.setattr(hw, '_exit_now', exit_now)
    monkeypatch.setattr(hw, '_add_dll_dirs', lambda p: log.append(('dll_dirs', p)))
    monkeypatch.setattr(deps, 'vst3_binary', lambda p: 'BIN')
    module = SimpleNamespace(names=['Chosen', 'Other'])
    monkeypatch.setattr(vst3, 'CaptureModule', lambda b: log.append(('module', b)) or module)
    monkeypatch.setattr(win_editor, 'MainThread', lambda: log.append('main_thread') or 'MT')
    monkeypatch.setattr(waves, 'pick', lambda bundle, names: log.append(('pick', bundle)) or chosen)
    plugins = []

    def make_plugin(path, main_thread, rate, block, hint=None, capture_module=None):
        log.append(('plugin', path, main_thread, rate, block, hint, capture_module is module))
        plugin = SimpleNamespace(name=f'P{len(plugins) + 1}', is_instrument=False)

        def show_editor(done):
            log.append(('show', plugin.name, done.is_set()))
            if show_error:
                raise show_error
        plugin.show_editor = show_editor
        plugins.append(plugin)
        return plugin
    monkeypatch.setattr(vst3, 'Vst3Plugin', make_plugin)
    editors, holds = [], []

    def make_editor():
        editors.append(SimpleNamespace(owner=None))
        return editors[-1]

    def make_hold():
        hold = SimpleNamespace(_hook=hook, active=True, stop_own_hook=lambda: None)
        hold.start = lambda forever=False: log.append(('hold.start', forever))
        holds.append(hold)
        return hold
    monkeypatch.setattr(hw, '_Editor', make_editor)
    monkeypatch.setattr(hw, '_Hold', make_hold)
    monkeypatch.setattr(hw, '_editor', hw._editor)
    monkeypatch.setattr(hw, '_hold', hw._hold)
    monkeypatch.setattr(hw, '_user32', SimpleNamespace(UnhookWindowsHookEx=lambda h: log.append(('unhook', h))))
    monkeypatch.setattr(hw, '_watch_loading', lambda done: log.append(('watch_loading', done.is_set())))

    def watch_editor(done):
        log.append(('watch_editor', hw._editor is editors[-1], hw._hold is holds[-1]))
    monkeypatch.setattr(hw, '_watch_editor', watch_editor)

    def auto_capture(path, done, screen):
        log.append(('auto_capture', path, screen))
        done.set()
    monkeypatch.setattr(hw, '_auto_capture', auto_capture)
    monkeypatch.setattr(hw, '_release', lambda plugin, mt: log.append(('release', plugin.name, mt)))
    return SimpleNamespace(log=log, events=events, plugins=plugins, editors=editors, holds=holds)


LOAD = {'cmd': 'load', 'path': 'C:/W/WaveShell.vst3',
        'args': ['--format', 'VST3', '--waves', 'Bundle', '--capture', 'C:/out.png']}


def test_capture_server_two_editors_one_module_anchor_then_release(monkeypatch):
    second = {**LOAD, 'path': 'c:/w/waveshell.vst3', 'args': LOAD['args'] + ['--capture-screen']}
    r = capture_rig(monkeypatch, ['not json', {'cmd': 'status'}, LOAD, second, {'cmd': 'quit'}], hook='HOOK')
    with pytest.raises(Exit) as caught:
        hw._capture_server()
    assert caught.value.code == 0

    def session(n, screen, first):
        steps = [('hold.start', True), ('thread', '<lambda>'), ('watch_loading', False)]
        if first:
            steps += [('dll_dirs', LOAD['path'] if n == 1 else second['path']), ('module', 'BIN'), 'main_thread']
        steps += [('pick', 'Bundle'),
                  ('plugin', LOAD['path'] if n == 1 else second['path'], 'MT', 48000, 1024, 'Chosen', True),
                  ('join', '<lambda>', 2), ('thread', 'watch_editor'), ('watch_editor', True, True),
                  ('thread', 'auto_capture'), ('auto_capture', 'C:/out.png', screen), ('show', f'P{n}', True),
                  ('join', 'auto_capture', 5), ('join', 'watch_editor', 2), ('unhook', 'HOOK')]
        if not first:
            steps.append(('release', 'P2', 'MT'))
        return steps
    assert r.log == [*session(1, False, True), *session(2, True, False), ('exit', 0)]
    assert names(r.events) == ['ready', 'loaded', 'capture_ready', 'loaded', 'capture_ready']
    assert r.events[0][1]['capture_server'] is True
    loaded = r.events[1][1]
    assert {k: loaded[k] for k in ('name', 'format', 'plugin_name', 'is_instrument', 'accepts_midi', 'shell_reused')} \
        == {'name': 'P1', 'format': 'VST3', 'plugin_name': 'Chosen', 'is_instrument': False, 'accepts_midi': False,
            'shell_reused': False}
    assert isinstance(loaded['load_s'], float) and r.events[3][1]['shell_reused'] is True
    # Each request rebinds the module's _editor / _hold; the editor owner is cleared after each session.
    assert hw._editor is r.editors[-1] and hw._hold is r.holds[-1] and len(r.editors) == 2
    assert all(e.owner is None for e in r.editors) and all(h._hook is None and not h.active for h in r.holds)


@pytest.mark.parametrize('request_args', [
    ['--format', 'VST3', '--capture', 'x.png'],  # no --waves
    ['--format', 'VST3', '--waves', 'B'],  # no --capture
    ['--format', 'VST2', '--waves', 'B', '--capture', 'x.png'],
])
def test_capture_server_rejects_other_requests(monkeypatch, request_args):
    r = capture_rig(monkeypatch, [{**LOAD, 'args': request_args}])
    with pytest.raises(Exit) as caught:
        hw._capture_server()
    assert caught.value.code == 1 and r.log == [('exit', 1)]
    assert r.events[-1] == ('error', {'code': 'format', 'message': 'A capture server accepts only one VST3 WaveShell.'})


def test_capture_server_rejects_a_second_shell_after_the_first(monkeypatch):
    r = capture_rig(monkeypatch, [LOAD, {**LOAD, 'path': 'C:/W/Other.vst3'}])
    with pytest.raises(Exit) as caught:
        hw._capture_server()
    assert caught.value.code == 1 and names(r.events) == ['ready', 'loaded', 'capture_ready', 'error']


def test_capture_server_load_and_editor_failures_exit(monkeypatch):
    r = capture_rig(monkeypatch, [LOAD], chosen=None)
    with pytest.raises(Exit):
        hw._capture_server()
    assert r.events[-1] == ('error', {'code': 'not_licensed', 'message': 'the WaveShell does not offer the requested plugin'})
    assert r.log[-1] == ('exit', 1) and not any(x[0] == 'plugin' for x in r.log if isinstance(x, tuple))
    r = capture_rig(monkeypatch, [LOAD], show_error=RuntimeError('editor crashed'))
    with pytest.raises(Exit):
        hw._capture_server()
    assert r.events[-1] == ('error', {'code': 'failed', 'message': 'its editor failed: editor crashed'})
    assert r.log[-2:] == [('show', 'P1', True), ('exit', 1)]
    r = capture_rig(monkeypatch, [LOAD])
    InlineThread.alive = True
    with pytest.raises(Exit):
        hw._capture_server()
    assert r.log[-3:] == [('join', 'auto_capture', 5), ('join', 'watch_editor', 2), ('exit', 1)]
    assert names(r.events) == ['ready', 'loaded']


def test_capture_server_eof_exits_cleanly(monkeypatch):
    r = capture_rig(monkeypatch, [])
    with pytest.raises(Exit) as caught:
        hw._capture_server()
    assert caught.value.code == 0 and names(r.events) == ['ready']


# ---------- _run ----------

class RecordingThread:
    log = None

    def __init__(self, target, args=(), daemon=None):
        self.target, self.args, self.daemon = target, args, daemon

    def start(self):
        RecordingThread.log.append(('thread', self.target.__name__, self.args, self.daemon))


def named_noop(name):
    def fake(*args):
        return None
    fake.__name__ = name
    return fake


def run_rig(monkeypatch, plugin, main_thread=None, fmt='VST3', load_error=None):
    from app.hosting import win_editor
    log, events = [], []
    RecordingThread.log = log
    monkeypatch.setattr(hw, 'threading', SimpleNamespace(Thread=RecordingThread, Event=threading.Event))
    monkeypatch.setattr(hw.sys, 'setswitchinterval', lambda v: log.append(('switch', v)))
    monkeypatch.setattr(hw, 'emit', lambda event, **f: events.append((event, f)))

    def exit_now(code):
        log.append(('exit', code))
        raise Exit(code)
    monkeypatch.setattr(hw, '_exit_now', exit_now)

    def load(path, opts):
        log.append(('load', path))
        if load_error is not None:
            raise load_error
        return plugin, main_thread, fmt, 'Chosen'
    monkeypatch.setattr(hw, '_load', load)
    for name in ('_watch_loading', '_capture_commands', '_watch_editor', '_auto_capture', '_report_midi', '_commands'):
        monkeypatch.setattr(hw, name, named_noop(name))
    monkeypatch.setattr(hw, '_release', lambda p, mt: log.append(('release', mt)))
    monkeypatch.setattr(hw, '_hold', SimpleNamespace(start=lambda forever=False: log.append(('hold.start', forever))))
    monkeypatch.setattr(hw, '_space', SimpleNamespace(start=lambda: log.append('space.start')))
    editor = SimpleNamespace(owner=None, ready=threading.Event())
    monkeypatch.setattr(hw, '_editor', editor)
    monkeypatch.setattr(win_editor, 'MainThread', lambda: log.append('dispatcher') or 'DISPATCH')
    monkeypatch.setattr(hw, '_LiveInput', lambda: log.append('live_input') or SimpleNamespace(port=5555, key='k'))
    return SimpleNamespace(log=log, events=events, editor=editor)


def run_opts(**kw):
    return {'capture': None, 'probe': False, 'hidden': False, 'capture_screen': False, 'graph': False,
            **kw}


def thread_names(log):
    return [x[1] for x in log if isinstance(x, tuple) and x[0] == 'thread']


@pytest.mark.parametrize('error, code', [(hw.LoadError('bitness', '32-bit'), 'bitness'), (OSError('io'), 'failed')])
def test_run_load_failure_reports_and_exits(monkeypatch, error, code):
    r = run_rig(monkeypatch, None, load_error=error)
    with pytest.raises(Exit) as caught:
        hw._run('P', run_opts())
    assert caught.value.code == 1
    assert r.events == [('error', {'message': f"Can't open this plugin: {error}", 'code': code}), ('closed', {})]
    assert r.log[:3] == [('switch', 0.001), ('thread', '_watch_loading', r.log[1][2], True), ('load', 'P')]
    assert r.log[1][2][0].is_set()  # loading was set before reporting


def test_run_probe_effect_processes_silence(monkeypatch):
    calls = []
    plugin = lambda data, rate: calls.append((data.shape, data.dtype, float(abs(data).max()), rate))
    r = run_rig(monkeypatch, plugin, fmt='VST2')
    with pytest.raises(Exit) as caught:
        hw._run('P', run_opts(probe=True))
    assert caught.value.code == 0 and calls == [((2, 4800), np.float32, 0.0, 48000)]
    probed = r.events[0][1]
    assert names(r.events) == ['probed', 'closed']
    assert {k: probed[k] for k in ('ok', 'format', 'plugin_name', 'is_instrument', 'has_editor')} == \
        {'ok': True, 'format': 'VST2', 'plugin_name': 'Chosen', 'is_instrument': False, 'has_editor': True}
    assert isinstance(probed['load_s'], float) and ('hold.start', True) not in r.log


def test_run_probe_effect_failure_and_instrument_render(monkeypatch):
    def fail(data, rate):
        raise RuntimeError('denormal storm')
    broken = type('Broken', (), {'__call__': lambda self, d, rt: fail(d, rt), 'has_editor': False})()
    r = run_rig(monkeypatch, broken)
    with pytest.raises(Exit):
        hw._run('P', run_opts(probe=True))
    assert r.events == [('error', {'message': "Can't open this plugin: processing failed (denormal storm)",
                                   'code': 'process_failed'}), ('closed', {})]
    rendered = []

    class FakePlayer:
        def __init__(self, plugin, live_input):
            rendered.append(('player', plugin, live_input))

        def _process(self, silence, rate, events):
            rendered.append((silence.shape, rate, events))
            return np.full((2, 512), 0.25 if events else -0.5, np.float32)
    monkeypatch.setattr(hw, 'Player', FakePlayer)
    instrument = SimpleNamespace(is_instrument=True, has_editor=True)
    r = run_rig(monkeypatch, instrument)
    with pytest.raises(Exit):
        hw._run('P', run_opts(probe=True))
    assert rendered[0] == ('player', instrument, None) and len(rendered) == 31
    assert [e for _, _, e in rendered[1:]] == [[(0, b'\x90\x3c\x64')]] + [[]] * 14 + [[(0, b'\x80\x3c\x00')]] + [[]] * 14
    assert all(shape == (2, 512) and rate == 48000 for shape, rate, _ in rendered[1:])
    assert names(r.events) == ['probed', 'rendered', 'closed']
    assert r.events[0][1]['is_instrument'] is True
    assert r.events[1][1] == {'ok': True, 'peak': 0.5}

    class Crashing(FakePlayer):
        def _process(self, silence, rate, events):
            raise RuntimeError('note crashed')
    monkeypatch.setattr(hw, 'Player', Crashing)
    r = run_rig(monkeypatch, instrument)
    with pytest.raises(Exit):
        hw._run('P', run_opts(probe=True))
    assert r.events[1] == ('rendered', {'ok': False, 'message': 'note crashed'})


@pytest.mark.parametrize('show_error', [None, RuntimeError('editor died')])
def test_run_capture_job(monkeypatch, show_error):
    shown = []

    def show_editor(done):
        shown.append(done)
        if show_error:
            raise show_error
    plugin = SimpleNamespace(is_instrument=False, name='Fx', show_editor=show_editor)
    r = run_rig(monkeypatch, plugin, main_thread='MT')
    with pytest.raises(Exit) as caught:
        hw._run('P', run_opts(capture='C:/pic.png', capture_screen=1))
    assert caught.value.code == 0
    done = shown[0]
    assert done.is_set() and r.editor.owner is plugin
    assert r.log[:3] == [('switch', 0.001), ('hold.start', True), r.log[2]] and r.log[2][1] == '_watch_loading'
    assert thread_names(r.log) == ['_watch_loading', '_capture_commands', '_watch_editor', '_auto_capture']
    threads = [x for x in r.log if isinstance(x, tuple) and x[0] == 'thread']
    assert threads[1][2] == (done,) and threads[2][2] == (done,) and threads[3][2] == ('C:/pic.png', done, True)
    assert 'dispatcher' not in r.log and r.log[-2:] == [('release', 'MT'), ('exit', 0)]
    expected = ['loaded', 'error', 'closed'] if show_error else ['loaded', 'closed']
    assert names(r.events) == expected
    assert r.events[0][1] == {'is_instrument': False, 'name': 'Fx', 'format': 'VST3', 'plugin_name': 'Chosen',
                              'load_s': r.events[0][1]['load_s'], 'accepts_midi': False}
    if show_error:
        assert r.events[1] == ('error', {'code': 'failed', 'message': 'its editor failed: editor died'})


class RunPlayer:
    made = []

    def __init__(self, plugin, live_input):
        self.plugin, self.live_input = plugin, live_input
        self.is_instrument, self.accepts_midi, self.no_output = True, True, False
        self.log = []
        self.midi = SimpleNamespace(shutdown=lambda: self.log.append('midi.shutdown'))
        RunPlayer.made.append(self)

    def stop(self):
        self.log.append('stop')


@pytest.mark.parametrize('graph, hidden', [(False, True), (True, False)])
def test_run_interactive_editor_session(monkeypatch, graph, hidden):
    RunPlayer.made = []
    monkeypatch.setattr(hw, 'Player', RunPlayer)
    shown = []
    plugin = SimpleNamespace(name='Synth', show_editor=lambda close: shown.append(close))
    r = run_rig(monkeypatch, plugin, main_thread='MT', fmt='VST3')
    with pytest.raises(Exit) as caught:
        hw._run('P', run_opts(hidden=hidden, graph=graph))
    assert caught.value.code == 0
    player = RunPlayer.made[0]
    close = shown[0]
    assert close.is_set() and r.editor.ready.is_set() and player.log == ['stop', 'midi.shutdown']
    assert r.editor.owner is plugin and 'dispatcher' not in r.log
    assert (('hold.start', False) in r.log) is hidden and 'space.start' in r.log
    assert ('live_input' in r.log) is (not graph) and (player.live_input is None) is graph
    dispatcher = 'MT'
    threads = [x for x in r.log if isinstance(x, tuple) and x[0] == 'thread']
    expected = ([] if graph else ['_report_midi']) + ['_commands', '_watch_editor']
    assert [t[1] for t in threads[1:]] == expected
    assert threads[-2][2] == (plugin, player, close, None, graph, dispatcher)
    assert threads[-1][2] == (close, graph)
    if not graph:
        assert threads[1][2] == (player.midi, close)
    assert names(r.events) == ['loaded', 'closed']
    loaded = r.events[0][1]
    assert loaded == {'is_instrument': True, 'name': 'Synth', 'live_port': None if graph else 5555,
                      'live_key': None if graph else 'k', 'format': 'VST3',
                      'plugin_name': 'Chosen', 'load_s': loaded['load_s'], 'accepts_midi': True, 'no_output': False}
    assert r.log[-2:] == [('release', 'MT'), ('exit', 0)]


def test_run_interactive_editor_failure_still_cleans_up(monkeypatch):
    RunPlayer.made = []
    monkeypatch.setattr(hw, 'Player', RunPlayer)

    def show_editor(close):
        raise RuntimeError('window class')
    r = run_rig(monkeypatch, SimpleNamespace(name='X', show_editor=show_editor), main_thread='MT')
    with pytest.raises(Exit):
        hw._run('P', run_opts())
    assert names(r.events) == ['loaded', 'error', 'closed']
    assert r.events[1] == ('error', {'message': 'Editor failed: window class'})
    assert r.editor.ready.is_set() and RunPlayer.made[0].log == ['stop', 'midi.shutdown']
