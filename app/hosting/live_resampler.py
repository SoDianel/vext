"""Continuous variable-ratio resampler and 2nd-order DLL rate controller (WP-R).

Pure-NumPy live clock-drift compensation for VEXT's v2 audio path (spec §4.3):
- ``AdaptiveResampler``: 24-tap Kaiser-windowed sinc polyphase interpolator
  with linear table interpolation, continuous phase/history across arbitrary
  block boundaries, and sample-accurate ratio-trim ramping.
- ``RateController``: Adriaensen-style 2nd-order delay-locked loop (PI loop
  with low-pass pre-filtered ring-fill error, +-500 ppm clamp, and configurable
  slew-rate limit).
- ``LiveRateMatcher``: pairs ``AdaptiveResampler`` and ``RateController``.
"""

from __future__ import annotations

import math

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

__all__ = ["AdaptiveResampler", "RateController", "LiveRateMatcher"]

_HALF_TAPS: int = 12
_NUM_TAPS: int = 2 * _HALF_TAPS
_NUM_PHASES: int = 2048
_KAISER_BETA: float = 9.6
_DOWNSAMPLE_ROLLOFF: float = 0.94
_RAMP_DURATION_S: float = 0.005

# Small cache of (table, diff_table) keyed by rounded cutoff ratio so repeated
# resampler instantiations at standard sample-rate pairs reuse read-only tables.
_TABLE_CACHE: dict[float, tuple[np.ndarray, np.ndarray]] = {}


def _get_polyphase_tables(cutoff: float) -> tuple[np.ndarray, np.ndarray]:
    key = round(float(cutoff), 9)
    cached = _TABLE_CACHE.get(key)
    if cached is not None:
        return cached

    k = np.arange(-_HALF_TAPS + 1, _HALF_TAPS + 1, dtype=np.float64)
    mu = (np.arange(_NUM_PHASES + 1, dtype=np.float64) / _NUM_PHASES)[:, None]
    x = k[None, :] - mu
    arg = np.clip(1.0 - (x / _HALF_TAPS) ** 2, 0.0, None)
    window = np.i0(_KAISER_BETA * np.sqrt(arg)) / float(np.i0(_KAISER_BETA))
    tbl = key * np.sinc(key * x) * window
    tbl /= tbl.sum(axis=1, keepdims=True)

    table_f32 = np.ascontiguousarray(tbl[:-1], dtype=np.float32)
    dtable_f32 = np.ascontiguousarray(np.diff(tbl, axis=0), dtype=np.float32)
    if len(_TABLE_CACHE) >= 16:
        _TABLE_CACHE.clear()
    _TABLE_CACHE[key] = (table_f32, dtable_f32)
    return table_f32, dtable_f32


class AdaptiveResampler:
    """Variable-ratio streaming polyphase resampler on ``(channels, n)`` float32 blocks.

    Uses a 24-tap Kaiser-windowed sinc table (2048 phases + linear inter-phase
    interpolation) and carries exact float64 read phase plus tap history across
    calls so output is invariant to input chunking and free of block-boundary
    discontinuities.
    """

    HALF_TAPS: int = _HALF_TAPS
    NUM_TAPS: int = _NUM_TAPS

    def __init__(self, in_rate: float, out_rate: float, channels: int = 2) -> None:
        if in_rate <= 0 or out_rate <= 0:
            raise ValueError("in_rate and out_rate must be positive")
        if channels < 1:
            raise ValueError("channels must be >= 1")

        self.in_rate: float = float(in_rate)
        self.out_rate: float = float(out_rate)
        self.channels: int = int(channels)
        self.base_ratio: float = self.in_rate / self.out_rate

        cutoff = 1.0 if self.in_rate <= self.out_rate else (self.out_rate / self.in_rate) * _DOWNSAMPLE_ROLLOFF
        self._table, self._dtable = _get_polyphase_tables(cutoff)

        self._eps: float = 0.0
        self._cur_ratio: float = self.base_ratio
        self._target_ratio: float = self.base_ratio
        self._ramp_len: int = max(1, int(round(_RAMP_DURATION_S * self.out_rate)))
        self._ramp_rem: int = 0
        self._ramp_step: float = 0.0
        self._started: bool = False

        # Preallocated sliding history + staging buffer: avoids per-call reallocations.
        self._buf: np.ndarray = np.empty((self.channels, 8192), dtype=np.float32)
        self._avail: int = 0
        self._pos: float = float(_HALF_TAPS - 1)

        # Preallocated weight scratch for typical block sizes.
        self._w_scratch: np.ndarray = np.empty((2048, _NUM_TAPS), dtype=np.float32)

    @property
    def eps(self) -> float:
        """Target relative ratio trim ``eps`` in ``ratio = (in_rate / out_rate) * (1 + eps)``."""
        return self._eps

    @property
    def ratio(self) -> float:
        """Current instantaneous input-to-output step ratio."""
        return self._cur_ratio

    @property
    def latency_frames(self) -> int:
        """Input-sample index offset corresponding to the first emitted output frame."""
        return _HALF_TAPS - 1

    def reset(self) -> None:
        """Clear buffered history and phase while retaining the configured ratio trim."""
        self._avail = 0
        self._pos = float(_HALF_TAPS - 1)
        self._cur_ratio = self._target_ratio
        self._ramp_rem = 0
        self._ramp_step = 0.0
        self._started = False

    def set_ratio_trim(self, eps: float) -> None:
        """Smoothly steer ``ratio = (in_rate / out_rate) * (1 + eps)``."""
        eps_val = float(eps)
        if not math.isfinite(eps_val) or 1.0 + eps_val <= 0.05:
            raise ValueError(f"invalid ratio trim eps={eps!r}")

        self._eps = eps_val
        target = self.base_ratio * (1.0 + eps_val)
        self._target_ratio = target

        if not self._started or abs(target - self._cur_ratio) <= 1e-15:
            self._cur_ratio = target
            self._ramp_rem = 0
            self._ramp_step = 0.0
        else:
            self._ramp_rem = self._ramp_len
            self._ramp_step = (target - self._cur_ratio) / self._ramp_len

    def _append_input(self, block: np.ndarray) -> None:
        n = block.shape[1]
        needed = self._avail + n
        if needed > self._buf.shape[1]:
            new_cap = max(needed, self._buf.shape[1] * 2)
            grown = np.empty((self.channels, new_cap), dtype=np.float32)
            if self._avail > 0:
                grown[:, : self._avail] = self._buf[:, : self._avail]
            self._buf = grown
        self._buf[:, self._avail : needed] = block
        self._avail = needed

    def _compute_read_positions(self, last_pos: float) -> np.ndarray:
        """Vectorised read positions in buffer coordinates, advancing phase state."""
        if self._ramp_rem == 0:
            step = self._cur_ratio
            m = int(math.floor((last_pos - self._pos) / step)) + 1
            while m > 0 and self._pos + (m - 1) * step > last_pos:
                m -= 1
            while self._pos + m * step <= last_pos:
                m += 1
            if m <= 0:
                return np.empty(0, dtype=np.float64)
            pos = self._pos + step * np.arange(m, dtype=np.float64)
            self._pos += step * m
            return pos

        r0 = self._cur_ratio
        ds = self._ramp_step
        rem = self._ramp_rem
        rt = self._target_ratio
        pos_at_rem = self._pos + rem * r0 + (rem * (rem + 1) * 0.5) * ds

        if pos_at_rem <= last_pos:
            extra = int(math.floor((last_pos - pos_at_rem) / rt))
            m = rem + 1 + max(0, extra)
            while m > rem + 1 and pos_at_rem + (m - 1 - rem) * rt > last_pos:
                m -= 1
            while pos_at_rem + (m - rem) * rt <= last_pos:
                m += 1

            pos = np.empty(m, dtype=np.float64)
            k = np.arange(rem + 1, dtype=np.float64)
            pos[: rem + 1] = self._pos + k * r0 + (k * (k + 1) * 0.5) * ds
            if m > rem + 1:
                u = np.arange(1, m - rem, dtype=np.float64)
                pos[rem + 1 :] = pos_at_rem + u * rt

            self._pos = pos_at_rem + (m - rem) * rt
            self._cur_ratio = rt
            self._ramp_rem = 0
            self._ramp_step = 0.0
            return pos

        # Partial ramp within this chunk: solve quadratic exactly without cancellation.
        delta = last_pos - self._pos
        b = r0 + 0.5 * ds
        disc = max(0.0, b * b + 2.0 * ds * delta)
        denom = b + math.sqrt(disc)
        k_max = int(math.floor((2.0 * delta) / denom)) if denom > 0.0 else 0
        k_max = min(rem - 1, max(0, k_max))

        def _ramp_pos(idx: int) -> float:
            return self._pos + idx * r0 + (idx * (idx + 1) * 0.5) * ds

        while k_max > 0 and _ramp_pos(k_max) > last_pos:
            k_max -= 1
        while k_max + 1 < rem and _ramp_pos(k_max + 1) <= last_pos:
            k_max += 1

        m = k_max + 1
        k = np.arange(m, dtype=np.float64)
        pos = self._pos + k * r0 + (k * (k + 1) * 0.5) * ds

        self._pos = _ramp_pos(m)
        self._cur_ratio = r0 + m * ds
        self._ramp_rem = rem - m
        if self._ramp_rem == 0:
            self._cur_ratio = rt
            self._ramp_step = 0.0
        return pos

    def process(self, block: np.ndarray) -> np.ndarray:
        """Resample ``block`` of shape ``(channels, n)`` -> float32 ``(channels, m)``."""
        arr = np.asarray(block, dtype=np.float32)
        if arr.ndim != 2 or arr.shape[0] != self.channels:
            raise ValueError(
                f"expected block of shape ({self.channels}, n), got {arr.shape}"
            )
        if arr.shape[1] == 0:
            return np.empty((self.channels, 0), dtype=np.float32)

        self._append_input(arr)

        last_pos = float(self._avail - 1 - _HALF_TAPS)
        if last_pos < self._pos:
            return np.empty((self.channels, 0), dtype=np.float32)

        pos = self._compute_read_positions(last_pos)
        m = pos.shape[0]
        if m == 0:
            return np.empty((self.channels, 0), dtype=np.float32)

        base = np.floor(pos).astype(np.intp)
        frac_scaled = (pos - base) * _NUM_PHASES
        p_idx = frac_scaled.astype(np.intp)
        alpha = (frac_scaled - p_idx).astype(np.float32)[:, None]

        if m > self._w_scratch.shape[0]:
            self._w_scratch = np.empty((max(m, self._w_scratch.shape[0] * 2), _NUM_TAPS), dtype=np.float32)
        w = self._w_scratch[:m]
        np.multiply(self._dtable[p_idx], alpha, out=w)
        np.add(self._table[p_idx], w, out=w)

        start_idx = base - (_HALF_TAPS - 1)
        windows = sliding_window_view(self._buf[:, : self._avail], _NUM_TAPS, axis=1)
        out = np.empty((self.channels, m), dtype=np.float32)
        for ch in range(self.channels):
            np.einsum("mk,mk->m", windows[ch, start_idx], w, out=out[ch])

        drop = max(0, int(math.floor(self._pos)) - (_HALF_TAPS - 1))
        if drop > 0:
            rem = self._avail - drop
            if rem > 0:
                self._buf[:, :rem] = self._buf[:, drop : self._avail]
            self._avail = rem
            self._pos -= drop

        self._started = True
        return out


class RateController:
    """2nd-order delay-locked loop (DLL) steering ring-buffer fill to ``target_frames``.

    Low-pass filters the measured fill error, applies a critically damped 2nd-order
    PI loop with anti-windup, clamps ``eps`` to ``+-max_eps`` (default +-500 ppm),
    and enforces a configurable maximum slew rate per second.
    """

    MAX_EPS: float = 500e-6

    def __init__(
        self,
        target_frames: float,
        sample_rate: float = 48000.0,
        bandwidth_hz: float = 0.04,
        damping: float = 1.0,
        max_eps: float = 500e-6,
        max_slew_per_s: float = 150e-6,
        filter_cutoff_hz: float = 0.4,
    ) -> None:
        if target_frames <= 0:
            raise ValueError("target_frames must be positive")
        if sample_rate <= 0:
            raise ValueError("sample_rate must be positive")
        if bandwidth_hz <= 0 or damping <= 0 or filter_cutoff_hz <= 0:
            raise ValueError("bandwidth_hz, damping, and filter_cutoff_hz must be positive")
        if max_eps <= 0 or max_slew_per_s <= 0:
            raise ValueError("max_eps and max_slew_per_s must be positive")

        self.target_frames: float = float(target_frames)
        self.sample_rate: float = float(sample_rate)
        self.bandwidth_hz: float = float(bandwidth_hz)
        self.damping: float = float(damping)
        self.max_eps: float = float(max_eps)
        self.max_slew_per_s: float = float(max_slew_per_s)
        self.filter_cutoff_hz: float = float(filter_cutoff_hz)

        wn = 2.0 * math.pi * self.bandwidth_hz
        self._kp: float = 2.0 * self.damping * wn
        self._ki: float = wn * wn
        self._wc_filt: float = 2.0 * math.pi * self.filter_cutoff_hz

        self._err_filt_s: float = 0.0
        self._integ: float = 0.0
        self._eps: float = 0.0

    @property
    def eps(self) -> float:
        """Current clamped and slew-limited ratio trim ``eps``."""
        return self._eps

    @property
    def filtered_error_frames(self) -> float:
        """Low-pass filtered fill error ``fill - target_frames`` in frames."""
        return self._err_filt_s * self.sample_rate

    def reset(self) -> None:
        """Reset filter, integrator, and output trim to zero."""
        self._err_filt_s = 0.0
        self._integ = 0.0
        self._eps = 0.0

    def update(self, fill_frames: float, dt_s: float) -> float:
        """Advance the DLL by ``dt_s`` seconds given current ``fill_frames`` and return ``eps``."""
        dt = float(dt_s)
        if not math.isfinite(dt) or dt <= 0.0:
            return self._eps
        fill = float(fill_frames)
        if not math.isfinite(fill):
            return self._eps

        raw_err_s = (fill - self.target_frames) / self.sample_rate
        alpha = 1.0 - math.exp(-self._wc_filt * dt)
        self._err_filt_s += alpha * (raw_err_s - self._err_filt_s)

        cand_integ = max(-self.max_eps, min(self.max_eps, self._integ + self._ki * self._err_filt_s * dt))
        raw_eps = self._kp * self._err_filt_s + cand_integ
        saturated_high = raw_eps > self.max_eps and self._err_filt_s > 0.0
        saturated_low = raw_eps < -self.max_eps and self._err_filt_s < 0.0
        if not (saturated_high or saturated_low):
            self._integ = cand_integ

        target_eps = max(-self.max_eps, min(self.max_eps, self._kp * self._err_filt_s + self._integ))
        max_delta = self.max_slew_per_s * dt
        delta = max(-max_delta, min(max_delta, target_eps - self._eps))
        self._eps = max(-self.max_eps, min(self.max_eps, self._eps + delta))
        return self._eps


class LiveRateMatcher:
    """Combines ``AdaptiveResampler`` and ``RateController`` for live ring-buffer pacing."""

    def __init__(
        self,
        in_rate: float,
        out_rate: float,
        target_frames: float,
        channels: int = 2,
        *,
        bandwidth_hz: float = 0.04,
        damping: float = 1.0,
        max_eps: float = 500e-6,
        max_slew_per_s: float = 150e-6,
        filter_cutoff_hz: float = 0.4,
    ) -> None:
        self.in_rate: float = float(in_rate)
        self.out_rate: float = float(out_rate)
        self.target_frames: float = float(target_frames)
        self.channels: int = int(channels)

        self.resampler = AdaptiveResampler(in_rate, out_rate, channels=channels)
        self.controller = RateController(
            target_frames=target_frames,
            sample_rate=out_rate,
            bandwidth_hz=bandwidth_hz,
            damping=damping,
            max_eps=max_eps,
            max_slew_per_s=max_slew_per_s,
            filter_cutoff_hz=filter_cutoff_hz,
        )

    @property
    def eps(self) -> float:
        """Current DLL ratio trim ``eps``."""
        return self.controller.eps

    @property
    def ratio(self) -> float:
        """Current instantaneous resampler ratio."""
        return self.resampler.ratio

    def reset(self) -> None:
        """Reset both controller and resampler state."""
        self.controller.reset()
        self.resampler.reset()

    def update_rate(self, ring_fill_frames: float, dt_s: float) -> float:
        """Update the DLL with ``ring_fill_frames`` over ``dt_s`` and apply the trim."""
        eps = self.controller.update(ring_fill_frames, dt_s)
        self.resampler.set_ratio_trim(eps)
        return eps

    def process(self, input_block: np.ndarray) -> np.ndarray:
        """Resample ``input_block`` at the current rate trim."""
        return self.resampler.process(input_block)

    def pull(
        self,
        ring_fill_frames: float,
        input_block: np.ndarray,
        dt_s: float | None = None,
    ) -> np.ndarray:
        """Update DLL from ``ring_fill_frames`` and resample ``input_block`` in one step."""
        arr = np.asarray(input_block, dtype=np.float32)
        if arr.ndim != 2 or arr.shape[0] != self.channels:
            raise ValueError(
                f"expected input_block of shape ({self.channels}, n), got {arr.shape}"
            )
        step_dt = (arr.shape[1] / self.in_rate) if dt_s is None else float(dt_s)
        if step_dt > 0.0:
            self.update_rate(ring_fill_frames, step_dt)
        return self.resampler.process(arr)
