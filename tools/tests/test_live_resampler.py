"""Unit, spectral, closed-loop DLL, and benchmark tests for app/hosting/live_resampler.py (WP-R)."""

from __future__ import annotations

import ast
import math
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import numpy as np
import pytest

from app.hosting.live_resampler import AdaptiveResampler, LiveRateMatcher, RateController


def _measure_thdn_db(signal_1d: np.ndarray, sample_rate: float, fundamental_hz: float) -> float:
    """Compute THD+N in dB using an FFT with a periodic Hann window."""
    x = np.asarray(signal_1d, dtype=np.float64)
    n = x.shape[0]
    # Periodic Hann window has rapid -18 dB/octave sidelobe roll-off and zero coherent leakage.
    window = 0.5 - 0.5 * np.cos(2.0 * math.pi * np.arange(n, dtype=np.float64) / n)
    spec = np.fft.rfft(x * window)
    power = np.abs(spec) ** 2

    bin_f = int(round(fundamental_hz * n / sample_rate))
    # Exclude DC (0..3) and integrate fundamental within +-16 bins (~16 Hz on ~1 s window,
    # well below the 2nd harmonic at 2 kHz).
    half_bw = 16
    lo = max(0, bin_f - half_bw)
    hi = min(power.shape[0], bin_f + half_bw + 1)
    fund_power = float(np.sum(power[lo:hi]))

    noise = power.copy()
    noise[:4] = 0.0
    noise[lo:hi] = 0.0
    noise_power = float(np.sum(noise))
    if noise_power <= 0.0:
        return -200.0
    return 10.0 * math.log10(noise_power / fund_power)


def test_pure_numpy_no_other_app_imports():
    mod_path = Path(__file__).resolve().parents[2] / "app" / "hosting" / "live_resampler.py"
    tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not any(name == "app" or name.startswith("app.") for name in imported)
    assert not any(name == "sounddevice" for name in imported)


@pytest.mark.parametrize("rate", [44100, 48000])
def test_ratio_one_passthrough_is_bit_near_exact_after_latency(rate: int):
    rng = np.random.default_rng(7)
    n_frames = 16384
    t = np.arange(n_frames, dtype=np.float64) / rate
    ch0 = 0.45 * np.sin(2.0 * math.pi * 997.0 * t) + 0.15 * rng.standard_normal(n_frames)
    ch1 = 0.45 * np.cos(2.0 * math.pi * 3125.0 * t) - 0.15 * rng.standard_normal(n_frames)
    src = np.stack([ch0, ch1], axis=0).astype(np.float32)

    resampler = AdaptiveResampler(rate, rate, channels=2)
    chunks = []
    cursor = 0
    for step in (1, 7, 64, 255, 1024, 4096):
        if cursor >= n_frames:
            break
        chunks.append(resampler.process(src[:, cursor : cursor + step]))
        cursor += step
    if cursor < n_frames:
        chunks.append(resampler.process(src[:, cursor:]))

    out = np.concatenate(chunks, axis=1)
    assert out.dtype == np.float32
    assert out.flags["C_CONTIGUOUS"]
    lat = resampler.latency_frames
    expected = src[:, lat : lat + out.shape[1]]
    assert out.shape == expected.shape
    assert float(np.max(np.abs(out - expected))) < 1e-6


@pytest.mark.parametrize(
    ("in_rate", "out_rate", "eps", "limit_db"),
    [
        (44100, 48000, 0.0, -80.0),
        (48000, 44100, 0.0, -80.0),
        (48000, 48000, 500e-6, -100.0),
    ],
)
def test_sine_1khz_thdn_below_threshold(in_rate: int, out_rate: int, eps: float, limit_db: float):
    # Generate >2.2 s so we can take a clean 2.0 s FFT window well past any edge.
    n_in = int(2.3 * in_rate)
    t = np.arange(n_in, dtype=np.float64) / in_rate
    src = np.stack(
        [
            0.5 * np.sin(2.0 * math.pi * 1000.0 * t),
            0.5 * np.cos(2.0 * math.pi * 1000.0 * t),
        ],
        axis=0,
    ).astype(np.float32)

    resampler = AdaptiveResampler(in_rate, out_rate, channels=2)
    resampler.set_ratio_trim(eps)
    out = resampler.process(src)

    win_len = 2 * out_rate  # 2.0 s coherent window (2000 cycles at eps=0, 2001 cycles at +500 ppm)
    assert out.shape[1] >= win_len + 64
    f_out = 1000.0 * (1.0 + eps)
    for ch in range(2):
        thdn = _measure_thdn_db(out[ch, 32 : 32 + win_len], out_rate, f_out)
        assert thdn < limit_db, f"ch={ch} {in_rate}->{out_rate} eps={eps}: THD+N={thdn:.2f} dB"

    # Also verify with standard np.hanning on a 65536-sample power-of-two window.
    seg = out[0, 32 : 32 + 65536].astype(np.float64)
    spec = np.fft.rfft(seg * np.hanning(seg.shape[0]))
    mag2 = np.abs(spec) ** 2
    pk = int(np.argmax(mag2))
    fund = float(np.sum(mag2[max(0, pk - 32) : pk + 33]))
    mag2[:4] = 0.0
    mag2[max(0, pk - 32) : pk + 33] = 0.0
    thdn_hann = 10.0 * math.log10(float(np.sum(mag2)) / fund)
    assert thdn_hann < -80.0


@pytest.mark.parametrize(("in_rate", "out_rate"), [(44100, 48000), (48000, 44100)])
def test_continuity_across_200_random_chunk_sizes(in_rate: int, out_rate: int):
    rng = np.random.default_rng(20261125)
    chunk_sizes = rng.integers(0, 1500, size=200)
    chunk_sizes[0] = 1
    chunk_sizes[1] = 0
    chunk_sizes[2] = 3
    total_in = int(np.sum(chunk_sizes)) + 512

    t = np.arange(total_in, dtype=np.float64) / in_rate
    src = np.stack(
        [
            0.5 * np.sin(2.0 * math.pi * 1000.0 * t),
            0.5 * np.cos(2.0 * math.pi * 1000.0 * t),
        ],
        axis=0,
    ).astype(np.float32)

    resampler = AdaptiveResampler(in_rate, out_rate, channels=2)
    outputs = []
    pos = 0
    for sz in chunk_sizes:
        n = int(sz)
        outputs.append(resampler.process(src[:, pos : pos + n]))
        pos += n
    outputs.append(resampler.process(src[:, pos:]))

    out = np.concatenate(outputs, axis=1)
    assert out.shape[1] > 1000
    ideal_step = 2.0 * 0.5 * math.sin(math.pi * 1000.0 / out_rate)
    max_step = float(np.max(np.abs(np.diff(out, axis=1))))
    assert max_step <= 1.05 * ideal_step


@pytest.mark.parametrize(("in_rate", "out_rate", "eps"), [(44100, 48000, 0.0), (48000, 44100, -175e-6)])
def test_chunking_invariance_including_ratio_ramp(in_rate: int, out_rate: int, eps: float):
    rng = np.random.default_rng(99)
    n_total = 32768
    t = np.arange(n_total, dtype=np.float64) / in_rate
    src = np.stack(
        [
            0.4 * np.sin(2.0 * math.pi * 440.0 * t) + 0.1 * np.sin(2.0 * math.pi * 4100.0 * t),
            0.4 * np.cos(2.0 * math.pi * 880.0 * t) - 0.1 * np.cos(2.0 * math.pi * 2750.0 * t),
        ],
        axis=0,
    ).astype(np.float32)

    # Reference: single monolithic block (after optional warmup + set_ratio_trim).
    warmup = 2048
    r_ref = AdaptiveResampler(in_rate, out_rate, channels=2)
    out_ref_1 = r_ref.process(src[:, :warmup])
    r_ref.set_ratio_trim(eps)
    out_ref_2 = r_ref.process(src[:, warmup:])
    out_ref = np.concatenate([out_ref_1, out_ref_2], axis=1)

    # Chunked: split both warmup and post-trim regions into irregular chunk sizes (including 0 and 1).
    r_chk = AdaptiveResampler(in_rate, out_rate, channels=2)
    parts = []
    cur = 0
    while cur < warmup:
        step = min(warmup - cur, int(rng.choice([0, 1, 2, 7, 31, 128, 513])))
        parts.append(r_chk.process(src[:, cur : cur + step]))
        cur += step
    r_chk.set_ratio_trim(eps)
    while cur < n_total:
        step = min(n_total - cur, int(rng.choice([0, 1, 3, 19, 64, 257, 1024])))
        parts.append(r_chk.process(src[:, cur : cur + step]))
        cur += step
    out_chk = np.concatenate(parts, axis=1)

    assert out_chk.shape == out_ref.shape
    assert float(np.max(np.abs(out_chk - out_ref))) < 1e-6


def test_rate_controller_clamp_slew_and_reset():
    slew_limit = 80e-6  # 80 ppm/s configurable slew limit
    dll = RateController(
        target_frames=4000.0,
        sample_rate=48000.0,
        max_eps=500e-6,
        max_slew_per_s=slew_limit,
    )
    dt = 0.05
    prev = 0.0
    for _ in range(400):
        eps = dll.update(fill_frames=50000.0, dt_s=dt)
        assert abs(eps - prev) <= slew_limit * dt + 1e-12
        assert -500e-6 <= eps <= 500e-6
        prev = eps
    assert eps == pytest.approx(500e-6, abs=1e-9)

    for _ in range(600):
        eps = dll.update(fill_frames=0.0, dt_s=dt)
        assert abs(eps - prev) <= slew_limit * dt + 1e-12
        assert -500e-6 <= eps <= 500e-6
        prev = eps
    assert eps == pytest.approx(-500e-6, abs=1e-9)

    dll.reset()
    assert dll.eps == 0.0
    assert dll.filtered_error_frames == 0.0
    assert dll.update(fill_frames=4000.0, dt_s=0.02) == pytest.approx(0.0, abs=1e-12)


def test_closed_loop_60s_drift_convergence_and_audio_continuity():
    in_rate = 44100
    out_rate = 48000
    true_ppm = 200.0
    prod_rate = in_rate * (1.0 + true_ppm * 1e-6)
    target_frames = 3840  # 80 ms ring target at 48 kHz
    cb_frames = 256
    prod_chunk = 256
    dt_cb = cb_frames / out_rate
    n_callbacks = int(round(60.0 / dt_cb))

    matcher = LiveRateMatcher(in_rate, out_rate, target_frames=target_frames, channels=2)

    # Pre-warm resampler lookahead and seed ring cleanly at target_frames with continuous 1 kHz sine.
    prod_sample_idx = 0

    def _make_in_block(frames: int) -> np.ndarray:
        nonlocal prod_sample_idx
        idx = prod_sample_idx + np.arange(frames, dtype=np.float64)
        prod_sample_idx += frames
        phase = (2.0 * math.pi * 1000.0 / in_rate) * idx
        return np.stack([0.5 * np.sin(phase), 0.5 * np.cos(phase)], axis=0).astype(np.float32)

    # Prime the ring to target_frames using the resampler itself so phase is seamless.
    ring_chunks: list[np.ndarray] = []
    ring_fill = 0
    while ring_fill < target_frames + cb_frames:
        primed = matcher.process(_make_in_block(prod_chunk))
        if primed.shape[1] > 0:
            ring_chunks.append(primed)
            ring_fill += primed.shape[1]

    ring_buf = np.concatenate(ring_chunks, axis=1)
    # Trim excess priming from the front? No — advance consumer cursor to start at exact target_frames!
    start_trim = ring_buf.shape[1] - target_frames
    ring_list: list[np.ndarray] = [ring_buf[:, start_trim:]]
    ring_fill = target_frames

    # Producer fractional sample accumulator starting mid-chunk so mean fill is centered at target_frames.
    prod_acc = 0.5 * prod_chunk
    fills = np.empty(n_callbacks, dtype=np.float64)
    eps_ppm = np.empty(n_callbacks, dtype=np.float64)
    consumed_blocks: list[np.ndarray] = []

    read_head = 0  # frame offset inside ring_list[0]

    def _pop_ring(frames: int) -> np.ndarray:
        nonlocal ring_fill, read_head
        assert ring_fill >= frames, f"ring underrun: {ring_fill} < {frames}"
        out = np.empty((2, frames), dtype=np.float32)
        written = 0
        while written < frames:
            front = ring_list[0]
            avail = front.shape[1] - read_head
            take = min(frames - written, avail)
            out[:, written : written + take] = front[:, read_head : read_head + take]
            written += take
            read_head += take
            if read_head == front.shape[1]:
                ring_list.pop(0)
                read_head = 0
        ring_fill -= frames
        return out

    for i in range(n_callbacks):
        prod_acc += prod_rate * dt_cb
        while prod_acc >= prod_chunk:
            prod_acc -= prod_chunk
            resampled = matcher.process(_make_in_block(prod_chunk))
            if resampled.shape[1] > 0:
                ring_list.append(resampled)
                ring_fill += resampled.shape[1]

        consumed_blocks.append(_pop_ring(cb_frames))
        eps = matcher.update_rate(ring_fill, dt_cb)
        fills[i] = ring_fill
        eps_ppm[i] = eps * 1e6

    # 1) Ring fill stays within +-10% of target across the entire 60-second run.
    max_rel_fill_err = float(np.max(np.abs(fills - target_frames))) / target_frames
    assert max_rel_fill_err < 0.10, f"max relative fill deviation={max_rel_fill_err:.4f}"

    # 2) DLL ratio trim converges near true +200 ppm over the final 15 seconds.
    tail = eps_ppm[int(0.75 * n_callbacks) :]
    assert float(np.mean(tail)) == pytest.approx(true_ppm, abs=15.0)
    assert abs(float(eps_ppm[-1]) - true_ppm) < 35.0

    # 3) Zero output discontinuity across all 2,880,000 stereo output samples (60 seconds).
    full_out = np.concatenate(consumed_blocks, axis=1)
    assert full_out.shape == (2, n_callbacks * cb_frames)
    # Effective output tone is ~1000 Hz (producer is 1000*(1+200ppm) Hz, resampled to 1000 Hz).
    ideal_step = 2.0 * 0.5 * math.sin(math.pi * 1000.0 / out_rate)
    max_step = float(np.max(np.abs(np.diff(full_out, axis=1))))
    assert max_step <= 1.05 * ideal_step


def test_dll_stability_with_2048_frame_jittered_bursts():
    in_rate = 44100.0
    out_rate = 48000.0
    drift_ppm = 150.0
    prod_rate = in_rate * (1.0 + drift_ppm * 1e-6)
    burst_frames = 2048
    # Target depth absorbs 2048-frame (~46.4 ms) bursts + +-18 ms timing jitter without >20% swing.
    target_frames = 14400.0
    cb_frames = 256
    dt_cb = cb_frames / out_rate
    duration_s = 60.0
    n_callbacks = int(round(duration_s / dt_cb))

    rng = np.random.default_rng(314159)
    burst_period = burst_frames / prod_rate
    n_bursts = int(duration_s / burst_period) + 4
    nominal_times = (np.arange(n_bursts, dtype=np.float64) + 0.5) * burst_period
    jitter_s = rng.uniform(-0.018, 0.018, size=n_bursts)
    arrival_times = np.sort(np.maximum(0.0, nominal_times + jitter_s))

    dll = RateController(target_frames=target_frames, sample_rate=out_rate)
    fill = target_frames
    b_idx = 0
    fills = np.empty(n_callbacks, dtype=np.float64)
    filt_errs = np.empty(n_callbacks, dtype=np.float64)

    for step in range(n_callbacks):
        t_now = (step + 1) * dt_cb
        while b_idx < n_bursts and arrival_times[b_idx] <= t_now:
            ratio = (in_rate / out_rate) * (1.0 + dll.eps)
            fill += burst_frames / ratio
            b_idx += 1
        fill -= cb_frames
        eps = dll.update(fill, dt_cb)
        assert -500e-6 <= eps <= 500e-6
        fills[step] = fill
        filt_errs[step] = dll.filtered_error_frames

    # Raw fill (including the 2048-frame burst + jitter sawtooth) stays within +-20% of target.
    assert float(np.max(np.abs(fills - target_frames))) / target_frames < 0.20
    # And the low-pass filtered DLL trajectory shows zero growing oscillation (< 5% of target).
    assert float(np.max(np.abs(filt_errs))) / target_frames < 0.05


def test_live_rate_matcher_pull_helper():
    matcher = LiveRateMatcher(48000, 48000, target_frames=2048, channels=2)
    blk = np.zeros((2, 1024), dtype=np.float32)
    out = matcher.pull(ring_fill_frames=2400, input_block=blk)
    assert out.dtype == np.float32
    assert out.shape[0] == 2
    assert matcher.eps > 0.0
    matcher.reset()
    assert matcher.eps == 0.0


def test_benchmark_1024_stereo_block_under_budget():
    resampler = AdaptiveResampler(44100, 48000, channels=2)
    resampler.set_ratio_trim(125e-6)
    rng = np.random.default_rng(101)
    block = rng.standard_normal((2, 1024)).astype(np.float32) * 0.25

    # Warm up tables and scratch buffers.
    for _ in range(10):
        resampler.process(block)

    iters = 400
    t0 = time.perf_counter()
    for _ in range(iters):
        out = resampler.process(block)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0 / iters

    assert out.shape[0] == 2 and out.shape[1] > 1000
    assert elapsed_ms < 3.0, f"1024-frame stereo block took {elapsed_ms:.3f} ms (>= 3.0 ms)"
