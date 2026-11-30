"""Wave 5 extraction guards: synchronous fakes, no device or worker startup.

Run this file independently of test_render_ahead.py, which replaces host globals
at import time. These tests characterize the current implementation, including
unusual error/range behavior; they do not prescribe new behavior.
"""
import asyncio
import copy
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import numpy as np
import pytest
from fastapi import HTTPException
from starlette.requests import Request
from app import host_worker as hw, patcher_graph, patcher_service, plugin_host, signal_live, web


class CheckedLock:
    """Detect a moved critical-section boundary without scheduling threads."""
    def __init__(self):
        self.held = False
    def __enter__(self):
        assert not self.held
        self.held = True
        return self
    def __exit__(self, *args):
        self.held = False


def test_validate_stable_order_cycles_and_no_mutation():
    graph = patcher_graph.default_graph()
    graph['nodes'] += [{'id': key, 'kind': 'router'} for key in ('a', 'b', 'isolated')]
    graph['edges'] = [dict(id='ab', **{'from': 'a', 'to': 'b', 'type': 'audio'})]
    before = copy.deepcopy(graph)
    assert patcher_graph.validate(graph) == ['input', 'output', 'analyzer_a', 'analyzer_b', 'a', 'isolated', 'b']
    assert graph == before
    graph['edges'].append(dict(id='ba', **{'from': 'b', 'to': 'a', 'type': 'audio'}))
    with pytest.raises(ValueError, match='cannot contain cycles'):
        patcher_graph.validate(graph)


@pytest.mark.parametrize('graph,error', [
    ([], 'Unsupported graph version'), ({'version': 2}, 'Unsupported graph version'),
    ({'version': 1, 'nodes': [], 'edges': None}, 'must be arrays'),
    ({'version': 1, 'nodes': [], 'edges': []}, 'exactly one input'),
])
def test_validate_early_errors(graph, error):
    with pytest.raises(ValueError, match=error):
        patcher_graph.validate(graph)


def stereo(values):
    return np.tile(np.asarray(values, np.float32), (2, 1))


def test_align_match_merges_only_contiguous_time_and_epoch():
    align = hw._Align(10)
    align.feed(1, 7, stereo([1, 2]), stereo([11, 12]))
    align.feed(1.2, 7, stereo([3, 4]), stereo([13, 14]))
    align.feed(1.4, 8, stereo([5]))
    align.feed(None, 8, stereo([6]))
    segments = align.match(6, 0)
    assert [(s.o0, s.o1, s.at, s.epoch) for s in segments] == [(0, 4, 1, 7), (4, 5, 1.4, 8), (5, 6, None, 8)]
    np.testing.assert_array_equal(segments[0].data, stereo([1, 2, 3, 4]))
    np.testing.assert_array_equal(segments[0].sent, stereo([11, 12, 13, 14]))
    assert align.match(0, 0) == []
    # An offset into history adjusts the file time; a discontinuity must not merge.
    align = hw._Align(10)
    align.feed(2, 1, stereo([1, 2, 3]))
    align.feed(4, 1, stereo([4, 5]))
    segments = align.match(3, 0)
    assert [(s.at, s.o0, s.o1) for s in segments] == [(2.2, 0, 1), (4, 1, 3)]


def test_align_match_padding_expired_history_and_future():
    align = hw._Align(10)
    align.feed(0, 1, stereo([1, 2]))
    segments = align.match(4, 0)
    assert [(s.o0, s.o1, s.at) for s in segments] == [(0, 2, None), (2, 4, 0)]
    np.testing.assert_array_equal(segments[0].data, stereo([0, 0]))
    segments = align.match(4, -2)
    assert [(s.o0, s.o1, s.at) for s in segments] == [(0, 2, 0), (2, 4, None)]
    align._keep = 0
    align.feed(4, 2, stereo([3, 4]))
    align.feed(5, 3, stereo([5, 6]))
    segments = align.match(6, 0)
    assert segments[0].at is None
    np.testing.assert_array_equal(segments[0].data, stereo([0, 0, 0, 0]))


def queue_with(*chunks):
    queue = hw._RenderQueue(1000, 4, 4, False)
    for chunk in chunks:
        queue.put(chunk, 0)
    queue.primed = True
    return queue


def test_follow_loop_trims_all_parallel_buffers_and_rejects_old_epoch():
    data = stereo(range(10))
    chunk = hw._Chunk(data, before=data + 20, at=1, bypass=True, graph_taps=(data + 30, None))
    queue = queue_with(chunk, hw._Chunk(end=True))
    assert queue.follow_loop((.5, 1.005))
    kept = list(queue._items)
    assert len(kept) == 1 and kept[0].n == 5 and kept[0].bypass
    np.testing.assert_array_equal(kept[0].sound, data[:, :5])
    np.testing.assert_array_equal(kept[0].before, (data + 20)[:, :5])
    np.testing.assert_array_equal(kept[0].graph_taps[0], (data + 30)[:, :5])
    assert kept[0].graph_taps[1] is None
    assert (queue.frames, queue.epoch, queue.seek_to, queue.ended, queue.primed) == (5, 1, .5, False, True)
    assert not queue.put(hw._Chunk(data), 0)


def test_follow_loop_unchanged_wrap_jump_end_and_empty():
    chunk = lambda at: hw._Chunk(stereo(range(10)), at=at)
    queue = queue_with(chunk(1), chunk(.5))
    assert not queue.follow_loop((.5, 1.01))  # valid loop wrap
    assert queue.epoch == 0 and queue.frames == 20
    assert queue.follow_loop(None)  # old loop's jump no longer valid
    assert queue.seek_to == 1.01 and queue.frames == 10
    queue = queue_with(hw._Chunk(end=True))
    assert not queue.follow_loop(None)
    assert queue.follow_loop((2, 3))
    assert not queue.primed and not queue.ended and queue.seek_to == 2
    queue = queue_with(chunk(4))
    assert queue.follow_loop((1, 2)) and queue.frames == 0
    queue = queue_with(hw._Chunk(stereo([1]), at=None), chunk(4))
    assert not queue.follow_loop((1, 2))  # unknown timeline stops inspection
    queue = queue_with(chunk(1))
    assert queue.follow_loop((0, 1.005))
    assert queue.seek_to == 0 and list(queue._items)[0].before is None
    assert list(queue._items)[0].graph_taps is None


def test_direct_read_events_lock_ack_transport_and_eof(monkeypatch):
    direct = signal_live._Direct.__new__(signal_live._Direct)
    direct.lock, direct.ready = CheckedLock(), threading.Event()
    direct.state = {'on': False}
    events = [
        {'event': 'loaded'}, {'event': 'signal_started', 'audio': {'rate': 10}, 'note': 'ok'},
        {'event': 'signal', 'frames_out': 3}, {'event': 'ack', 'id': 1, 'error': 'refused'},
        {'event': 'ack', 'id': 99}, {'event': 'error', 'message': 'bad'},
        {'event': 'signal_stopped'}, {'event': 'closed'}, {'event': 'unknown'},
    ]
    snapshots = []
    def lines():
        yield 'not json'
        for event in events:
            yield json.dumps(event)
            assert not direct.lock.held
            snapshots.append(dict(direct.state))
            if event == {'event': 'ack', 'id': 1, 'error': 'refused'}:
                assert direct.waiters[1]['error'] == 'refused'
    class Done:
        def set(self):
            assert direct.lock.held
    direct.waiters = {1: {'done': Done()}, 2: {'done': Done()}}
    direct.proc = SimpleNamespace(stdout=lines(), pid=123)
    direct._read()
    assert snapshots[1] == {'on': True, 'rate': 10, 'note': 'ok'}
    assert snapshots[2]['frames_out'] == 3 and 'event' not in snapshots[2]
    assert snapshots[3]['on'] and snapshots[5]['error'] == 'bad'
    assert not direct.state['on'] and direct.ready.is_set()
    assert all(w['error'] == 'The signal worker closed' for w in direct.waiters.values())


def test_direct_read_finalizes_when_stdout_raises(monkeypatch):
    direct = signal_live._Direct.__new__(signal_live._Direct)
    direct.lock, direct.ready, direct.waiters = CheckedLock(), threading.Event(), {}
    direct.state = {'on': True}
    def lines():
        raise OSError('pipe broke')
        yield
    direct.proc = SimpleNamespace(stdout=lines(), pid=124)
    with pytest.raises(OSError, match='pipe broke'):
        direct._read()
    assert not direct.state['on'] and direct.ready.is_set()


@pytest.fixture
def transport_fake(monkeypatch):
    from app import playground_audio, browser_audio
    lock, calls = CheckedLock(), []
    def call(name):
        def record(*args, **kwargs):
            assert lock.held
            calls.append((name, args, kwargs))
        return record
    player = SimpleNamespace(**{n: call(n) for n in ('live', 'play', 'pause', 'resume', 'seek', 'set_loop', 'set_mix', 'record_on')})
    engine = SimpleNamespace(player=player, adapter=SimpleNamespace(set_transport=call('position')),
                             required_loading=lambda: False, settings={}, stop=call('stop'),
                             record_off=call('record_off'), _record_frame=99, broadcast_transport=lambda: None)
    monkeypatch.setattr(patcher_service, '_lock', lock)
    monkeypatch.setattr(patcher_service, 'active_engine', lambda: engine)
    monkeypatch.setattr(patcher_service, '_snapshot', lambda: {'snapshot': lock.held})
    monkeypatch.setattr(web, '_playback_settings', lambda: {'samplerate': 44100})
    monkeypatch.setattr(playground_audio, 'source_for_play', lambda: ('source', ['edits'], 5))
    monkeypatch.setattr(playground_audio, 'recording_for_play', lambda: 'recording')
    monkeypatch.setattr(playground_audio, 'recording_path', lambda: 'record-path')
    monkeypatch.setattr(playground_audio, 'on_record', call('on_record'))
    monkeypatch.setattr(browser_audio._router, 'notify', call('notify'))
    return engine, calls


@pytest.mark.parametrize('body,expected', [
    ({'action': 'play', 'source': 'audio', 'start_s': 2, 'with_recording': True, 'mute_source': True, 'loop': [1, 3], 'until': [2, 3]},
     [('position', (), {'position': 2}), ('play', ('source', 2, {'samplerate': 44100}), {'envelope': ['edits'], 'loop': [1, 3], 'until': [2, 3], 'mix': {'path': 'recording', 'source': 0, 'recording': 1}})]),
    ({'action': 'play', 'source': 'audio', 'which': 'recording'},
     [('position', (), {'position': 0}), ('play', ('recording', 0, {'samplerate': 44100}), {'envelope': None, 'loop': None, 'until': None, 'mix': None})]),
    ({'action': 'play', 'source': 'browser'}, [('position', (), {'position': 0}), ('live', ({'samplerate': 44100}, 44100), {}), ('notify', (), {})]),
    ({'action': 'stop'}, [('stop', (), {}), ('notify', (), {})]),
    ({'action': 'pause'}, [('pause', (), {})]), ({'action': 'resume'}, [('resume', (), {})]),
    ({'action': 'seek', 'seconds': '2.5'}, [('seek', (2.5,), {})]),
    ({'action': 'loop', 'loop': [1, 2]}, [('set_loop', ([1, 2],), {})]),
    ({'action': 'mix', 'mute_recording': True}, [('set_mix', (1, 0), {})]),
    ({'action': 'record', 'on': True}, [('record_on', ('record-path', 5), {}), ('on_record', ({'on': True, 'path': 'record-path'},), {})]),
    ({'action': 'record', 'on': False}, [('record_off', (), {})]),
])
def test_transport_dispatch_under_service_lock(transport_fake, body, expected):
    engine, calls = transport_fake
    assert patcher_service.transport(body) == {'snapshot': True}
    assert calls == expected
    if body == {'action': 'record', 'on': True}:
        assert engine._record_frame == 0


def test_transport_errors_and_monitor_start(transport_fake, monkeypatch):
    engine, calls = transport_fake
    engine.required_loading = lambda: True
    with pytest.raises(HTTPException, match='Wait for patch plugins') as exc:
        patcher_service.transport({'action': 'play', 'source': 'browser'})
    assert exc.value.status_code == 409 and calls == [('notify', (), {})]
    engine.required_loading = lambda: False
    for body in ({'action': 'play', 'source': 'invalid'}, {'action': 'invalid'}, {'action': 'seek', 'seconds': 'bad'}):
        with pytest.raises(HTTPException) as exc:
            patcher_service.transport(body)
        assert exc.value.status_code == 409
    engine.settings = {'monitor': True}
    engine._start_monitor = lambda: None
    class Thread:
        def __init__(self, **kwargs):
            assert kwargs == {'target': engine._start_monitor, 'daemon': True}
        def start(self): calls.append(('thread-start', (), {}))
    monkeypatch.setattr(patcher_service.threading, 'Thread', Thread)
    calls.clear()
    patcher_service.transport({'action': 'stop'})
    assert [c[0] for c in calls] == ['stop', 'thread-start', 'notify']
    monkeypatch.setattr(patcher_service, 'active_engine', lambda: None)
    with pytest.raises(HTTPException) as exc:
        patcher_service.transport({})
    assert exc.value.status_code == 409


def stream_fakes(monkeypatch, failures=0, same_system=False):
    chosen = {'name': 'chosen', 'id': 'chosen-id', 'index': 1, 'hostapi': hw.WASAPI_HOST_NAME, 'default_samplerate': 44100}
    system = chosen if same_system else {**chosen, 'name': 'system', 'id': 'system-id', 'index': 2}
    calls = []
    class AudioError(Exception): pass
    def output(**kwargs):
        calls.append(kwargs)
        if len(calls) <= failures:
            raise AudioError('first failure' if len(calls) == 1 else 'later failure')
        return SimpleNamespace(latency=.02)
    sd = SimpleNamespace(OutputStream=output, PortAudioError=AudioError)
    monkeypatch.setattr(hw, 'find_output_device', lambda sd, wanted, driver=None: chosen if wanted else system)
    monkeypatch.setattr(hw, 'stream_extra', lambda sd, dev, driver: driver)
    monkeypatch.setattr(hw, 'stream_latency', lambda *args: .1)
    return sd, calls, AudioError


@pytest.mark.parametrize('failures,rate,driver,device', [(0, 48000, 'wasapi_exclusive', 1), (1, 44100, 'wasapi_exclusive', 1), (2, 48000, 'wasapi', 1), (3, 48000, 'wasapi', 2)])
def test_open_stream_order_and_only_successful_fallback_note(monkeypatch, failures, rate, driver, device):
    sd, calls, _ = stream_fakes(monkeypatch, failures)
    notes = []
    out, got_rate, block, info = hw.Player._open_stream(sd, {'device': 'chosen', 'driver': 'wasapi_exclusive', 'samplerate': 48000, 'blocksize': 512, 'safe': True}, notes)
    assert got_rate == rate and block == 512 and out.latency == .02
    assert [(c['samplerate'], c['extra_settings'], c['device']) for c in calls] == [(48000, 'wasapi_exclusive', 1), (44100, 'wasapi_exclusive', 1), (48000, 'wasapi', 1), (48000, 'wasapi', 2)][:failures + 1]
    assert info == {'driver': driver, 'device': 'system-id' if device == 2 else 'chosen-id', 'device_name': 'system' if device == 2 else 'chosen', 'hostapi': hw.WASAPI_HOST_NAME, 'rate': rate, 'block': 512, 'safe': True, 'buffer_ms': round(512000 / rate, 1), 'latency_ms': 20.0}
    assert len(notes) == bool(failures)
    if failures:
        assert ('44,100 Hz' if failures == 1 else 'shared mode' if failures == 2 else 'system default') in notes[0]


def test_open_stream_exhaustion_asio_and_missing_device(monkeypatch):
    sd, calls, error = stream_fakes(monkeypatch, 10)
    with pytest.raises(error, match='first failure'):
        hw.Player._open_stream(sd, {'device': 'chosen', 'driver': 'wasapi_exclusive'}, [])
    assert len(calls) == 4
    sd, calls, _ = stream_fakes(monkeypatch)
    monkeypatch.setattr(hw, 'has_asio', lambda sd: False)
    notes = []
    assert hw.Player._open_stream(sd, {'driver': 'asio'}, notes)[3]['driver'] == 'wasapi'
    assert 'next plugin' in notes[0] and calls[0]['device'] == 2
    monkeypatch.setattr(hw, 'find_output_device', lambda *args: None)
    notes = []
    info = hw.Player._open_stream(sd, {'driver': 'invalid', 'device': 'gone'}, notes)[3]
    assert info['device'] == '' and info['device_name'] == 'the default device'
    assert "isn't connected" in notes[0]
    # Same-index default is not retried as an additional attempt.
    sd, calls, error = stream_fakes(monkeypatch, 10, same_system=True)
    with pytest.raises(error, match='first failure'):
        hw.Player._open_stream(sd, {'device': 'chosen', 'driver': 'wasapi_exclusive'}, [])
    assert len(calls) == 3
    # Saved device belongs to another API: namesake, then API default lookup.
    sd, calls, _ = stream_fakes(monkeypatch)
    lookups = []
    wrong = {'name': 'old-name', 'hostapi': 'MME'}
    correct = {'name': 'api-default', 'hostapi': hw.WASAPI_HOST_NAME, 'id': 'api-id', 'index': 3, 'default_samplerate': 48000}
    def find(sd, wanted, driver=None):
        lookups.append((wanted, driver))
        if driver is None:
            return correct
        return correct if wanted == '' else wrong
    monkeypatch.setattr(hw, 'find_output_device', find)
    assert hw.Player._open_stream(sd, {'device': 'saved-id'}, [])[3]['device'] == 'api-id'
    assert lookups == [('', None), ('saved-id', 'wasapi'), ('old-name', 'wasapi'), ('', 'wasapi')]


@pytest.fixture
def issue_row(monkeypatch):
    monkeypatch.setattr(plugin_host.os.path, 'exists', lambda path: True)
    monkeypatch.setattr(plugin_host.os.path, 'isdir', lambda path: False)
    monkeypatch.setattr(plugin_host, 'last_result', lambda path: None)
    monkeypatch.setattr(plugin_host, 'x86_worker', lambda: None)
    return {'format': 'VST3', 'host_path': 'fixture', 'status': 'ok', 'status_reason': '', 'bitness': 64}


def test_host_issue_priority_bitness_bundle_and_stale_results(issue_row, monkeypatch):
    row = issue_row
    assert plugin_host._host_issue(row, set(), {}) is None
    assert plugin_host._host_issue({**row, 'format': 'AU', 'status': 'bad'}, {'fixture'}, {})['code'] == 'format'
    assert plugin_host._host_issue({**row, 'status': 'bad'}, {'fixture'}, {})['code'] == 'flagged'
    assert plugin_host._host_issue(row, {'fixture'}, {})['code'] == 'quarantined'
    monkeypatch.setattr(plugin_host.os.path, 'exists', lambda path: False)
    assert plugin_host._host_issue(row, set(), {})['code'] == 'missing'
    monkeypatch.setattr(plugin_host.os.path, 'exists', lambda path: True)
    for fmt in ('VST3', 'VST2'):
        assert plugin_host._host_issue({**row, 'format': fmt, 'bitness': 32}, set(), {})['code'] == 'bitness'
    monkeypatch.setattr(plugin_host.os.path, 'isdir', lambda path: True)
    monkeypatch.setattr(plugin_host.deps, 'vst3_binary', lambda path: None)
    monkeypatch.setattr(plugin_host.deps, 'bundle_arches', lambda path: ['x86-win'])
    assert plugin_host._host_issue(row, set(), {})['code'] == 'bitness'
    monkeypatch.setattr(plugin_host.deps, 'bundle_arches', lambda path: [])
    assert plugin_host._host_issue(row, set(), {})['code'] == 'damaged'
    monkeypatch.setattr(plugin_host.os.path, 'isdir', lambda path: False)
    last = {'ok': False, 'code': 'bitness', 'reason': '', 'at': 'yesterday'}
    monkeypatch.setattr(plugin_host, 'last_result', lambda path: last)
    row['format'] = 'VST2'
    assert plugin_host._host_issue(row, set(), {}) == {'code': 'bitness', 'reason': 'it failed to load', 'at': 'yesterday'}
    monkeypatch.setattr(plugin_host, 'x86_worker', lambda: 'worker.exe')
    assert plugin_host._host_issue(row, set(), {}) is None
    row['format'] = 'FL-NATIVE'
    assert plugin_host._host_issue(row, set(), {})['code'] == 'format'


def test_host_issue_waves_shell_license_and_native_gate(issue_row, monkeypatch):
    row = {**issue_row, 'format': 'WAVES'}
    monkeypatch.setattr(plugin_host.waves, 'bundle_path', lambda path: 'bundle')
    monkeypatch.setattr(plugin_host.waves, 'bundle_version', lambda path: None)
    monkeypatch.setattr(plugin_host.waves, 'find_shell', lambda path: None)
    assert plugin_host._host_issue(row, set(), {})['code'] == 'no_shell'
    monkeypatch.setattr(plugin_host.waves, 'find_shell', lambda path: ('shell', []))
    monkeypatch.setattr(plugin_host, '_cached_shell_names', lambda shell, cache: ['one'])
    monkeypatch.setattr(plugin_host.waves, 'plugin_name', lambda path: 'missing')
    monkeypatch.setattr(plugin_host.waves, 'pick', lambda *args: None)
    assert plugin_host._host_issue(row, set(), {})['code'] == 'not_licensed'
    monkeypatch.setattr(plugin_host, '_cached_shell_names', lambda *args: None)
    assert plugin_host._host_issue(row, set(), {}) is None  # unknown shell names are permissive
    assert plugin_host._host_issue({**row, 'format': 'FL-NATIVE'}, set(), {})['code'] == 'format'


def test_failure_report_context_and_fallbacks(monkeypatch):
    session = plugin_host._Session.__new__(plugin_host._Session)
    session.state = {'plugin_name': 'Catalog', 'format': 'VST3', 'memory': {'peak_mb': 51.2, 'limit_gb': 2}}
    session.label, session.host_path, session.launch_args = 'Label', 'folder/plugin.vst3', ['--format', 'VST3']
    session.started_at, session._loaded, session.timings = 10, True, {'loaded': 2, 'standby': True}
    session.proc = SimpleNamespace(returncode=0, pid=987)
    session._issue, session._logged_errors = {'code': 'failed', 'reason': 'why'}, ['boom', 'earlier']
    monkeypatch.setattr(plugin_host.time, 'monotonic', lambda: 15)
    monkeypatch.setattr(plugin_host, '_stderr_tails', {987: ['tail1', 'tail2']})
    report = session._failure_report('boom', False)
    for part in ('Label failed: boom', 'after it opened (it ran 5.0 s; loaded in 2 s)', 'failed: why', '0 (normal exit), without', 'peak 51 MB of a 2 GB limit', 'pre-started standby worker', '    earlier', 'tail1\n    tail2'):
        assert part in report
    assert '    boom' not in report
    session.state, session.label, session.launch_args = {}, '', []
    session._loaded, session.timings, session._issue, session._logged_errors = False, {}, None, []
    session.proc.returncode = None
    monkeypatch.setattr(plugin_host, '_stderr_tails', {})
    report = session._failure_report('boom', True)
    assert 'plugin.vst3 (VST3)' in report and 'while loading (5.0 s' in report and 'options: (none)' in report
    assert 'Worker output:' not in report and 'Exit code:' not in report
    assert 'Worker output: none' in session._failure_report('boom', False)


def test_audio_event_signal_lifecycle_and_stats(monkeypatch):
    session = plugin_host._Session.__new__(plugin_host._Session)
    session.state = copy.deepcopy(plugin_host._CLOSED)
    session._sound_since, session._sound_proven = None, False
    session.lock = CheckedLock()
    def event(kind, **msg):
        with session.lock:
            session._audio_event(kind, {'event': kind, **msg})
    event('signal_started', audio={'rate': 48000}, note='note')
    assert session.state['signal'] == {'on': True, 'frames_out': 0, 'note': 'note'}
    assert session.state['source_kind'] == 'signal' and session.state['audio'] == {'rate': 48000}
    event('signal', frames_out=12, peak_out=.5, ignored=99)
    assert session.state['signal']['ignored'] == 99 and 'event' not in session.state['signal']
    assert session.state['audio'] == {'rate': 48000, 'peak_out': .5}
    event('signal_stopped')
    assert session.state['audio'] is None and session.state['source_kind'] is None
    session.state.update(source_kind='file', message='keep')
    event('signal_stopped')
    assert session.state['source_kind'] == 'file' and session.state['message'] == 'keep'
    event('loaded', accepts_midi=1)
    assert session.state['accepts_midi'] and session.state['midi']['held'] == 0
    for kind in ('playing', 'live_started', 'stopped', 'closed'):
        session.state['signal'] = {'on': True}
        event(kind)
        assert session.state['signal'] is None


def test_audio_event_instrument_proof_and_midi_callback_failure(monkeypatch):
    session = plugin_host._Session.__new__(plugin_host._Session)
    session.state = copy.deepcopy(plugin_host._CLOSED)
    session.host_path, session._sound_since, session._sound_proven = 'fixture', None, False
    now, clears = [10], []
    monkeypatch.setattr(plugin_host.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(plugin_host, 'clear_sound_crash', clears.append)
    class Thread:
        def __init__(self, target, args, daemon): self.run = lambda: target(*args)
        def start(self): self.run()
    monkeypatch.setattr(plugin_host.threading, 'Thread', Thread)
    session._audio_event('loaded', {'accepts_midi': True})
    session._audio_event('instrument_started', {'note': 'note', 'audio': {'rate': 10}})
    assert session.state['source_kind'] == 'instrument' and session._sound_since == 10
    session._audio_event('instrument', {'held': 2, 'xruns': 3})
    assert session.state['midi']['held'] == 2 and clears == []
    now[0] += plugin_host.SOUND_PROVEN_S + 1
    session._audio_event('instrument', {'held': 0})
    session._audio_event('instrument', {})
    assert session._sound_proven and clears == ['fixture']
    seen = []
    def fail(events):
        seen.append(events)
        assert session.lock.held
        raise RuntimeError('indicator fails')
    monkeypatch.setitem(plugin_host._providers, 'midi_tap', fail)
    session.lock = CheckedLock()
    with session.lock:
        session._audio_event('midi', {'count': 9, 'last': 'C', 'held': 1, 'recent': [1]})
    assert session.state['midi']['count'] == 9 and seen == [[1]]
    session._audio_event('midi_inputs', {'open': ['keys']})
    assert session.state['midi']['inputs'] == {'open': ['keys'], 'failed': [], 'available': []}
    session._audio_event('instrument_stopped', {})
    assert session._sound_since is None and session.state['source_kind'] is None and session.state['audio'] is None


@pytest.mark.parametrize('which,recording,muted,expected_dry,expected_mix', [
    ('source', False, False, False, {'path': 'recording', 'source': 1., 'recording': 1.}),
    ('source', False, True, False, {'path': 'recording', 'source': 0., 'recording': 0.}),
    ('source', True, False, False, None), ('recording', False, False, True, None),
    (None, False, False, False, None),
])
def test_host_play_resolves_source_mix_and_range(monkeypatch, which, recording, muted, expected_dry, expected_mix):
    monkeypatch.setattr(web.playground_audio, 'source_for_play', lambda: ('source', ['edit'], 5))
    monkeypatch.setattr(web.playground_audio, 'recording_for_play', lambda: 'recording')
    monkeypatch.setattr(web.plugin_host, 'recording_sessions', lambda: ['busy'] if recording else [])
    monkeypatch.setattr(web, '_playback_settings', lambda: {'rate': 10})
    monkeypatch.setattr(web, '_host_call', lambda *args: args)
    body = web.HostPlayBody(source='explicit', which=which, with_recording=True, mute_source=muted,
                            mute_recording=muted, start_s=2, loop=[1, 3], until=[1])
    result = web.host_play(12, body)
    assert result == (plugin_host.play, 12, which or 'explicit', 2, {'rate': 10},
                      ['edit'] if which == 'source' else None, [1, 3], expected_dry, None, expected_mix)


def test_host_play_missing_recording_and_errors(monkeypatch):
    monkeypatch.setattr(web.playground_audio, 'source_for_play', lambda: ('source', [], 1))
    monkeypatch.setattr(web.plugin_host, 'recording_sessions', lambda: [])
    def fail(): raise ValueError('missing recording')
    monkeypatch.setattr(web.playground_audio, 'recording_for_play', fail)
    monkeypatch.setattr(web, '_playback_settings', lambda: {})
    monkeypatch.setattr(web, '_host_call', lambda *args: args)
    assert web.host_play(1, web.HostPlayBody(which='source', with_recording=True))[-1] is None
    for body, code in [(web.HostPlayBody(which='recording'), 409), (web.HostPlayBody(which='bad'), 400), (web.HostPlayBody(), 400)]:
        with pytest.raises(HTTPException) as exc:
            web.host_play(1, body)
        assert exc.value.status_code == code


@pytest.mark.parametrize('rng,status,content,content_range', [
    ('', 200, b'0123456789', None), ('bytes=2-4', 206, b'234', 'bytes 2-4/10'),
    ('bytes=7-', 206, b'789', 'bytes 7-9/10'), ('bytes=-3', 206, b'789', 'bytes 7-9/10'),
    ('bytes=-20', 206, b'0123456789', 'bytes 0-9/10'), ('bytes=8-99', 206, b'89', 'bytes 8-9/10'),
    ('bytes=10-', 416, b'', 'bytes */10'), ('bytes=4-2', 416, b'', 'bytes */10'),
    ('bytes=-0', 416, b'', 'bytes */10'), ('bytes=a-b', 200, b'0123456789', None),
    ('bytes=0-1,3-4', 200, b'0123456789', None), ('items=1-2', 200, b'0123456789', None),
    ('bytes=-', 206, b'0123456789', 'bytes 0-9/10'),
    # Current partial parse behavior: preserve start when parsing end fails.
    ('bytes=2-bad', 200, b'23456789', None),
])
def test_wav_response_ranges(tmp_path, rng, status, content, content_range):
    path = tmp_path / 'audio.wav'
    path.write_bytes(b'0123456789')
    request = Request({'type': 'http', 'headers': [(b'range', rng.encode())]})
    response = web._wav_response(request, path)
    async def collect(): return b''.join([part async for part in response.body_iterator])
    actual = asyncio.run(collect()) if hasattr(response, 'body_iterator') else response.body
    assert response.status_code == status and actual == content
    assert response.headers.get('content-range') == content_range
    if status != 416:
        assert response.headers['content-length'] == str(len(content))


def test_wav_chunks_reopen_and_allow_delete_between_chunks(tmp_path):
    path = tmp_path / 'audio.wav'
    path.write_bytes(b'x' * ((1 << 20) + 10))
    response = web._wav_response(Request({'type': 'http', 'headers': []}), path)
    async def read_then_delete():
        first = await anext(response.body_iterator)
        path.unlink()  # on Windows this fails if the generator retained a handle
        rest = [part async for part in response.body_iterator]
        return first, rest
    first, rest = asyncio.run(read_then_delete())
    assert len(first) == 1 << 20 and rest == []


@pytest.fixture
def after_load_session(monkeypatch):
    session = plugin_host._Session.__new__(plugin_host._Session)
    session.state = {'format': 'VST3', 'editor_only': False, 'is_instrument': True}
    session.host_path, session.closing = 'fixture', False
    session.lock, calls = CheckedLock(), []
    session.snapshot = lambda: dict(session.state)
    def command(name, **kwargs):
        assert not session.lock.held
        calls.append((name, kwargs))
    session.command, session.send = command, command
    session._send_tap = lambda: command('tap')
    session.start_sound = lambda: command('sound')
    monkeypatch.setattr(plugin_host, '_auto_balance_on', lambda: True)
    monkeypatch.setattr(plugin_host, '_midi_settings', lambda: {'inputs': ['keys'], 'channel': 2})
    monkeypatch.setattr(plugin_host, '_release_midi', lambda: command('release-midi'))
    monkeypatch.setattr(plugin_host, 'sound_crash', lambda path: None)
    return session, calls


def test_after_load_starts_at_defaults_without_state_restore(after_load_session):
    session, calls = after_load_session
    assert not hasattr(plugin_host._Session, '_apply_initial_restore')
    session._after_load()
    assert [c[0] for c in calls] == ['tap', 'gain', 'release-midi', 'midi_inputs', 'sound']
    assert 'graph_set_state' not in [c[0] for c in calls]
    assert 'restore_warning' not in session.state
    assert calls[1][1] == {'timeout': 5, **plugin_host._GAIN_DEFAULT, 'auto_balance': True}
    assert calls[3][1] == {'timeout': 10, 'inputs': ['keys'], 'channel': 2, 'block_pitchbend': False, 'reserved': []}


@pytest.mark.parametrize('fmt,editor_only,instrument,expected', [
    ('VST3', True, True, []),
    ('VST3', False, False, ['tap', 'gain', 'release-midi', 'midi_inputs']),
])
def test_after_load_editor_and_effect_paths(after_load_session, fmt, editor_only, instrument, expected):
    session, calls = after_load_session
    session.state.update(format=fmt, editor_only=editor_only, is_instrument=instrument)
    session._after_load()
    assert [c[0] for c in calls] == expected
    gain = next((kwargs for name, kwargs in calls if name == 'gain'), None)
    if gain:
        assert gain['auto_balance'] is True


def test_after_load_crash_guard_and_closing_skip(after_load_session, monkeypatch):
    session, calls = after_load_session
    monkeypatch.setattr(plugin_host, 'sound_crash', lambda path: {'at': '2026-01-01', 'native_adapter': 'old'})
    session._after_load()
    assert 'graph_set_state' not in [c[0] for c in calls]
    assert 'restore_warning' not in session.state
    assert 'sound' not in [c[0] for c in calls] and '2026-01-01' in session.state['sound_off']
    session.closing = True
    calls.clear()
    monkeypatch.setattr(plugin_host, 'sound_crash', lambda path: pytest.fail('closing session checked history'))
    session._after_load()
    assert calls[-1][0] == 'midi_inputs'


def test_after_load_tolerates_gain_midi_and_sound_failures(after_load_session):
    session, calls = after_load_session
    normal_command = session.command
    def command(name, **kwargs):
        normal_command(name, **kwargs)
        if name in ('gain', 'midi_inputs'):
            raise plugin_host.HostError('unavailable')
    session.command = command
    def sound(): raise plugin_host.HostError('sound unavailable')
    session.start_sound = sound
    session._after_load()
    assert [c[0] for c in calls] == ['tap', 'gain', 'release-midi', 'midi_inputs']
    assert session.state['error'] == 'sound unavailable'
