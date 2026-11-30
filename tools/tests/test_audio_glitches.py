"""Audio glitch and clipping fixes: output soft_limit, click-free Auto-Balance limiter, starve fade-out, discard crossfade."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import numpy as np
from app import host_worker as hw


def test_soft_limit_transparent_below_knee_and_bounded_above():
    quiet = np.array([[0.0, -0.5, 0.88, -0.89], [0.25, -0.89, 0.0, 0.7]], dtype=np.float32)
    out_q = hw.soft_limit(quiet)
    assert np.array_equal(out_q, quiet)

    loud = np.linspace(-8.0, 8.0, 4096, dtype=np.float32)
    stereo = np.stack([loud, -loud])
    out = hw.soft_limit(stereo)
    assert out.dtype == np.float32
    assert float(np.abs(out).max()) <= 1.0
    # Monotonic and C1-smooth across SOFT_KNEE (no hard corner).
    diffs = np.diff(out[0])
    assert np.all(diffs >= -1e-6)
    assert float(np.abs(np.diff(diffs)).max()) < 0.01


def test_gains_post_with_auto_off_plus_soft_limit_never_clips():
    g = hw._Gains()
    g.set(out_db=12.0, auto=False)
    t = np.arange(1024, dtype=np.float32) / 48000.0
    sig = np.stack([np.sin(2 * np.pi * 440 * t), np.cos(2 * np.pi * 440 * t)]).astype(np.float32)
    boosted = g.post(sig, sig, 48000, balance=False)
    assert float(np.abs(boosted).max()) > 3.0  # Auto-Balance off leaves dynamics to final safety stage
    safe = hw.soft_limit(boosted)
    assert float(np.abs(safe).max()) <= 1.0


def test_auto_balance_limiter_has_no_block_start_step_on_late_transient():
    g = hw._Gains()
    g.set(in_db=0.0, out_db=0.0, auto=True)
    rate = 48000
    # Prime with steady moderate signal (-12 dBFS) so balance_db settles near 0 dB and _limit == 1.0.
    t = np.arange(2048, dtype=np.float32) / rate
    full = 0.4 * np.stack([np.sin(2 * np.pi * 220 * t), np.cos(2 * np.pi * 220 * t)]).astype(np.float32)
    pad1, pad2 = full[:, :1024], full[:, 1024:].copy()
    prev = g.post(pad1, pad1, rate, balance=True)

    # Next block: continuous quiet pad for first 800 samples, then a smooth loud transient peaking at 3.0.
    blk = pad2.copy()
    env = np.hanning(200).astype(np.float32) * 3.0
    blk[:, 800:1000] += env[None, :]
    out = g.post(blk, pad2, rate, balance=True)

    # Sample 0..799 of the new block must NOT step down in gain due to the transient at sample 800!
    assert abs(float(out[0, 0]) - float(prev[0, -1])) < 0.03
    assert abs(float(out[1, 0]) - float(prev[1, -1])) < 0.03
    # And the loud transient must stay safely under the ceiling.
    assert float(np.abs(out).max()) <= hw.LIMIT_CEILING + 1e-3


def test_fade_out_tail_decays_smoothly_to_zero():
    last = np.array([0.6, -0.4], dtype=np.float32)
    tail = hw.fade_out_tail(last, 120, (2, 512))
    assert tail.shape == (2, 512)
    assert np.allclose(tail[:, 0], last, atol=1e-5)
    assert np.allclose(tail[:, 119], 0.0, atol=1e-6)
    assert np.all(tail[:, 120:] == 0.0)
    # Smooth half-cosine: max per-sample step is tiny.
    assert float(np.abs(np.diff(tail[0, :121])).max()) < 0.02


def test_live_buffer_discard_crossfades_splice():
    buf = hw._LiveBuffer()
    buf.configure(limit=1000)
    buf.active = True
    # Push 600 frames at +0.5, then 600 frames at -0.5 -> total 1200 > 1000, discards 700 frames!
    # The dropped region starts at +0.5, while the surviving region is at -0.5: without crossfade,
    # the first frame taken would jump straight to -0.5 instead of starting from +0.5 and ramping to -0.5.
    buf.push(np.full((600, 2), 0.5, dtype=np.float32))
    buf.push(np.full((600, 2), -0.5, dtype=np.float32))
    assert buf.dropped == 700
    taken = buf.take(256)
    assert taken is not None
    assert abs(float(taken[0, 0]) - 0.5) < 1e-5
    assert abs(float(taken[0, hw._LiveBuffer.XFADE_FRAMES - 1]) - (-0.5)) < 1e-5
    # Every adjacent step across the crossfade is tiny (~1.0 / 95), never a 1.0 cliff.
    assert float(np.abs(np.diff(taken[0])).max()) < 0.02


def test_perf_begin_and_end_are_balanced():
    hw._perf_begin()
    hw._perf_begin()
    hw._perf_end()
    hw._perf_end()
    assert hw._perf_users == 0


def test_asio_stream_latency_and_preferred_buffer_and_timeout_retry(monkeypatch):
    # ASIO blocking streams get >= 2 buffers of ring-buffer latency to prevent -9987 deadlocks.
    lat = hw.stream_latency(512, 48000, False, {"hostapi": "ASIO", "low_latency_ms": 5.0})
    assert lat >= 2 * 512 / 48000 - 1e-9

    # _stream_write recovers from a single transient PaErrorCode -9987 timeout by abort+start.
    calls = []

    class TransientTimeoutOut:
        def write(self, frames):
            calls.append("write")
            if len(calls) == 1:
                raise RuntimeError("Wait timed out [PaErrorCode -9987]")
            return False

        def abort(self):
            calls.append("abort")

        def start(self):
            calls.append("start")

    assert hw._stream_write(TransientTimeoutOut(), np.zeros((64, 2), dtype=np.float32)) is False
    assert calls == ["write", "abort", "start", "write"]


def test_browser_audio_reports_native_sample_rate(monkeypatch):
    from app import browser_audio
    seen = []
    monkeypatch.setattr(browser_audio.plugin_host, "set_browser_rate", seen.append)
    r = browser_audio._Router.__new__(browser_audio._Router)
    r.active = None
    r.conns = set()
    r.route, r.tap, r.target = True, False, (9000, "k", 44100)
    c = browser_audio._Conn(None, 44100)
    r.conns.add(c)
    r.text(c, '{"sampleRate": 48000}')
    assert c.rate == 48000 and c.reported_rate is True
    assert seen == [48000]
    assert r.message(c)["rate"] == 48000  # preserves browser's native rate


def test_live_out_stream_exact_blocks_resampling_and_drift_slew():
    buf = hw._LiveBuffer()
    buf.configure(limit=32768)
    buf.active = True
    # Push 48 kHz sine, pull exact 2048-frame blocks at 44.1 kHz (SSL ASIO scenario).
    t = np.arange(8192, dtype=np.float32) / 48000.0
    src = 0.5 * np.stack([np.sin(2 * np.pi * 440 * t), np.cos(2 * np.pi * 440 * t)], axis=1).astype(np.float32)
    buf.push(src)
    feeder = hw._LiveOutStream(buf, 48000, 44100, 2048)
    b1 = feeder.take_block(slew_threshold=100000)
    b2 = feeder.take_block(slew_threshold=100000)
    assert b1 is not None and b1.shape == (2, 2048)
    assert b2 is not None and b2.shape == (2, 2048)

    # Same-rate drift slew compresses (block + 2) -> block smoothly without clicks.
    buf2 = hw._LiveBuffer()
    buf2.configure(limit=32768)
    buf2.active = True
    ramp = np.linspace(-0.5, 0.5, 4096, dtype=np.float32)
    buf2.push(np.stack([ramp, ramp], axis=1))
    feeder2 = hw._LiveOutStream(buf2, 48000, 48000, 512)
    before_fill = buf2.fill
    slewed = feeder2.take_block(slew_threshold=1024)
    assert slewed is not None and slewed.shape == (2, 512)
    assert before_fill - buf2.fill == 514  # consumed 512 + 2 frames cleanly
    assert float(np.abs(np.diff(slewed[0])).max()) < 0.002


def test_browser_direct_routes_without_plugin_and_releases_on_plugin_open(monkeypatch):
    from app import browser_audio, browser_direct, patcher_service, plugin_host, signal_live

    commands = []

    class FakeDirectWorker:
        def __init__(self):
            self.live_port = 19191
            self.live_key = "directkey"
            self.live_rate = 0
            self.live_on = False
            self.audio_info = None

        def alive(self):
            return True

        def command(self, cmd, timeout=10.0, **fields):
            commands.append((cmd, fields))
            if cmd == "live":
                self.live_on = bool(fields.get("on", True))
                if self.live_on:
                    self.live_rate = int(fields.get("rate") or 48000)
                    self.audio_info = {"driver": fields.get("driver"), "device": fields.get("device"), "rate": 48000}
                else:
                    self.audio_info = None
            elif cmd == "reconfigure" and self.live_on:
                self.audio_info = {"driver": fields.get("driver"), "device": fields.get("device"), "rate": 48000}

        def close(self):
            self.live_on = False

    monkeypatch.setattr(browser_direct, "_FORCE_ENABLED", True)
    monkeypatch.setattr(browser_direct, "_DirectWorker", FakeDirectWorker)
    monkeypatch.setattr(browser_direct, "_worker", None)
    monkeypatch.setattr(browser_direct, "_starting", False)
    monkeypatch.setattr(patcher_service, "active_engine", lambda: None)
    monkeypatch.setattr(signal_live, "_on", False)
    monkeypatch.setattr(plugin_host, "_sessions", {})
    monkeypatch.setattr(plugin_host, "_providers", {
        **plugin_host._providers,
        "audio": lambda: {"driver": "wasapi", "device": "2D FHD LG TV, Windows WASAPI",
                          "samplerate": 48000, "blocksize": 512, "safe": False, "buffer": "auto"},
    })

    assert browser_direct.enabled() is True
    r = browser_audio._Router.__new__(browser_audio._Router)
    r.loop = None
    r.conns = set()
    r.active = None
    r.route = False
    r.tap = False
    r.target = None
    r.writer = None
    r._connecting = False
    r._retry_at = 0.0
    r.forwarded_bytes = 0
    r.dropped_frames = 0
    r.gap_pending = 0
    r._gap_logged_at = float("-inf")
    r._gap_timer = None
    r._tasks = set()
    r.refresh()
    assert r.route is True and r._direct_route is True

    # Waking direct browser audio opens the configured LG TV output device.
    browser_direct.wake(48000, playing=True)
    import time as _t
    for _ in range(50):
        if browser_direct.target() is not None:
            break
        _t.sleep(0.01)
    assert browser_direct.target() == (19191, "directkey", 48000)
    assert commands[-1][0] == "live"
    assert commands[-1][1]["device"] == "2D FHD LG TV, Windows WASAPI"

    # Reconfiguring audio settings updates the active direct browser stream immediately.
    browser_direct.reconfigure({"driver": "asio", "device": "SSL ASIO Driver 1, ASIO", "samplerate": 44100, "blocksize": 2048})
    assert commands[-1][0] == "reconfigure"
    assert commands[-1][1]["device"] == "SSL ASIO Driver 1, ASIO"

    # Stopping before a plugin opens releases the stream cleanly.
    browser_direct.stop_stream()
    assert browser_direct.target() is None
    browser_direct.close()


