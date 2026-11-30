"""Audio-buffer-change hang fixes: bounded main-thread locks, Player.reconfigure no-op, stuck-thread guard, coalescing."""
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from app import host_worker as hw, plugin_host as ph
from app.hosting import vst2, vst3


def _hold(lock):
    got, release = threading.Event(), threading.Event()

    def run():
        with lock:
            got.set()
            release.wait(5)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    got.wait(2)
    return release, t


def test_vst3_main_thread_callbacks_skip_when_render_holds_lock():
    p = object.__new__(vst3.Vst3Plugin)
    p._lock = threading.Lock()
    p._component = object()
    p._processor = object()
    calls = []
    p._reactivate = lambda: calls.append("re")
    p._deactivate = lambda: calls.append("de")
    p.main = SimpleNamespace(call=lambda fn, timeout=None: fn())
    orig = p._bounded_lock
    p._bounded_lock = lambda timeout=0.5: orig(0.05)
    release, t = _hold(p._lock)
    start = time.monotonic()
    p.reset()
    p._rebuild()
    p._reconfigure_now(44100)
    assert time.monotonic() - start < 2
    assert calls == []
    release.set()
    t.join(2)
    p.reset()
    assert calls == ["re"]


def test_vst2_reconfigure_and_reset_skip_when_locked_and_work_when_free():
    p = object.__new__(vst2.Vst2Plugin)
    p._lock = threading.Lock()
    p.block_size = 512
    p._time = SimpleNamespace(sampleRate=0)
    calls = []
    p._suspend = lambda: calls.append("s")
    p._resume = lambda: calls.append("r")
    p._dispatch = lambda *a, **k: calls.append("d")
    p.main = SimpleNamespace(call=lambda fn, timeout=None: fn())
    p.sample_rate = 48000
    real = threading.Lock

    class Fast:  # shortens the 0.5 s bound for the test
        def __init__(self, inner): self.i = inner
        def acquire(self, timeout=-1): return self.i.acquire(timeout=min(timeout, 0.05) if timeout > 0 else timeout)
        def release(self): self.i.release()
        def __enter__(self): self.i.acquire(); return self
        def __exit__(self, *a): self.i.release()
    inner = real()
    p._lock = Fast(inner)
    release, t = _hold(inner)
    p._reconfigure(44100)
    p.reset()
    assert calls == [] and p.sample_rate == 48000
    release.set()
    t.join(2)
    p._reconfigure(44100)
    assert p.sample_rate == 44100 and calls[0] == "s" and calls[-1] == "r"


def _player():
    p = object.__new__(hw.Player)
    p._lock = threading.RLock()
    p._mode, p._paused, p._source = "instrument", False, None
    p._gen = 1
    p.position = 0.0
    return p


AUDIO = {"driver": "wasapi", "device": "", "samplerate": 48000, "blocksize": 512, "safe": False, "buffer": "auto"}


def test_player_reconfigure_noop_when_unchanged():
    p = _player()
    seen = []

    def instrument(audio):
        seen.append(dict(audio))
        p._gen += 1  # a real restart bumps the generation
    p.instrument = instrument
    assert p.reconfigure(AUDIO) == "instrument"
    assert p.reconfigure(dict(AUDIO)) == "instrument"
    assert len(seen) == 1
    p.reconfigure({**AUDIO, "blocksize": 1024})
    assert len(seen) == 2
    p._gen += 1  # someone restarted playback meanwhile
    p.reconfigure({**AUDIO, "blocksize": 1024})
    assert len(seen) == 3


def test_join_or_fail_raises_when_thread_stays_alive():
    stop = threading.Event()
    t = threading.Thread(target=stop.wait, daemon=True)
    t.start()
    with pytest.raises(RuntimeError):
        hw._join_or_fail(t, 0.05)
    assert hw._join_or_fail(t, 0.05, raise_error=False) is False
    stop.set()
    t.join(2)
    assert hw._join_or_fail(t, 0.05) is True


def test_audio_requests_coalesce_and_unchanged_is_skipped(monkeypatch):
    runs, state = [], {"audio": dict(AUDIO)}
    monkeypatch.setattr(ph, "AUDIO_DEBOUNCE_S", 0.1)
    monkeypatch.setattr(ph, "_audio_applied", None)
    monkeypatch.setattr(ph, "_audio_settings", lambda: dict(state["audio"]))
    monkeypatch.setattr(ph, "_open_sessions", lambda: [SimpleNamespace(
        snapshot=lambda: {"audio": {}}, command=lambda *a, **k: runs.append(k), lock=threading.Lock(), state={})])
    import types
    monkeypatch.setitem(sys.modules, "app.signal_live", types.SimpleNamespace(reconfigure=lambda a: None))
    from app import signal_live  # noqa: F401
    import app
    monkeypatch.setattr(app, "signal_live", sys.modules["app.signal_live"], raising=False)
    from app import patcher_service
    monkeypatch.setattr(patcher_service, "active_engine", lambda: None)
    for size in (256, 512, 1024):
        state["audio"]["blocksize"] = size
        ph.request_audio_settings()
    time.sleep(0.5)
    assert len(runs) == 1 and runs[0]["blocksize"] == 1024  # latest wins, one command
    ph.request_audio_settings()
    time.sleep(0.4)
    assert len(runs) == 1  # unchanged: skipped


def test_vst3_and_vst2_set_block_size_updates_when_changed():
    v3 = object.__new__(vst3.Vst3Plugin)
    v3._lock = threading.Lock()
    v3._component = object()
    v3.block_size = 512
    calls = []
    v3._reactivate = lambda: calls.append(("v3", v3.block_size))
    v3.main = SimpleNamespace(call=lambda fn, timeout=None: fn())
    v3.set_block_size(512)
    assert calls == []
    v3.set_block_size(256)
    assert calls == [("v3", 256)] and v3.block_size == 256

    v2 = object.__new__(vst2.Vst2Plugin)
    v2._lock = threading.Lock()
    v2.block_size = 512
    ops = []
    v2._suspend = lambda: ops.append("s")
    v2._resume = lambda: ops.append("r")
    v2._dispatch = lambda op, value=0, **k: ops.append((op, value))
    v2.main = SimpleNamespace(call=lambda fn, timeout=None: fn())
    v2.set_block_size(128)
    assert v2.block_size == 128 and ops == ["s", (vst2.effSetBlockSize, 128), "r"]

