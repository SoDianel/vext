"""Lock-free SPSC audio ring buffer and RT-safe PortAudio callback feeder (WP-O, spec 4.4).

Pure NumPy + Python stdlib only; no dependency on ``host_worker`` or ``sounddevice`` so
everything runs without audio hardware.
"""

from __future__ import annotations

import math
import time
from typing import Any

import numpy as np

SOFT_KNEE: float = 0.89
MAX_FADE_OUT_MS: float = 5.0
DEFAULT_FADE_OUT_MS: float = 5.0
DEFAULT_FADE_IN_MS: float = 3.0

# Preallocated 0-D float32 constants so C ufuncs never box/promote Python scalars on the RT path.
_KNEE = np.array(SOFT_KNEE, dtype=np.float32)
_ROOM = np.array(1.0 - SOFT_KNEE, dtype=np.float32)
_ONE = np.array(1.0, dtype=np.float32)
_NEG_ONE = np.array(-1.0, dtype=np.float32)
_MAX_REDUCE = np.maximum.reduce


class SpscRing:
    """Single-producer / single-consumer float32 audio ring buffer.

    Uses a preallocated ``(capacity_frames, channels)`` ``float32`` array and two
    monotonically increasing integer cursors (``write_pos``, ``read_pos``). Each
    cursor is updated strictly *after* its slice copy(s), with no locks on either
    producer or consumer side.
    """

    def __init__(self, capacity_frames: int, channels: int = 2) -> None:
        cap = int(capacity_frames)
        ch = int(channels)
        if cap <= 0:
            raise ValueError("capacity_frames must be > 0")
        if ch <= 0:
            raise ValueError("channels must be > 0")
        self._capacity: int = cap
        self._channels: int = ch
        self._buf: np.ndarray = np.zeros((cap, ch), dtype=np.float32)
        self.write_pos: int = 0
        self.read_pos: int = 0
        self._stopped: bool = False
        self._primed_at: int = 0

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def capacity_frames(self) -> int:
        return self._capacity

    @property
    def channels(self) -> int:
        return self._channels

    @property
    def fill(self) -> int:
        """Frames currently available to read."""
        avail = self.write_pos - self.read_pos
        if avail <= 0:
            return 0
        return avail if avail <= self._capacity else self._capacity

    @property
    def space(self) -> int:
        """Free frame slots currently available to write."""
        return self._capacity - self.fill

    @property
    def stopped(self) -> bool:
        return self._stopped

    @stopped.setter
    def stopped(self, value: bool) -> None:
        self._stopped = bool(value)

    def stop(self) -> None:
        """Marks the ring as stopped so ``clear()`` may be called safely."""
        self._stopped = True

    def start(self) -> None:
        """Marks the ring as running."""
        self._stopped = False

    def clear(self) -> None:
        """Resets cursors, buffer contents, and prime latch. Only callable when stopped."""
        if not self._stopped:
            raise RuntimeError("SpscRing.clear() is only callable when stopped; call stop() first")
        self.write_pos = 0
        self.read_pos = 0
        self._primed_at = 0
        self._buf.fill(0.0)

    def prime(self, frames_needed: int) -> bool:
        """Returns True once ``fill >= frames_needed`` has been reached at least once."""
        if frames_needed <= self._primed_at:
            return True
        if self.fill >= frames_needed:
            self._primed_at = frames_needed
            return True
        return False

    def write(self, block: np.ndarray) -> int:
        """Copies up to ``len(block)`` frames into the ring without blocking.

        Returns the number of frames written (``< len(block)`` if full). Uses at most
        two slice copies across wrap-around and updates ``write_pos`` after copying.
        """
        if block.ndim != 2 or block.shape[1] != self._channels:
            raise ValueError(f"Expected block shape (n, {self._channels}), got {block.shape}")
        n = block.shape[0]
        if n <= 0:
            return 0
        wp = self.write_pos
        rp = self.read_pos
        cap = self._capacity
        free = cap - (wp - rp)
        if free <= 0:
            return 0
        to_write = n if n <= free else free
        idx = wp % cap
        first = cap - idx
        if to_write <= first:
            self._buf[idx : idx + to_write] = block[:to_write]
        else:
            self._buf[idx:cap] = block[:first]
            rem = to_write - first
            self._buf[0:rem] = block[first:to_write]
        self.write_pos = wp + to_write
        return to_write

    def read_into(self, out: np.ndarray) -> int:
        """Copies up to ``len(out)`` frames into ``out`` without allocating or blocking.

        Returns the number of frames read (``< len(out)`` on shortage). Uses at most
        two slice copies across wrap-around and updates ``read_pos`` after copying.
        """
        if out.ndim != 2 or out.shape[1] != self._channels:
            raise ValueError(f"Expected out shape (n, {self._channels}), got {out.shape}")
        n = out.shape[0]
        if n <= 0:
            return 0
        wp = self.write_pos
        rp = self.read_pos
        avail = wp - rp
        if avail <= 0:
            return 0
        to_read = n if n <= avail else avail
        cap = self._capacity
        idx = rp % cap
        first = cap - idx
        if to_read <= first:
            out[:to_read] = self._buf[idx : idx + to_read]
        else:
            out[:first] = self._buf[idx:cap]
            rem = to_read - first
            out[first:to_read] = self._buf[0:rem]
        self.read_pos = rp + to_read
        return to_read


class _FrameWorkspace:
    """Preallocated scratch arrays and cached output view for a single ``frames`` blocksize."""

    __slots__ = (
        "abs_buf",
        "abs_flat",
        "shaped_buf",
        "mask_buf",
        "peak_0d",
        "over_0d",
        "last_raw_buf",
        "last_out_view",
    )

    def __init__(self, frames: int, channels: int) -> None:
        self.abs_buf = np.zeros((frames, channels), dtype=np.float32)
        self.abs_flat = self.abs_buf.ravel()
        self.shaped_buf = np.zeros((frames, channels), dtype=np.float32)
        self.mask_buf = np.zeros((frames, channels), dtype=np.bool_)
        self.peak_0d = np.zeros((), dtype=np.float32)
        self.over_0d = np.zeros((), dtype=np.bool_)
        self.last_raw_buf: Any = None
        self.last_out_view: np.ndarray | None = None


def _soft_limit_ws(out: np.ndarray, ws: _FrameWorkspace) -> None:
    """Applies ``host_worker.soft_limit`` maths in-place using ``ws`` scratch (zero allocation)."""
    np.abs(out, out=ws.abs_buf)
    _MAX_REDUCE(ws.abs_flat, out=ws.peak_0d)
    np.greater(ws.peak_0d, _KNEE, out=ws.over_0d)
    if ws.over_0d:
        np.subtract(ws.abs_buf, _KNEE, out=ws.shaped_buf)
        np.divide(ws.shaped_buf, _ROOM, out=ws.shaped_buf)
        np.tanh(ws.shaped_buf, out=ws.shaped_buf)
        np.multiply(ws.shaped_buf, _ROOM, out=ws.shaped_buf)
        np.add(ws.shaped_buf, _KNEE, out=ws.shaped_buf)
        np.copysign(ws.shaped_buf, out, out=ws.shaped_buf)
        np.greater(ws.abs_buf, _KNEE, out=ws.mask_buf)
        np.copyto(out, ws.shaped_buf, where=ws.mask_buf)
        np.minimum(out, _ONE, out=out)
        np.maximum(out, _NEG_ONE, out=out)


def soft_limit_inplace(sound: np.ndarray, workspace: _FrameWorkspace | None = None) -> np.ndarray:
    """In-place output soft limiter matching ``host_worker.soft_limit``.

    Samples within ``[-0.89, 0.89]`` are untouched; above ``0.89`` a ``tanh`` knee
    approaches ``+-1.0`` smoothly and never exceeds ``1.0``.
    """
    if sound.size == 0:
        return sound
    if sound.ndim == 1:
        view = sound[:, None]
        ws = workspace if workspace is not None else _FrameWorkspace(view.shape[0], 1)
        _soft_limit_ws(view, ws)
        return sound
    ws = workspace if workspace is not None else _FrameWorkspace(sound.shape[0], sound.shape[1])
    _soft_limit_ws(sound, ws)
    return sound


class CallbackFeeder:
    """RT-safe ``sounddevice.RawOutputStream`` callback adapter fed by an :class:`SpscRing`.

    Signature: ``feeder(outdata, frames, time, status) -> None`` where ``outdata`` is a
    writable buffer of interleaved ``float32`` samples.
    """

    def __init__(
        self,
        ring: SpscRing,
        sample_rate: int = 48000,
        gain: float = 1.0,
        prime_frames: int = 0,
        fade_out_ms: float = DEFAULT_FADE_OUT_MS,
        fade_in_ms: float = DEFAULT_FADE_IN_MS,
    ) -> None:
        if sample_rate <= 0:
            raise ValueError("sample_rate must be > 0")
        self.ring: SpscRing = ring
        self.sample_rate: int = int(sample_rate)
        self._channels: int = ring.channels

        self._gain_val: float = float(gain)
        self._gain_arr: np.ndarray = np.array(self._gain_val, dtype=np.float32)

        self.prime_frames: int = max(0, int(prime_frames))

        # Cosine fade-out over <= 5 ms (clamped so duration never exceeds 5 ms).
        clamped_out_ms = min(max(0.1, float(fade_out_ms)), MAX_FADE_OUT_MS)
        self._fade_out_len: int = max(2, int(self.sample_rate * (clamped_out_ms / 1000.0)))
        t_out = np.linspace(0.0, math.pi, self._fade_out_len, dtype=np.float64)
        self._fade_out_curve: np.ndarray = (0.5 * (1.0 + np.cos(t_out))).astype(np.float32)[:, None]
        self._fade_out_curve[0, 0] = 1.0
        self._fade_out_curve[-1, 0] = 0.0

        # Smooth half-cosine recovery fade-in over 3 ms from silence / last concealed level.
        clamped_in_ms = max(0.1, float(fade_in_ms))
        self._fade_in_len: int = max(2, int(round(self.sample_rate * (clamped_in_ms / 1000.0))))
        t_in = np.arange(1, self._fade_in_len + 1, dtype=np.float64) * (math.pi / self._fade_in_len)
        self._fade_in_curve: np.ndarray = (0.5 * (1.0 - np.cos(t_in))).astype(np.float32)[:, None]
        self._fade_in_curve[-1, 0] = 1.0
        self._fade_in_comp: np.ndarray = (1.0 - self._fade_in_curve).astype(np.float32)

        # Continuity state across callbacks (preallocated (1, channels) vectors).
        self._last_sample: np.ndarray = np.zeros((1, self._channels), dtype=np.float32)
        self._hold_sample: np.ndarray = np.zeros((1, self._channels), dtype=np.float32)
        self._conceal_level: np.ndarray = np.zeros((1, self._channels), dtype=np.float32)
        self._starved: bool = False
        self._fade_out_pos: int = 0
        self._fading_in: bool = False
        self._fade_in_pos: int = 0
        self._has_conceal_offset: bool = False

        # Telemetry counters (plain scalars for lock-free snapshot reads).
        self.callbacks: int = 0
        self.frames_rendered: int = 0
        self.underruns: int = 0
        self.frames_missing: int = 0
        self.output_underflows: int = 0
        self.max_callback_seconds: float = 0.0
        self.min_ring_fill: int = -1
        self.max_ring_fill: int = 0

        # Preallocated views & scratch keyed by distinct ``frames`` values.
        self._workspaces: dict[int, _FrameWorkspace] = {}

    @property
    def gain(self) -> float:
        return self._gain_val

    @gain.setter
    def gain(self, value: float) -> None:
        g = float(value)
        self._gain_val = g
        self._gain_arr[()] = g

    @property
    def primed(self) -> bool:
        if self.prime_frames <= 0:
            return True
        return self.ring.prime(self.prime_frames)

    def prime(self, frames_needed: int | None = None) -> bool:
        """Configures (if ``frames_needed`` is given) and checks the prime threshold.

        Output stays silent with no underrun counted until ``ring.fill >= frames_needed``
        has been satisfied for the first time.
        """
        if frames_needed is not None:
            self.prime_frames = max(0, int(frames_needed))
        if self.prime_frames <= 0:
            return True
        return self.ring.prime(self.prime_frames)

    def warm_up(self, frames: int, outdata: Any = None) -> None:
        """Preallocates scratch buffers (and optional ``outdata`` view) for ``frames``."""
        if frames <= 0:
            return
        ws = self._workspaces.get(frames)
        if ws is None:
            ws = _FrameWorkspace(frames, self._channels)
            self._workspaces[frames] = ws
        if outdata is not None and ws.last_raw_buf is not outdata:
            ws.last_out_view = np.frombuffer(
                outdata, dtype=np.float32, count=frames * self._channels
            ).reshape((frames, self._channels))
            ws.last_raw_buf = outdata

    def reset(self) -> None:
        """Resets continuity state and telemetry counters (call only when stream is stopped)."""
        self._last_sample.fill(0.0)
        self._hold_sample.fill(0.0)
        self._conceal_level.fill(0.0)
        self._starved = False
        self._fade_out_pos = 0
        self._fading_in = False
        self._fade_in_pos = 0
        self._has_conceal_offset = False
        self.callbacks = 0
        self.frames_rendered = 0
        self.underruns = 0
        self.frames_missing = 0
        self.output_underflows = 0
        self.max_callback_seconds = 0.0
        self.min_ring_fill = -1
        self.max_ring_fill = 0

    def __call__(self, outdata: Any, frames: int, time_info: Any, status: Any) -> None:
        t0 = time.perf_counter()

        underflow_flag = bool(status and getattr(status, "output_underflow", False))
        if underflow_flag:
            self.output_underflows += 1

        if frames <= 0:
            if underflow_flag:
                self.underruns += 1
            self.callbacks += 1
            dt = time.perf_counter() - t0
            if dt > self.max_callback_seconds:
                self.max_callback_seconds = dt
            return

        ws = self._workspaces.get(frames)
        if ws is None:
            ws = _FrameWorkspace(frames, self._channels)
            self._workspaces[frames] = ws

        if ws.last_raw_buf is outdata:
            out = ws.last_out_view
        else:
            out = np.frombuffer(
                outdata, dtype=np.float32, count=frames * self._channels
            ).reshape((frames, self._channels))
            ws.last_raw_buf = outdata
            ws.last_out_view = out

        fill_now = self.ring.fill
        if self.min_ring_fill < 0 or fill_now < self.min_ring_fill:
            self.min_ring_fill = fill_now
        if fill_now > self.max_ring_fill:
            self.max_ring_fill = fill_now

        # Stay silent without counting underruns until the render thread primes the ring.
        if self.prime_frames > 0 and not self.ring.prime(self.prime_frames):
            out.fill(0.0)
            if underflow_flag:
                self.underruns += 1
            self.callbacks += 1
            dt = time.perf_counter() - t0
            if dt > self.max_callback_seconds:
                self.max_callback_seconds = dt
            return

        got = self.ring.read_into(out)
        if got > 0:
            if self._starved:
                self._starved = False
                self._fading_in = True
                self._fade_in_pos = 0
            if self._fading_in:
                p = self._fade_in_pos
                rem_in = self._fade_in_len - p
                m = got if got <= rem_in else rem_in
                np.multiply(out[:m], self._fade_in_curve[p : p + m], out=out[:m])
                if self._has_conceal_offset:
                    np.multiply(
                        self._fade_in_comp[p : p + m],
                        self._conceal_level,
                        out=ws.shaped_buf[:m],
                    )
                    np.add(out[:m], ws.shaped_buf[:m], out=out[:m])
                self._fade_in_pos = p + m
                if self._fade_in_pos >= self._fade_in_len:
                    self._fading_in = False
                    self._has_conceal_offset = False
                    self._conceal_level.fill(0.0)
            self._last_sample[0] = out[got - 1]
            self.frames_rendered += got

        missing = frames - got
        if missing > 0:
            self.underruns += 1
            self.frames_missing += missing
            if not self._starved:
                self._starved = True
                self._fading_in = False
                self._fade_out_pos = 0
                self._hold_sample[0] = self._last_sample[0]

            p = self._fade_out_pos
            rem_out = self._fade_out_len - p
            if rem_out > 0:
                m = missing if missing <= rem_out else rem_out
                np.multiply(
                    self._fade_out_curve[p : p + m],
                    self._hold_sample,
                    out=out[got : got + m],
                )
                self._fade_out_pos = p + m
                if m < missing:
                    out[got + m : frames].fill(0.0)
                    self._conceal_level.fill(0.0)
                    self._has_conceal_offset = False
                elif self._fade_out_pos >= self._fade_out_len:
                    self._conceal_level.fill(0.0)
                    self._has_conceal_offset = False
                else:
                    self._conceal_level[0] = out[frames - 1]
                    self._has_conceal_offset = True
            else:
                out[got:frames].fill(0.0)
                self._conceal_level.fill(0.0)
                self._has_conceal_offset = False
        elif underflow_flag:
            self.underruns += 1

        gain_val = self._gain_val
        if gain_val == 0.0:
            out.fill(0.0)
        else:
            if gain_val != 1.0:
                np.multiply(out, self._gain_arr, out=out)
            _soft_limit_ws(out, ws)

        self.callbacks += 1
        dt = time.perf_counter() - t0
        if dt > self.max_callback_seconds:
            self.max_callback_seconds = dt

    def snapshot(self, reset_max: bool = False) -> dict[str, int | float | bool]:
        """Returns a telemetry snapshot of plain scalar counters without locking."""
        max_cb = self.max_callback_seconds
        min_fill = self.min_ring_fill if self.min_ring_fill >= 0 else self.ring.fill
        max_fill = self.max_ring_fill
        if reset_max:
            self.max_callback_seconds = 0.0
            self.min_ring_fill = -1
            self.max_ring_fill = 0
        return {
            "callbacks": self.callbacks,
            "frames_rendered": self.frames_rendered,
            "underruns": self.underruns,
            "frames_missing": self.frames_missing,
            "output_underflows": self.output_underflows,
            "max_callback_seconds": max_cb,
            "ring_fill": self.ring.fill,
            "min_ring_fill": min_fill,
            "max_ring_fill": max_fill,
            "primed": self.primed,
        }


def prime(target: SpscRing | CallbackFeeder, frames_needed: int) -> bool:
    """Module-level prime helper delegating to ``target.prime(frames_needed)``."""
    return target.prime(frames_needed)
