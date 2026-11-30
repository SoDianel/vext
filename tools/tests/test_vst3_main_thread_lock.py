"""The VST3 host's main thread never waits long behind the render thread's lock (no real plugin, no window).

Vst3Plugin.__new__ skips the plugin load; the attributes the flush and close paths touch are set by hand, the main
thread is a fake that records post/add_timer/remove_timer, and the ctypes calls are replaced by recorders.
"""

import os
import tempfile
import threading
import time

import pytest

os.environ.setdefault("VEXT_ROOT", tempfile.mkdtemp(prefix="vext-main-lock-test-"))

from app.hosting import vst3, vst3_editor  # noqa: E402


class FakeMain:
    def __init__(self):
        self.posted = []
        self.timers = {}
        self.removed = []

    def is_main(self):
        return True

    def post(self, fn):
        self.posted.append(fn)

    def call(self, fn, timeout=10.0):
        return fn()

    def add_timer(self, timer_id, period_ms, fn):
        self.timers[timer_id] = fn
        return True

    def remove_timer(self, timer_id):
        self.removed.append(timer_id)
        return self.timers.pop(timer_id, None) is not None

    def run_posted(self):
        while self.posted:
            self.posted.pop(0)()

    def fire_timers(self):
        for fn in list(self.timers.values()):
            fn()


class ParamRecorder:
    """Stands in for ctypes' IEditController::setParamNormalized call."""

    def __init__(self):
        self.calls = []

    def __call__(self, _controller, _slot, _restype, *_argtypes):
        def call(param_id, value):
            self.calls.append((param_id, value))
        return call


@pytest.fixture
def recorder(monkeypatch):
    rec = ParamRecorder()
    monkeypatch.setattr(vst3_editor, "_method", rec)
    monkeypatch.setattr(vst3, "_method", lambda *a, **k: (lambda *x: 0))
    monkeypatch.setattr(vst3, "_release", lambda *a, **k: None)
    return rec


def make_plugin(main):
    plugin = vst3.Vst3Plugin.__new__(vst3.Vst3Plugin)
    plugin.main = main
    plugin._lock = threading.Lock()
    plugin._pending_lock = threading.Lock()
    plugin._pending_out = {}
    plugin._param_flush_pending = False
    plugin._flush_retry_armed = False
    plugin._controller = object()  # any non-None pointer: the recorder never dereferences it
    plugin._out_params = None
    plugin._component = object()
    plugin._processor = object()
    plugin._midi_map = None
    plugin._connections = (None, None)
    plugin._separate = False
    plugin._active = False
    plugin.name = "test"
    plugin.path = "test.vst3"
    return plugin


def hold_lock_for(plugin, seconds):
    taken = threading.Event()

    def hold():
        with plugin._lock:
            taken.set()
            time.sleep(seconds)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert taken.wait(2)
    return thread


def test_flush_does_not_wait_behind_busy_render_lock(recorder):
    main = FakeMain()
    plugin = make_plugin(main)
    plugin._pending_out = {7: 0.5}
    holder = hold_lock_for(plugin, 1.0)

    started = time.perf_counter()
    plugin._flush_output_params()
    elapsed = time.perf_counter() - started

    assert elapsed < 0.1, f"flush blocked for {elapsed * 1000:.0f} ms behind the render lock"
    assert recorder.calls == []  # nothing sent while the lock is busy
    assert plugin._flush_retry_armed is True
    assert vst3.Vst3Plugin._FLUSH_TIMER_ID in main.timers  # rescheduled on the main thread's timer
    assert plugin._pending_out == {7: 0.5}  # kept, not dropped

    holder.join(5)
    main.fire_timers()  # the retry runs once the render lock is free
    assert recorder.calls == [(7, 0.5)]
    assert plugin._pending_out == {}
    assert plugin._flush_retry_armed is False
    assert vst3.Vst3Plugin._FLUSH_TIMER_ID not in main.timers


def test_flush_with_free_lock_sends_pending_outputs_once(recorder):
    main = FakeMain()
    plugin = make_plugin(main)
    plugin._pending_out = {1: 0.5, 2: 0.25}
    plugin._param_flush_pending = True

    plugin._flush_output_params()

    assert recorder.calls == [(1, 0.5), (2, 0.25)]
    assert plugin._pending_out == {}
    assert plugin._param_flush_pending is False
    assert main.timers == {}

    plugin._flush_output_params()  # nothing new: nothing sent again
    assert recorder.calls == [(1, 0.5), (2, 0.25)]


def test_repeated_posts_while_busy_do_not_pile_up(recorder):
    main = FakeMain()
    plugin = make_plugin(main)

    class Values:
        def __init__(self):
            self.n = 0

        def clear(self):
            pass

        def drain(self):
            self.n += 1
            return [(3, float(self.n))]

    plugin._out_params = Values()
    holder = hold_lock_for(plugin, 0.5)

    # Output blocks keep arriving while the render lock is busy: only one flush may be in flight.
    for _ in range(1000):
        plugin._collect_out_params()
    assert len(main.posted) == 1

    # Running the posted flush and every retry that follows still leaves exactly one timer.
    main.run_posted()
    for _ in range(5):
        plugin._flush_output_params()
        assert len(main.timers) == 1
        assert len(main.posted) == 0
    assert len(main.timers) == 1

    holder.join(5)
    main.fire_timers()
    assert main.timers == {}
    assert plugin._param_flush_pending is False
    assert recorder.calls == [(3, 1000.0)]  # one flush, carrying the latest value


class RecordingLock:
    """A threading.Lock that logs acquire/release, so the lock's shape during one __call__ is exact."""

    def __init__(self, events):
        self._lock = threading.Lock()
        self._events = events

    def acquire(self, blocking=True, timeout=-1):
        got = self._lock.acquire(blocking, timeout)
        if got:
            self._events.append("acquire")
        return got

    def release(self):
        self._events.append("release")
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


def test_render_call_holds_lock_for_the_whole_buffer(monkeypatch):
    """Regression guard: __call__ takes _lock once per buffer, not per sub-block, so the bus layout (no_output,
    buffers, block_size) cannot change between the sub-blocks of one call."""
    import numpy as np

    main = FakeMain()
    plugin = make_plugin(main)
    events = []
    plugin._lock = RecordingLock(events)
    plugin._rate_job = False
    plugin.sample_rate = 48000
    plugin.no_output = False
    plugin.block_size = 4

    def fake_block(audio, out, src, start, n, midi):
        events.append("block")
        assert plugin._lock._lock.locked()  # still held by the render call

    monkeypatch.setattr(plugin, "_block", fake_block)
    audio = np.zeros((2, 12), dtype=np.float32)  # three sub-blocks of four frames

    plugin(audio, 48000)

    assert events == ["acquire", "block", "block", "block", "release"]


def test_teardown_and_flush_do_not_deadlock(recorder, monkeypatch):
    main = FakeMain()
    plugin = make_plugin(main)
    plugin._pending_out = {4: 0.75}
    plugin._active = False
    holder = hold_lock_for(plugin, 0.3)

    plugin._flush_output_params()  # busy: arms the retry
    assert plugin._flush_retry_armed is True

    finished = threading.Event()

    def teardown():
        plugin._close()  # main thread in reality: waits at most for the one render block that holds the lock
        finished.set()

    closer = threading.Thread(target=teardown, daemon=True)
    closer.start()
    assert finished.wait(5), "close deadlocked with a pending flush"
    holder.join(5)

    assert plugin._controller is None
    assert main.timers == {}  # the retry was cancelled by close
    main.fire_timers()  # a stray tick after close is harmless: no controller, nothing sent
    plugin._flush_output_params()
    assert recorder.calls == []
    assert plugin._component is None  # close completed
