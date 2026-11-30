"""Engines under test for the audio lab (WP-0).

An engine simulates the receive side of the live browser path: packets arrive at the worker (already
framed as float32 stereo, as app/host_worker.py _LiveInput._serve pushes them), and a fake device takes
one `block`-frame period at a time at `out_rate`. It runs on a simulated clock and returns what the
device heard.

Registry: ENGINES maps a name to a simulate(cfg, arrivals) callable.
  * "legacy": the current engine (host_worker _LiveBuffer -> _LiveOutStream -> _render_live_block ->
    _RenderQueue -> _play_live_chunk), paced like Player._run_live.
  * "v2": the WP-O/WP-R path: a render thread fills an SpscRing through LiveRateMatcher (continuous
    resampler steered by a DLL on the ring fill); the device pulls through CallbackFeeder.

Simulation rules shared by every engine:
  * the simulated clock is the only clock: host_worker's and live_ring's `time` modules are swapped for it
    while an engine runs, so render-time measurements are exactly the modelled ones and runs are repeatable.
  * render cost (RenderCost): each render block takes `render_ms` plus `render_spike_ms` at the first block
    after each `render_spike_every_s` boundary. The block becomes visible to the output side only when its
    simulated render has finished, so a slow render can starve the output.
  * output stalls (OutputStall): the output thread's write for a period is delayed by the GIL model (with
    probability gil_p, up to gil_max_ms, uniform; mimics sys.setswitchinterval contention) and by an
    optional periodic spike (write_spike_ms every write_spike_every_s).
  * device clock (DeviceClock): period k nominally starts at k*block/out_rate. The writer's write for period k
    lands at max(k*P + stall, previous write). The device holds `ring_blocks` blocks (2 = ASIO minimum). A write
    that lands after k*P + (ring_blocks - 1)*P is LATE: an xrun. The device then plays one block of silence
    for that period and the late block is dropped.
  * the device never fails by itself and never reports an xrun on its own (no exception path is modelled).
"""
from __future__ import annotations

import hashlib
import math
import random
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from app import host_worker as hw
from app.hosting import live_ring
from app.hosting.live_resampler import LiveRateMatcher
from app.hosting.live_ring import CallbackFeeder, SpscRing
from tools.audio_lab.synth_sender import frames_from_bytes


@dataclass
class EngineResult:
    output: np.ndarray                  # (2, frames) float32, what the device played
    out_rate: int
    counters: dict = field(default_factory=dict)
    fills: dict = field(default_factory=dict)   # name -> per-period samples (np arrays)
    notes: list = field(default_factory=list)


class _SimTime:
    """Stands in for a module's `time` (host_worker, live_ring) while an engine runs."""

    def __init__(self, clock):
        self._clock = clock

    def perf_counter(self) -> float:
        return self._clock[0]

    def monotonic(self) -> float:
        return self._clock[0]


class _SimLiveBuffer(hw._LiveBuffer):
    """_LiveBuffer whose wait() is the simulator's job: a waiting render thread is rescheduled on push."""

    def wait(self, timeout: float) -> None:  # noqa: D401 - real Condition.wait would sleep in real time
        return None


# ---------- impairment models ----------

class _Spikes:
    """Extra time `ms` for the first event at or after each `every_s` boundary (once per boundary)."""

    def __init__(self, every_s: float, ms: float):
        self.extra = max(0.0, float(ms)) / 1000.0
        self.every = float(every_s)
        active = self.every > 0.0 and self.extra > 0.0
        self.next_at = self.every if active else math.inf
        self.count = 0

    def take(self, t: float) -> float:
        if t < self.next_at:
            return 0.0
        self.count += 1
        while self.next_at <= t:
            self.next_at += self.every
        return self.extra


class RenderCost:
    """Simulated seconds one render block takes: a fixed cost plus the spike schedule."""

    def __init__(self, fixed_ms: float, spike_every_s: float, spike_ms: float):
        self.fixed = max(0.0, float(fixed_ms)) / 1000.0
        self.spikes = _Spikes(spike_every_s, spike_ms)

    def cost(self, t: float) -> float:
        return self.fixed + self.spikes.take(t)


class OutputStall:
    """Delay of the output thread's write for one period: GIL model plus an optional periodic spike."""

    def __init__(self, seed: int, gil_p: float, gil_max_ms: float, spike_every_s: float, spike_ms: float):
        if not 0.0 <= float(gil_p) <= 1.0:
            raise ValueError("gil_p must be in [0, 1]")
        self.rng = random.Random(seed)
        self.p = float(gil_p)
        self.max_s = max(0.0, float(gil_max_ms)) / 1000.0
        self.spikes = _Spikes(spike_every_s, spike_ms)

    def delay(self, t: float) -> float:
        # two draws per call, always: the random stream does not depend on p or on the spike schedule
        hit = self.rng.random() < self.p
        amount = self.rng.random() * self.max_s
        return (amount if hit else 0.0) + self.spikes.take(t)


class DeviceClock:
    """Period timer of the device and the writer's deadline check (see the module docstring)."""

    def __init__(self, out_rate: int, block: int, ring_blocks: int, stall: OutputStall):
        if int(ring_blocks) < 2:
            raise ValueError("ring_blocks must be >= 2 (ASIO needs two blocks of latency)")
        self.period = float(block) / float(out_rate)
        self.ring_blocks = int(ring_blocks)
        self.slack = (self.ring_blocks - 1) * self.period
        self.stall = stall
        self.k = 0
        self.last_write = 0.0

    @property
    def latency_s(self) -> float:
        """Buffer the device holds: the latency the device path adds."""
        return self.ring_blocks * self.period

    def next_write(self) -> tuple[float, bool]:
        """(time of the write for the next period, whether that write is late)."""
        nominal = self.k * self.period
        w = max(nominal + self.stall.delay(nominal), self.last_write)
        self.last_write = w
        self.k += 1
        return w, w > nominal + self.slack + 1e-12


class _ModelDevice:
    """PortAudio stream stand-in: keeps what it is given; a late write becomes one block of silence."""

    latency = 0.0

    def __init__(self):
        self.parts: list[np.ndarray] = []
        self.late_blocks = 0

    def write(self, frames) -> bool:
        self.parts.append(np.array(frames, dtype=np.float32, copy=True))
        return False

    def late_block(self, n: int) -> None:
        self.parts.append(np.zeros((n, 2), dtype=np.float32))
        self.late_blocks += 1

    def start(self) -> None:
        return None

    def abort(self) -> None:
        return None

    def close(self) -> None:
        return None

    def frames(self) -> np.ndarray:
        if not self.parts:
            return np.zeros((2, 0), dtype=np.float32)
        return np.concatenate(self.parts, axis=0).T.copy()


def _stall(cfg) -> OutputStall:
    return OutputStall(seed=int(cfg.seed) * 1000003 + 101, gil_p=cfg.gil_p, gil_max_ms=cfg.gil_max_ms,
                       spike_every_s=cfg.write_spike_every_s, spike_ms=cfg.write_spike_ms)


def _identity_plugin(data, rate, reset=False, midi=None):
    return np.array(data, dtype=np.float32, copy=True)


def _legacy_setup(out_rate: int, block: int):
    """The queue sizing of Player._run_live (no Safe Mode, nothing learned yet)."""
    prime = max(2 * block, int(0.09 * out_rate))
    base_s = hw.LIVE_START_S
    target = max(prime + block, int(max(base_s, 0.0) * out_rate))
    target = min(target, max(prime + block, int(hw.LIVE_MAX_S * out_rate)))
    return prime, target


class _DeferredQueue:
    """The render thread's view of the legacy Plugin buffer: a block put by a render becomes visible to the
    output thread only when the simulated render has finished (`ready_at`). Everything else is forwarded."""

    def __init__(self, queue, rate: int, block: int):
        self._q = queue
        self._rate = rate
        self._block = block
        self.cost = 0.0
        self.pending = None
        self.ready_at = math.inf

    def __getattr__(self, name):
        return getattr(self._q, name)

    def put(self, chunk, epoch) -> bool:
        self.pending = (chunk, epoch)
        return True

    def note_render(self, seconds: float, frames: int) -> None:
        # the real render measured 0 s on the simulated clock: pass the modelled cost, and grow the target
        # for a slow block as _render_live_block does for a measured one
        self._q.note_render(self.cost, frames)
        if self.cost > 0.5 * self._q.target / self._rate:
            self._q.grow(int(2 * self.cost * self._rate) + self._block)

    def flush(self, t: float) -> None:
        if self.pending is not None and self.ready_at <= t:
            chunk, epoch = self.pending
            self.pending = None
            self._q.put(chunk, epoch)
            self.ready_at = math.inf


def simulate_legacy(cfg, arrivals) -> EngineResult:
    """The CURRENT engine, paced like Player._run_live / _render_live / _play_live_blocks."""
    rate, out_rate, block = int(cfg.in_rate), int(cfg.out_rate), int(cfg.block)
    clock = [0.0]
    player = hw.Player(_identity_plugin, None)
    buffer = _SimLiveBuffer()
    buffer.configure(limit=max(4 * hw.BROWSER_CHUNK, int(0.45 * rate)))
    buffer.active = True
    prime, target = _legacy_setup(out_rate, block)
    # Auto (adaptive target: grows x1.5 after each starve, up to LIVE_MAX_S) is on in the shipped engine;
    # legacy_auto=False is the control that shows how much of its robustness Auto provides
    real_q = hw._RenderQueue(out_rate, block, target, bool(cfg.legacy_auto), prime_frames=prime,
                             max_s=hw.LIVE_MAX_S)
    queue = _DeferredQueue(real_q, out_rate, block)
    feeder = hw._LiveOutStream(buffer, rate, out_rate, block)
    device = _ModelDevice()
    dev = DeviceClock(out_rate, block, cfg.ring_blocks, _stall(cfg))
    render = RenderCost(cfg.render_ms, cfg.render_spike_every_s, cfg.render_spike_ms)
    align = hw._Align(out_rate)
    silence_in = np.zeros((2, block), dtype=np.float32)
    silence_dev = np.zeros((block, 2), dtype=np.float32)
    epoch = real_q.epoch
    last_input = 0.0
    gap_target = None
    after_silence = False
    gain, xruns, frames_out, peak = hw._test_gain(), 0, 0, 0.0
    silence_blocks = 0
    queue_ms, buffer_ms, latency_ms = [], [], []
    n_ticks = int(math.ceil(cfg.seconds * out_rate / block))
    inf = math.inf
    render_next = 0.0  # when the render thread next runs (inf: blocked on the queue's room or on input)
    i_arr, k_out = 0, 0
    slew_limit_of = lambda: max(2 * real_q.target, int(0.24 * out_rate))  # noqa: E731
    next_w, next_late = dev.next_write() if n_ticks > 0 else (inf, False)

    saved_time = hw.time
    hw.time = _SimTime(clock)
    try:
        while True:
            # input that arrives after the output has ended is not modelled (it could never play)
            t_arr = arrivals[i_arr][0] if i_arr < len(arrivals) and arrivals[i_arr][0] < cfg.seconds else inf
            t_out = next_w if k_out < n_ticks else inf
            t = min(t_arr, t_out, render_next, queue.ready_at)
            if t == inf:
                break
            clock[0] = t
            queue.flush(t)
            if t_arr == t:
                buffer.push(frames_from_bytes(arrivals[i_arr][1]))
                i_arr += 1
                render_next = min(render_next, t)  # push() notifies a render thread waiting for input
            elif t_out == t:
                # the output thread: fill before the device takes its period
                queue_ms.append(real_q.frames * 1000.0 / out_rate)
                held = feeder.pending.shape[1] * 1000.0 / out_rate  # input held in the resampler
                buffer_ms.append(buffer.fill * 1000.0 / rate + held)
                latency_ms.append(queue_ms[-1] + buffer_ms[-1] + dev.latency_s * 1000.0)
                chunk = real_q.get()
                if next_late:
                    # late write: the device plays a silent period; the block was taken and is dropped
                    device.late_block(block)
                    after_silence = True
                elif chunk is None:
                    silence_blocks += 1
                    if not after_silence and getattr(player, "_live_last", None) is not None:
                        hw._stream_write(device, np.ascontiguousarray(
                            hw.fade_out_tail(player._live_last, int(out_rate * hw.FADE_OUT_S), (2, block)).T))
                        player._live_last = None
                    else:
                        hw._stream_write(device, silence_dev)
                    after_silence = True
                else:
                    _, after_silence, peak, xruns, frames_out = hw._play_live_chunk(
                        player, chunk, rate, None, after_silence, out_rate, peak, gain, device, xruns,
                        frames_out, np)
                k_out += 1
                render_next = min(render_next, t)  # get() notifies a render thread waiting for room
                next_w, next_late = dev.next_write() if k_out < n_ticks else (inf, False)
            elif render_next == t:
                # the render thread: one step of Player._render_live
                if real_q.frames >= real_q.target:  # wait_room() would block: woken by the next output period
                    render_next = inf
                    continue
                data = feeder.take_block(slew_limit_of())
                data, gap_target, last_input = hw._live_input_block(
                    data, gap_target, t, last_input, queue, buffer, block, out_rate, silence_in)
                if data is None:
                    render_next = t + block / rate  # wait(block / rate) for the next push
                    continue
                cost = render.cost(t)
                queue.cost = cost
                hw._render_live_block(player, data, out_rate, t, block, queue, align, False, None, epoch)
                queue.ready_at = t + cost  # visible to the output thread once the render has finished
                render_next = t + cost
    finally:
        hw.time = saved_time

    output = device.frames()
    counters = {
        "underruns": int(real_q.starves),
        "silence_blocks": int(silence_blocks),
        "xruns": int(xruns + device.late_blocks),
        "late_writes": int(device.late_blocks),
        "frames_in": int(buffer.frames_in),
        "dropped_frames_input": int(buffer.dropped),
        "frames_out": int(frames_out),
        "buffered_input_frames_at_end": int(buffer.fill),
    }
    fills = {
        "plugin_ms": np.asarray(queue_ms, dtype=np.float64),
        "input_ms": np.asarray(buffer_ms, dtype=np.float64),
        "latency_ms": np.asarray(latency_ms, dtype=np.float64),
    }
    notes = [
        f"queue sized as Player._run_live: prime {prime} frames, target {target} frames (Auto {'on' if cfg.legacy_auto else 'OFF'}: grows on starve, up to LIVE_MAX_S)",
        f"resampler: {type(feeder.resample).__name__ if feeder.resample else 'none (rates equal)'}",
        "identity plugin; render cost modelled (render_ms + spikes), output stalls modelled (GIL / write spikes)",
        f"device: {dev.ring_blocks} blocks ({dev.latency_s * 1000:.1f} ms) of buffer; late writes are xruns",
        "Safe Mode off; learned target starts at LIVE_START_S; the backend hop is zero-latency and lossless",
    ]
    return EngineResult(output=output, out_rate=out_rate, counters=counters, fills=fills, notes=notes)


class _InputFifo:
    """Input frames waiting for the v2 render thread: (2, n) float32 chunks, oldest dropped past `limit`."""

    def __init__(self, limit: int):
        self.limit = int(limit)
        self._q: deque = deque()
        self.frames = 0
        self.received = 0
        self.dropped = 0

    def push(self, block: np.ndarray) -> None:
        n = block.shape[1]
        self.received += n
        self._q.append(block)
        self.frames += n
        while self.frames > self.limit and len(self._q) > 1:
            old = self._q.popleft()
            self.frames -= old.shape[1]
            self.dropped += old.shape[1]

    def take(self, n: int) -> np.ndarray:
        parts, need = [], int(n)
        while need > 0 and self._q:
            c = self._q[0]
            m = min(need, c.shape[1])
            parts.append(c[:, :m])
            if m == c.shape[1]:
                self._q.popleft()
            else:
                self._q[0] = c[:, m:]
            need -= m
            self.frames -= m
        if not parts:
            return np.zeros((2, 0), dtype=np.float32)
        return parts[0] if len(parts) == 1 else np.concatenate(parts, axis=1)


def simulate_v2(cfg, arrivals) -> EngineResult:
    """The WP-O/WP-R path: render thread -> LiveRateMatcher -> SpscRing; device callback -> CallbackFeeder."""
    rate, out_rate, block = int(cfg.in_rate), int(cfg.out_rate), int(cfg.block)
    clock = [0.0]
    target = max(block, int(round(float(cfg.ring_target_ms) * out_rate / 1000.0)))
    ring = SpscRing(target + 4 * block, channels=2)
    feeder = CallbackFeeder(ring, sample_rate=out_rate, prime_frames=target)
    feeder._starved = True  # the start of the stream fades in from silence, as the legacy path does
    matcher = LiveRateMatcher(rate, out_rate, target, channels=2)
    fifo = _InputFifo(limit=max(4 * hw.BROWSER_CHUNK, int(0.45 * rate)))
    device = _ModelDevice()
    dev = DeviceClock(out_rate, block, cfg.ring_blocks, _stall(cfg))
    render = RenderCost(cfg.render_ms, cfg.render_spike_every_s, cfg.render_spike_ms)
    cb_buf = bytearray(block * 2 * 4)  # the PortAudio output buffer the callback writes into
    fill_ms, input_ms, latency_ms = [], [], []
    ring_overflow = 0
    starts, starving = 0, False  # underrun events: a run of short periods counts once, as legacy's starves do
    n_ticks = int(math.ceil(cfg.seconds * out_rate / block))
    inf = math.inf
    render_next = 0.0
    pending, ready_at = None, inf
    i_arr, k_out = 0, 0
    next_w, next_late = dev.next_write() if n_ticks > 0 else (inf, False)

    saved_live, saved_hw = live_ring.time, hw.time
    live_ring.time = _SimTime(clock)
    hw.time = _SimTime(clock)
    try:
        while True:
            # input that arrives after the output has ended is not modelled (it could never play)
            t_arr = arrivals[i_arr][0] if i_arr < len(arrivals) and arrivals[i_arr][0] < cfg.seconds else inf
            t_out = next_w if k_out < n_ticks else inf
            t = min(t_arr, t_out, render_next, ready_at)
            if t == inf:
                break
            clock[0] = t
            if ready_at <= t:  # the rendered block reaches the ring once its render has finished
                got = ring.write(pending)
                ring_overflow += pending.shape[0] - got
                pending, ready_at = None, inf
            if t_arr == t:
                fifo.push(np.ascontiguousarray(frames_from_bytes(arrivals[i_arr][1]).T))
                i_arr += 1
                render_next = min(render_next, t)
            elif t_out == t:
                fill_ms.append(ring.fill * 1000.0 / out_rate)
                input_ms.append(fifo.frames * 1000.0 / rate)
                latency_ms.append(fill_ms[-1] + input_ms[-1] + dev.latency_s * 1000.0)
                # the DLL samples the ring at every device callback (spec 4.3), so its error is not biased
                # by the render thread only running while the ring is below target
                matcher.update_rate(ring.fill, block / out_rate)
                missing_before = feeder.frames_missing
                feeder(cb_buf, block, None, None)  # the callback always consumes its period
                if feeder.frames_missing > missing_before:
                    if not starving:
                        starts += 1
                    starving = True
                else:
                    starving = False
                if next_late:
                    device.late_block(block)  # late: the driver's period is silence; the data is dropped
                else:
                    device.write(np.frombuffer(cb_buf, dtype=np.float32).reshape(block, 2).copy())
                k_out += 1
                render_next = min(render_next, t)  # the read notifies a render thread waiting for room
                next_w, next_late = dev.next_write() if k_out < n_ticks else (inf, False)
            elif render_next == t:
                if ring.fill >= target or fifo.frames == 0:  # wait for a read, or for input
                    render_next = inf
                    continue
                x = fifo.take(min(block, fifo.frames))
                cost = render.cost(t)
                blk = matcher.process(x)  # at the current DLL trim (updated at the device callbacks)
                pending, ready_at = np.ascontiguousarray(blk.T), t + cost
                render_next = t + cost
    finally:
        live_ring.time, hw.time = saved_live, saved_hw

    output = device.frames()
    counters = {
        "underruns": int(starts),
        "underrun_periods": int(feeder.underruns),
        "frames_missing": int(feeder.frames_missing),
        "xruns": int(device.late_blocks),
        "late_writes": int(device.late_blocks),
        "callbacks": int(feeder.callbacks),
        "frames_in": int(fifo.received),
        "dropped_frames_input": int(fifo.dropped),
        "ring_overflow_frames": int(ring_overflow),
        "frames_out": int(output.shape[1]),
        "buffered_input_frames_at_end": int(fifo.frames),
    }
    fills = {
        "plugin_ms": np.asarray(fill_ms, dtype=np.float64),
        "input_ms": np.asarray(input_ms, dtype=np.float64),
        "latency_ms": np.asarray(latency_ms, dtype=np.float64),
    }
    notes = [
        f"ring target {target} frames ({target * 1000.0 / out_rate:.1f} ms), capacity {target + 4 * block}",
        f"resampler: AdaptiveResampler under LiveRateMatcher (DLL, +-500 ppm); final eps {matcher.eps * 1e6:+.1f} ppm",
        "callback: CallbackFeeder (fade-out on shortage, fade-in on return; starts with a fade-in)",
        "no sequence numbers and no chunk-loss concealment (WP-T is not modelled): a lost input chunk is a phase jump",
        f"device: {dev.ring_blocks} blocks ({dev.latency_s * 1000:.1f} ms) of buffer; late callbacks are xruns",
    ]
    return EngineResult(output=output, out_rate=out_rate, counters=counters, fills=fills, notes=notes)


ENGINES = {
    "legacy": simulate_legacy,
    "v2": simulate_v2,
}


def output_sha256(output: np.ndarray) -> str:
    return hashlib.sha256(np.ascontiguousarray(output, dtype=np.float32).tobytes()).hexdigest()
