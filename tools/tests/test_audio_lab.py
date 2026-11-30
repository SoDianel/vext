"""Audio lab (WP-0): click detector, synthetic sender, lab runner smoke. No audio device is used."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import numpy as np
import pytest

from app import host_worker as hw
from tools.audio_lab import click_detector as cd
from tools.audio_lab import lab_runner
from tools.audio_lab.engines import ENGINES
from tools.audio_lab.synth_sender import BROWSER_CHUNK, SynthSender, frames_from_bytes

RATE = 44100
AMP = 10 ** (-12 / 20)  # -12 dBFS, the sender's default level


def _stereo(x):
    return np.stack([x, x], axis=1).astype(np.float32)


def _sine(seconds=5.0, hz=997.0, rate=RATE):
    t = np.arange(int(seconds * rate)) / rate
    return (AMP * np.sin(2 * np.pi * hz * t)).astype(np.float32)


def _mix(seconds=5.0, rate=RATE):
    t = np.arange(int(seconds * rate)) / rate
    return (0.2 * np.sin(2 * np.pi * 440 * t) + 0.15 * np.sin(2 * np.pi * 3100 * t)).astype(np.float32)


def _log_sweep(seconds=10.0, f0=20.0, f1=20000.0, rate=RATE):
    n = int(seconds * rate)
    t = np.arange(n) / rate
    k = np.log(f1 / f0) / (n / rate)
    return (AMP * np.sin(2 * np.pi * f0 * (np.exp(k * t) - 1.0) / k)).astype(np.float32)


# ---------- click detector ----------

def test_clean_sine_reports_no_clicks_or_dropouts():
    s = _stereo(_sine())
    assert cd.detect_clicks(s, RATE) == []
    assert cd.detect_dropouts(s, RATE) == []


def test_clean_sine_with_known_frequency_reports_no_clicks():
    s = _stereo(_sine())
    assert cd.detect_clicks(s, RATE, expected_hz=997.0) == []


def test_clean_two_sine_mix_reports_no_clicks():
    assert cd.detect_clicks(_stereo(_mix()), RATE) == []


def test_clean_log_sweep_reports_no_clicks():
    s = _stereo(_log_sweep())
    assert cd.detect_clicks(s, RATE) == []
    assert cd.detect_dropouts(s, RATE) == []


def test_silence_reports_nothing():
    z = np.zeros((RATE, 2), dtype=np.float32)
    assert cd.detect_clicks(z, RATE) == []
    assert cd.detect_dropouts(z, RATE) == []  # silence is not a dropout: no signal on either side


def test_single_sample_discontinuity_is_one_click():
    x = _sine()
    x[100_000] += 0.05
    clicks = cd.detect_clicks(_stereo(x), RATE)
    assert len(clicks) == 1
    assert abs(clicks[0]["t_s"] - 100_000 / RATE) < 3 / RATE
    assert clicks[0]["magnitude"] > 0.02


def test_short_zero_gap_is_a_click_and_a_dropout():
    x = _sine()
    x[100_000:100_064] = 0.0  # 64 frames, about 1.45 ms
    s = _stereo(x)
    clicks = cd.detect_clicks(s, RATE)
    assert clicks, "the gap's edges must be flagged"
    assert abs(clicks[0]["t_s"] - 100_000 / RATE) < 4 / RATE
    drops = cd.detect_dropouts(s, RATE)
    assert len(drops) == 1
    assert drops[0]["t_s"] == pytest.approx(100_000 / RATE, abs=1e-6)
    assert drops[0]["duration_ms"] == pytest.approx(64 * 1000 / RATE, abs=0.01)


def test_sub_threshold_gap_is_not_a_dropout():
    x = _sine()
    x[100_000:100_010] = 0.0  # 10 frames, about 0.23 ms: below the 0.5 ms dropout length
    assert cd.detect_dropouts(_stereo(x), RATE) == []


def test_duplicated_block_is_flagged_at_both_edges():
    x = _sine()
    x[100_000:101_000] = x[20_000:21_000].copy()
    clicks = cd.detect_clicks(_stereo(x), RATE)
    starts = [c["t_s"] for c in clicks]
    assert any(abs(t - 100_000 / RATE) < 4 / RATE for t in starts)
    assert any(abs(t - 101_000 / RATE) < 4 / RATE for t in starts)


def test_phase_jump_is_one_click_at_the_jump():
    x = _sine()
    t = np.arange(x.size - 100_000) / RATE
    x[100_000:] = (AMP * np.sin(2 * np.pi * 997 * t + 1.0)).astype(np.float32)
    clicks = cd.detect_clicks(_stereo(x), RATE)
    assert len(clicks) == 1
    assert abs(clicks[0]["t_s"] - 100_000 / RATE) < 4 / RATE


def test_summarize_counts_match_the_lists():
    x = _sine()
    x[50_000] += 0.05
    x[80_000:80_100] = 0.0
    rep = cd.summarize(_stereo(x), RATE)
    assert rep["click_count"] == len(rep["clicks"]) >= 2
    assert rep["dropout_count"] == len(rep["dropouts"]) == 1
    assert rep["max_click_magnitude"] == max(c["magnitude"] for c in rep["clicks"])


# ---------- synthetic sender ----------

def test_sender_chunk_matches_worker_chunk():
    assert BROWSER_CHUNK == hw.BROWSER_CHUNK


def test_sender_stream_is_the_sine_at_nominal_rate():
    snd = SynthSender(in_rate=48000, freq_hz=997.0, level_dbfs=-12.0)
    msgs = list(snd.stream(1.0))
    frames = np.concatenate([frames_from_bytes(b) for _, b in msgs])
    n = np.arange(frames.shape[0])
    expect = AMP * np.sin(2 * np.pi * 997.0 * n / 48000)
    assert frames.shape[1] == 2
    assert np.allclose(frames[:, 0], expect, atol=1e-6)
    assert np.array_equal(frames[:, 0], frames[:, 1])
    assert all(len(b) == BROWSER_CHUNK * 8 for _, b in msgs)


def test_sender_clock_error_moves_chunk_times():
    fast = SynthSender(in_rate=44100, ppm=200)
    nominal = SynthSender(in_rate=44100)
    assert fast.ready_time(100) < nominal.ready_time(100)
    ratio = nominal.ready_time(1000) / fast.ready_time(1000)
    assert ratio == pytest.approx(1 + 200e-6, rel=1e-9)


def test_sender_jitter_holds_a_stall_then_delivers_backlog():
    # 100 ms stalls: longer than one 46 ms chunk, so the backlog is more than one chunk
    snd = SynthSender(in_rate=44100, jitter_ms=100, jitter_every_s=5.0)
    times = [t for t, _ in snd.stream(12.0)]
    assert times == sorted(times)
    # nothing is delivered while a stall holds: no send time inside (5, 5.1) or (10, 10.1)
    assert not [t for t in times if 5.0 < t < 5.1 or 10.0 < t < 10.1]
    # the backlog goes out at the end of each stall, all at once
    assert len([t for t in times if abs(t - 5.1) < 1e-9]) >= 2
    assert len([t for t in times if abs(t - 10.1) < 1e-9]) >= 2


def test_sender_loss_is_seeded_and_counted():
    a = SynthSender(in_rate=44100, loss=0.2, seed=7)
    b = SynthSender(in_rate=44100, loss=0.2, seed=7)
    ta = [t for t, _ in a.stream(10.0)]
    tb = [t for t, _ in b.stream(10.0)]
    assert ta == tb
    assert a.stats.chunks_lost > 0
    assert a.stats.chunks_sent + a.stats.chunks_lost == a.stats.chunks_ready
    assert a.stats.frames_lost == a.stats.chunks_lost * BROWSER_CHUNK


def test_sender_rejects_bad_options():
    with pytest.raises(ValueError):
        SynthSender(loss=1.0)
    with pytest.raises(ValueError):
        SynthSender(jitter_ms=10, jitter_every_s=0)


# ---------- lab runner (smoke) ----------

EXPECTED_KEYS = {"scenario", "engine", "config", "clicks", "dropouts", "engine_counters", "underruns",
                 "dropped_frames", "fill", "sender", "output", "gate_phase1", "notes"}


@pytest.mark.parametrize("impair", [
    {},
    {"ppm": 200.0, "jitter_ms": 30.0},
])
def test_runner_smoke_ten_seconds_has_expected_keys(impair):
    cfg = lab_runner.LabConfig(seconds=10.0, in_rate=48000, out_rate=44100, **impair)
    rep = lab_runner.run(cfg)
    assert EXPECTED_KEYS <= set(rep)
    assert {"count", "max_magnitude", "events", "events_truncated"} <= set(rep["clicks"])
    assert {"plugin_ms", "input_ms"} <= set(rep["fill"])
    assert {"min", "max", "mean"} <= set(rep["fill"]["plugin_ms"])
    assert rep["output"]["rate"] == 44100
    assert rep["output"]["seconds"] == pytest.approx(10.0, abs=0.05)
    assert rep["engine"] == "legacy"
    json.dumps(rep)  # serialisable as-is


def test_runner_is_deterministic_with_same_seed():
    cfg = lab_runner.LabConfig(seconds=10.0, in_rate=48000, out_rate=44100, ppm=200.0, jitter_ms=30.0, seed=3)
    assert lab_runner.run(cfg) == lab_runner.run(cfg)


def test_runner_measures_impairments_it_does_not_hide():
    # 1 % chunk loss makes the legacy path starve and splice: the lab must see it (it is a measurement, not a pass)
    rep = lab_runner.run(lab_runner.LabConfig(seconds=20.0, in_rate=44100, out_rate=44100, loss=0.01))
    assert rep["sender"]["chunks_lost"] > 0
    assert rep["underruns"] > 0
    assert rep["clicks"]["count"] > 0


def test_runner_leaves_host_worker_clock_alone():
    before = hw.time
    lab_runner.run(lab_runner.LabConfig(seconds=2.0))
    assert hw.time is before


def test_engine_registry_is_explicit():
    assert "legacy" in ENGINES
    with pytest.raises(ValueError):
        lab_runner.run(lab_runner.LabConfig(seconds=1.0, engine="nope"))


def test_cli_writes_json_report(tmp_path, capsys):
    path = tmp_path / "r.json"
    rc = lab_runner.main(["--seconds", "3", "--in-rate", "44100", "--out-rate", "44100", "--report", str(path), "--quiet"])
    assert rc == 0
    data = json.loads(path.read_text(encoding="utf-8"))
    assert EXPECTED_KEYS <= set(data)
    assert json.loads(capsys.readouterr().out)["engine"] == "legacy"


# ---------- impairment models (render cost, output stalls, device clock) ----------

import dataclasses  # noqa: E402

from tools.audio_lab import engines as eng  # noqa: E402


class _FixedStall:
    """Output stall stand-in: the same delay for every period."""

    def __init__(self, seconds: float):
        self.seconds = seconds

    def delay(self, t: float) -> float:
        return self.seconds


def test_spike_fires_once_per_boundary_crossed():
    s = eng._Spikes(every_s=5.0, ms=30.0)
    assert s.take(4.9) == 0.0
    assert s.take(5.0) == pytest.approx(0.030)
    assert s.take(5.1) == 0.0
    assert s.take(10.0) == pytest.approx(0.030)
    assert s.take(10.1) == 0.0
    assert s.count == 2


def test_render_cost_is_fixed_plus_spikes():
    r = eng.RenderCost(fixed_ms=2.0, spike_every_s=5.0, spike_ms=30.0)
    assert r.cost(1.0) == pytest.approx(0.002)
    assert r.cost(5.0) == pytest.approx(0.032)
    assert r.cost(5.5) == pytest.approx(0.002)


def test_output_stall_is_seeded_bounded_and_respects_probability():
    a = eng.OutputStall(seed=3, gil_p=0.5, gil_max_ms=5.0, spike_every_s=0.0, spike_ms=0.0)
    b = eng.OutputStall(seed=3, gil_p=0.5, gil_max_ms=5.0, spike_every_s=0.0, spike_ms=0.0)
    c = eng.OutputStall(seed=4, gil_p=0.5, gil_max_ms=5.0, spike_every_s=0.0, spike_ms=0.0)
    da = [a.delay(i * 0.01) for i in range(2000)]
    assert da == [b.delay(i * 0.01) for i in range(2000)]
    assert da != [c.delay(i * 0.01) for i in range(2000)]
    assert max(da) <= 0.005 and min(da) == 0.0
    assert 0.45 < sum(1 for x in da if x > 0) / len(da) < 0.55


def test_no_stall_when_probability_is_zero():
    z = eng.OutputStall(seed=1, gil_p=0.0, gil_max_ms=5.0, spike_every_s=0.0, spike_ms=0.0)
    assert all(z.delay(i * 0.01) == 0.0 for i in range(1000))


def test_device_write_is_late_only_past_the_ring_slack():
    # 256 frames at 48 kHz = 5.33 ms per block; a two-block device tolerates one block of lateness
    two = eng.DeviceClock(48000, 256, 2, _FixedStall(0.005))
    assert not any(two.next_write()[1] for _ in range(50))  # 5 ms stall: inside the slack
    late2 = eng.DeviceClock(48000, 256, 2, _FixedStall(0.006))
    assert all(late2.next_write()[1] for _ in range(50))  # 6 ms: every write late
    three = eng.DeviceClock(48000, 256, 3, _FixedStall(0.006))
    assert not any(three.next_write()[1] for _ in range(50))  # three blocks absorb 6 ms
    with pytest.raises(ValueError):
        eng.DeviceClock(48000, 256, 1, _FixedStall(0.0))


def test_render_spike_underruns_with_a_shallow_ring_and_not_with_a_deep_one():
    base = dict(seconds=20.0, in_rate=48000, out_rate=44100, block=2048, engine="v2",
                render_spike_every_s=5.0, render_spike_ms=30.0)
    shallow = lab_runner.run(lab_runner.LabConfig(ring_target_ms=10.0, **base))
    deep = lab_runner.run(lab_runner.LabConfig(ring_target_ms=120.0, **base))
    assert shallow["underruns"] > 0
    assert shallow["clicks"]["count"] > 0  # the silence the ring inserts is heard
    assert deep["underruns"] == 0


def test_render_spike_underruns_legacy_queue_only_when_longer_than_the_queue():
    # Auto off: the queue stays at its sized target (about 139 ms at block 2048 / 44.1 kHz)
    base = dict(seconds=20.0, in_rate=48000, out_rate=44100, block=2048, legacy_auto=False,
                render_spike_every_s=5.0)
    long_spike = lab_runner.run(lab_runner.LabConfig(render_spike_ms=250.0, **base))
    short_spike = lab_runner.run(lab_runner.LabConfig(render_spike_ms=30.0, **base))
    assert long_spike["underruns"] > 0
    assert short_spike["underruns"] == 0


def test_write_stall_beyond_two_block_slack_is_an_xrun_and_three_blocks_absorb_it():
    base = dict(seconds=20.0, in_rate=48000, out_rate=48000, block=256,
                write_spike_every_s=5.0, write_spike_ms=8.0)
    two = lab_runner.run(lab_runner.LabConfig(ring_blocks=2, **base))
    three = lab_runner.run(lab_runner.LabConfig(ring_blocks=3, **base))
    assert two["xruns"] >= 3  # one late write per spike (the 5 s, 10 s and 15 s boundaries)
    assert three["xruns"] == 0
    assert two["clicks"]["count"] > 0  # the inserted silence block is flagged


@pytest.mark.parametrize("engine", ["legacy", "v2"])
def test_impaired_runs_are_deterministic_by_seed(engine):
    cfg = lab_runner.LabConfig(seconds=10.0, in_rate=48000, out_rate=44100, block=2048, ppm=200.0,
                               jitter_ms=30.0, render_spike_every_s=5.0, render_spike_ms=30.0,
                               gil_p=0.1, seed=5, engine=engine)
    assert lab_runner.run(cfg) == lab_runner.run(cfg)
    assert lab_runner.run(dataclasses.replace(cfg, seed=6)) != lab_runner.run(cfg)  # the seed is used


def test_v2_engine_reports_the_same_keys_as_legacy():
    cfg = dict(seconds=10.0, in_rate=48000, out_rate=44100, ppm=200.0, jitter_ms=30.0)
    v2 = lab_runner.run(lab_runner.LabConfig(engine="v2", **cfg))
    legacy = lab_runner.run(lab_runner.LabConfig(engine="legacy", **cfg))
    assert "v2" in ENGINES
    assert EXPECTED_KEYS <= set(v2)
    assert set(v2) == set(legacy)
    assert {"plugin_ms", "input_ms", "latency_ms"} <= set(v2["fill"])
    assert v2["engine"] == "v2"
    assert v2["output"]["rate"] == 44100
    assert v2["output"]["seconds"] == pytest.approx(10.0, abs=0.05)
    assert v2["engine_counters"]["callbacks"] == v2["output"]["frames"] // 1024 + (
        1 if v2["output"]["frames"] % 1024 else 0)
    json.dumps(v2)
