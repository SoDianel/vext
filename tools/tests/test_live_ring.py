"""Tests for app/hosting/live_ring.py (WP-O, spec 4.4): SPSC ring, CallbackFeeder, fades, soft limiter, RT allocations, priming."""

from __future__ import annotations

import collections
import math
from pathlib import Path
import random
import subprocess
import sys
import threading
import time
import tracemalloc
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.hosting import live_ring
from app.hosting.live_ring import SOFT_KNEE, CallbackFeeder, SpscRing, prime, soft_limit_inplace


def _buf_for(frames: int, channels: int = 2) -> tuple[bytearray, np.ndarray]:
    raw = bytearray(frames * channels * 4)
    view = np.frombuffer(raw, dtype=np.float32).reshape((frames, channels))
    return raw, view


def test_module_has_no_host_worker_or_sounddevice_imports():
    code = (
        "import sys; import app.hosting.live_ring; "
        "assert 'app.host_worker' not in sys.modules; "
        "assert 'host_worker' not in sys.modules; "
        "assert 'sounddevice' not in sys.modules"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr


def test_spsc_ring_validation_and_clear_only_when_stopped():
    with pytest.raises(ValueError):
        SpscRing(0)
    with pytest.raises(ValueError):
        SpscRing(64, channels=0)

    ring = SpscRing(32, channels=2)
    with pytest.raises(ValueError):
        ring.write(np.zeros((8,), dtype=np.float32))
    with pytest.raises(ValueError):
        ring.write(np.zeros((8, 3), dtype=np.float32))
    with pytest.raises(ValueError):
        ring.read_into(np.zeros((8, 1), dtype=np.float32))

    data = np.ones((20, 2), dtype=np.float32) * 0.25
    assert ring.write(data) == 20
    assert ring.fill == 20 and ring.space == 12

    # Partial write when nearly full; 0 when completely full.
    assert ring.write(data) == 12
    assert ring.fill == 32 and ring.space == 0
    assert ring.write(data) == 0

    # clear() must fail while running, succeed once stopped, and start() resumes.
    with pytest.raises(RuntimeError):
        ring.clear()
    ring.stop()
    assert ring.stopped is True
    ring.clear()
    assert ring.fill == 0 and ring.write_pos == 0 and ring.read_pos == 0
    ring.start()
    assert ring.stopped is False


def test_spsc_ring_wrap_around_random_sizes_against_deque():
    rng = random.Random(20261125)
    capacity = 137  # prime capacity stresses non-power-of-two wrap boundaries
    channels = 2
    ring = SpscRing(capacity, channels=channels)
    ref: collections.deque[tuple[float, float]] = collections.deque()

    seq = 0
    out_scratch = np.empty((capacity + 40, channels), dtype=np.float32)

    for _ in range(2500):
        if rng.random() < 0.55:
            n = rng.randint(0, capacity + 30)
            if n > 0:
                c0 = np.arange(seq, seq + n, dtype=np.float32)
                c1 = -c0 * 0.5
                blk = np.stack([c0, c1], axis=1)
            else:
                blk = np.zeros((0, channels), dtype=np.float32)
            wrote = ring.write(blk)
            expected_write = min(n, capacity - len(ref))
            assert wrote == expected_write
            for i in range(wrote):
                ref.append((float(blk[i, 0]), float(blk[i, 1])))
            seq += wrote
        else:
            n = rng.randint(0, capacity + 30)
            target = out_scratch[:n]
            target.fill(np.nan)
            got = ring.read_into(target)
            expected_read = min(n, len(ref))
            assert got == expected_read
            for i in range(got):
                exp0, exp1 = ref.popleft()
                assert target[i, 0] == exp0
                assert target[i, 1] == exp1
            if got < n:
                assert np.isnan(target[got:]).all()

        assert ring.fill == len(ref)
        assert ring.write_pos >= ring.read_pos
        assert ring.write_pos - ring.read_pos == len(ref)

    # Cursors wrapped around capacity many times monotonically.
    assert ring.write_pos > capacity * 50


def test_soft_limiter_transparent_below_knee_and_bounded_above():
    quiet = np.array(
        [[0.0, 0.25], [-0.5, -0.89], [0.88, 0.0], [-0.89, 0.89], [0.7, -0.1]],
        dtype=np.float32,
    )
    buf = quiet.copy()
    soft_limit_inplace(buf)
    assert np.array_equal(buf, quiet)

    # Wide sweep including extreme overloads: never exceeds 1.0, monotonic, C1-smooth across 0.89.
    sweep = np.linspace(-25.0, 25.0, 8192, dtype=np.float32)
    stereo = np.stack([sweep, -sweep], axis=1)
    limited = stereo.copy()
    soft_limit_inplace(limited)

    assert limited.dtype == np.float32
    assert float(np.abs(limited).max()) <= 1.0
    assert limited[0, 0] == pytest.approx(-1.0, abs=1e-6)
    assert limited[-1, 0] == pytest.approx(1.0, abs=1e-6)

    # Exact formula check above knee: 0.89 + 0.11 * tanh((|x| - 0.89) / 0.11)
    a = np.abs(stereo)
    room = 1.0 - SOFT_KNEE
    expected = np.where(
        a > np.float32(SOFT_KNEE),
        np.copysign(SOFT_KNEE + room * np.tanh((a - SOFT_KNEE) / room), stereo),
        stereo,
    ).astype(np.float32)
    expected = np.clip(expected, -1.0, 1.0)
    assert np.allclose(limited, expected, atol=1e-6)

    diffs = np.diff(limited[:, 0])
    assert np.all(diffs >= -1e-6)
    # Test through CallbackFeeder with gain > 1 pushing signal into limiter.
    ring = SpscRing(256, channels=2)
    feeder = CallbackFeeder(ring, sample_rate=48000, gain=4.0)
    ring.write(np.full((64, 2), 0.8, dtype=np.float32))
    raw, view = _buf_for(64)
    feeder(raw, 64, None, None)
    assert float(np.abs(view).max()) <= 1.0
    assert float(view.min()) > SOFT_KNEE


def test_prime_behaviour_keeps_silent_without_underruns_until_filled():
    ring = SpscRing(4096, channels=2)
    feeder = CallbackFeeder(ring, sample_rate=48000)

    # Arm prime threshold via helper: requires 1024 frames before first output.
    assert prime(feeder, 1024) is False
    raw, view = _buf_for(512)
    view.fill(1.0)

    # Empty ring while unprimed -> silent output, zero underruns.
    feeder(raw, 512, None, None)
    assert np.all(view == 0.0)
    snap = feeder.snapshot()
    assert snap["underruns"] == 0 and snap["frames_missing"] == 0 and snap["primed"] is False

    # Partial fill (600 < 1024) -> still unprimed, silent, zero underruns, frames stay in ring!
    ramp_part1 = np.full((600, 2), 0.25, dtype=np.float32)
    ring.write(ramp_part1)
    view.fill(1.0)
    feeder(raw, 512, None, None)
    assert np.all(view == 0.0)
    assert ring.fill == 600
    assert feeder.snapshot()["underruns"] == 0

    # Top up to 1100 >= 1024 -> prime latches True and plays from sample 0!
    ramp_part2 = np.full((500, 2), 0.5, dtype=np.float32)
    ring.write(ramp_part2)
    assert prime(feeder, 1024) is True
    feeder(raw, 512, None, None)
    assert np.allclose(view, 0.25)
    assert ring.fill == 588  # below 1024 now, yet stays latched!
    assert feeder.primed is True

    # Drain past remaining 588 frames -> post-prime shortage DOES count an underrun.
    feeder(raw, 512, None, None)  # 76 frames left
    feeder(raw, 512, None, None)  # shortage of 436 frames!
    snap2 = feeder.snapshot()
    assert snap2["underruns"] == 1
    assert snap2["frames_missing"] == 436


def test_shortage_cosine_fade_out_recovery_fade_in_and_status_underflow():
    rate = 48000
    ring = SpscRing(4096, channels=2)
    feeder = CallbackFeeder(ring, sample_rate=rate)

    # Write 300 frames at +0.8, then call 512-frame callback -> 212 missing frames,
    # fade-out length at 48 kHz / 5 ms is 240 frames, so fade spans into next callback!
    ring.write(np.full((300, 2), 0.8, dtype=np.float32))
    raw1, view1 = _buf_for(512)
    raw2, view2 = _buf_for(512)
    feeder(raw1, 512, None, None)
    feeder(raw2, 512, None, None)  # finishes remaining 28 fade-out frames, then pure silence

    combined = np.concatenate([view1, view2], axis=0)
    # First 300 samples are exact 0.8; sample 300 holds 0.8; by 300 + 240 = 540 it reaches 0.0.
    assert np.allclose(combined[:300], 0.8)
    assert combined[300, 0] == pytest.approx(0.8, abs=1e-6)
    assert np.all(combined[540:] == 0.0)
    # Smooth everywhere across callback boundary: max step <= 0.8 * pi / (2 * 239) ~= 0.0053
    max_step_out = float(np.abs(np.diff(combined[:, 0])).max())
    assert max_step_out < 0.008

    # Recovery after silence: write steady -0.7, verify 3 ms (144 frames) smooth fade-in from 0.0.
    ring.write(np.full((512, 2), -0.7, dtype=np.float32))
    raw3, view3 = _buf_for(512)
    feeder(raw3, 512, None, SimpleNamespace(output_underflow=True))

    assert abs(float(view3[0, 0])) < 0.001  # starts smoothly from silence
    assert np.allclose(view3[144:], -0.7, atol=1e-6)  # reaches full level after 3 ms
    recovery_stream = np.concatenate([view2[-4:, 0], view3[:, 0]])
    assert float(np.abs(np.diff(recovery_stream)).max()) < 0.01

    snap = feeder.snapshot()
    assert snap["output_underflows"] == 1
    assert snap["underruns"] == 3  # 2 shortage callbacks + 1 status.output_underflow callback
    assert snap["max_callback_seconds"] > 0.0

    # Micro-stall (< 5 ms): shortage of only 40 frames (still mid-fade-out at ~0.77), then immediate recovery!
    ring_micro = SpscRing(2048, channels=2)
    feeder_micro = CallbackFeeder(ring_micro, sample_rate=rate)
    ring_micro.write(np.full((472, 2), 0.8, dtype=np.float32))  # 40 frames short of 512
    raw_m1, view_m1 = _buf_for(512)
    feeder_micro(raw_m1, 512, None, None)
    assert float(view_m1[-1, 0]) > 0.5  # still mid-fade-out, NOT silent yet

    ring_micro.write(np.full((512, 2), 0.8, dtype=np.float32))
    raw_m2, view_m2 = _buf_for(512)
    feeder_micro(raw_m2, 512, None, None)
    micro_stream = np.concatenate([view_m1[:, 0], view_m2[:, 0]])
    assert float(np.abs(np.diff(micro_stream)).max()) < 0.008  # zero step across micro-stall recovery!


def test_spsc_threaded_stress_exact_ramp_and_click_free_stall():
    rate = 48000
    block = 512
    total_frames = 512 * 120  # 61,440 frames

    # --- Part 1: Producer keeps ahead with random chunk sizes -> exact ramp, zero gaps ---
    ring = SpscRing(capacity_frames=16384, channels=2)
    feeder = CallbackFeeder(ring, sample_rate=rate, prime_frames=4096)

    # Ramp stays within [-0.85, 0.85] so gain=1.0 + soft_limit is bit-transparent.
    idx_all = np.arange(total_frames, dtype=np.float32)
    ramp_l = -0.8 + (idx_all / total_frames) * 1.6
    ramp_r = 0.8 - (idx_all / total_frames) * 1.6
    expected_ramp = np.stack([ramp_l, ramp_r], axis=1).astype(np.float32)

    prod_done = threading.Event()

    def producer_ahead() -> None:
        rng = random.Random(101)
        pos = 0
        while pos < total_frames:
            chunk_len = min(rng.randint(1, 900), total_frames - pos)
            wrote = ring.write(expected_ramp[pos : pos + chunk_len])
            if wrote == 0:
                time.sleep(0.0002)
            else:
                pos += wrote
        prod_done.set()

    t_prod = threading.Thread(target=producer_ahead, daemon=True)
    t_prod.start()

    raw, view = _buf_for(block)
    collected: list[np.ndarray] = []
    consumed_frames = 0
    while consumed_frames < total_frames:
        # Keep producer comfortably ahead once primed (simulate steady real-time pacing).
        while not prod_done.is_set() and ring.fill < (4096 if not feeder.primed else block * 2):
            time.sleep(0.0002)
        feeder(raw, block, None, None)
        if feeder.frames_rendered > consumed_frames:
            newly = feeder.frames_rendered - consumed_frames
            collected.append(view[:newly].copy())
            consumed_frames = feeder.frames_rendered

    t_prod.join(timeout=5.0)
    got_ramp = np.concatenate(collected, axis=0)
    assert got_ramp.shape == expected_ramp.shape
    assert np.array_equal(got_ramp, expected_ramp)
    snap_ok = feeder.snapshot()
    assert snap_ok["underruns"] == 0
    assert snap_ok["frames_missing"] == 0

    # --- Part 2: Deliberate producer stall -> underruns > 0, NO sample-to-sample jump > fade bound ---
    ring2 = SpscRing(capacity_frames=8192, channels=2)
    feeder2 = CallbackFeeder(ring2, sample_rate=rate, prime_frames=2048)

    stall_frames = 512 * 60
    t_vec = np.arange(stall_frames, dtype=np.float64) / rate
    # Smooth 110 Hz stereo signal at amplitude 0.75 (max natural step = 0.75 * 2*pi*110/48000 = 0.0108).
    sig = np.stack(
        [0.75 * np.sin(2.0 * math.pi * 110.0 * t_vec), 0.75 * np.cos(2.0 * math.pi * 110.0 * t_vec)],
        axis=1,
    ).astype(np.float32)

    primed_ready = threading.Event()
    trigger_drain = threading.Event()
    resume_producer = threading.Event()
    prod2_done = threading.Event()

    def producer_stalling() -> None:
        rng = random.Random(202)
        pos = 0
        stall_at = 512 * 20
        while pos < stall_frames:
            if pos >= 2048 and not primed_ready.is_set():
                primed_ready.set()
            if pos >= stall_at and not trigger_drain.is_set():
                trigger_drain.set()
                resume_producer.wait(timeout=5.0)
            limit = stall_at - pos if (pos < stall_at and not trigger_drain.is_set()) else stall_frames - pos
            chunk_len = min(rng.randint(17, 600), limit)
            wrote = ring2.write(sig[pos : pos + chunk_len])
            if wrote == 0:
                time.sleep(0.0002)
            else:
                pos += wrote
        prod2_done.set()

    t_prod2 = threading.Thread(target=producer_stalling, daemon=True)
    t_prod2.start()
    assert primed_ready.wait(timeout=5.0)

    raw2, view2 = _buf_for(block)
    out_blocks: list[np.ndarray] = []
    stalled_callbacks = 0
    while not (prod2_done.is_set() and ring2.fill == 0):
        if not trigger_drain.is_set() and not prod2_done.is_set():
            while ring2.fill < block and not trigger_drain.is_set():
                time.sleep(0.0002)
        feeder2(raw2, block, None, None)
        out_blocks.append(view2.copy())
        if trigger_drain.is_set() and not resume_producer.is_set():
            if ring2.fill == 0:
                stalled_callbacks += 1
                if stalled_callbacks >= 8:  # hold starved across multiple callbacks, then recover
                    resume_producer.set()

    t_prod2.join(timeout=5.0)
    full_out = np.concatenate(out_blocks, axis=0)
    snap_stall = feeder2.snapshot()
    assert snap_stall["underruns"] > 0
    assert snap_stall["frames_missing"] > 0

    # Max fade envelope step over 3 ms (144 frames) for |x| <= 0.75 + natural 110 Hz step (~0.0108):
    # bound is ~0.020, whereas an unfaded discontinuity would jump up to ~0.75!
    fade_in_max_env_step = (math.pi / (2.0 * feeder2._fade_in_len)) * 0.75
    natural_signal_max_step = 0.75 * (2.0 * math.pi * 110.0 / rate)
    allowed_jump = fade_in_max_env_step + natural_signal_max_step + 1e-3

    max_jump = float(np.abs(np.diff(full_out, axis=0)).max())
    assert max_jump <= allowed_jump, f"max sample jump {max_jump:.5f} > allowed {allowed_jump:.5f}"


def test_callback_zero_net_allocations_over_10000_callbacks():
    ring = SpscRing(capacity_frames=8192, channels=2)
    feeder = CallbackFeeder(ring, sample_rate=48000, gain=1.25)
    raw = bytearray(512 * 2 * 4)
    status = SimpleNamespace(output_underflow=False)

    # Loud signal (0.85 * 1.25 = 1.0625 > 0.89) exercises gain AND active tanh soft-limiter path!
    block_in = np.full((512, 2), 0.85, dtype=np.float32)

    def run_callbacks(n: int) -> None:
        for _ in range(n):
            ring.write(block_in)
            feeder(raw, 512, 0.0, status)

    tracemalloc.start()
    try:
        # Warm up workspace, cached buffer view, and Python's specializing interpreter.
        run_callbacks(250)
        # Also warm up shortage + recovery paths once.
        feeder(raw, 512, 0.0, status)
        ring.write(block_in)
        feeder(raw, 512, 0.0, status)

        cur_before, _ = tracemalloc.get_traced_memory()
        run_callbacks(10_000)
        cur_after, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    net_alloc = cur_after - cur_before
    assert net_alloc <= 0, f"Expected 0 net bytes allocated over 10,000 callbacks, got {net_alloc}"

    # Distinct frames values preallocate workspace once per distinct frames size, and fresh
    # per-callback buffer wrappers (like PortAudio/CFFI buffer objects) also yield 0 net allocations.
    raw_256 = bytearray(256 * 2 * 4)
    block_256 = np.full((256, 2), 0.5, dtype=np.float32)
    feeder.warm_up(256, raw_256)
    assert set(feeder._workspaces.keys()) == {256, 512}

    def run_fresh_views(n: int) -> None:
        for _ in range(n):
            ring.write(block_256)
            feeder(memoryview(raw_256), 256, 0.0, status)

    tracemalloc.start()
    try:
        run_fresh_views(100)
        c0, _ = tracemalloc.get_traced_memory()
        run_fresh_views(2_000)
        c1, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert (c1 - c0) <= 0
