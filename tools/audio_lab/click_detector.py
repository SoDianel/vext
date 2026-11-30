"""Click and dropout detector for the audio lab (WP-0).

Principle: a clean tonal signal (sines, a sum of sines, a slow sweep) is predictable from its own
recent past. A linear predictor fitted on each block of the signal leaves residuals near the float32
rounding floor; a click, a dropout, a duplicated block or a phase jump leaves a residual that stands
far above that. The detector flags samples whose residual exceeds both
    CLICK_RATIO x (median absolute residual of the whole signal)   and   CLICK_FLOOR (absolute)
and merges neighbouring flags into one event.

Predictors:
  * expected_hz given (a pure sine at a known frequency): the exact two-tap recurrence
    x[n] = 2 cos(w) x[n-1] - x[n-2]; residual is ~0 for a clean sine.
  * otherwise: an order-4 least-squares predictor fitted per block of BLOCK frames (with a tiny ridge).
    Order 4 is exact for one sine and for a sum of two, and tracks a slow sweep within a block.

Samples are float32 (n, channels) or (n,) mono. Multi-channel input is judged on the worst channel.
Pure numpy; no audio device is needed.
"""
from __future__ import annotations

import math

import numpy as np

CLICK_RATIO = 8.0       # residual must exceed this multiple of the signal's median absolute residual
CLICK_FLOOR = 1e-3      # ... and this absolute level (about -60 dBFS; clean signals stay far below it)
ORDER = 4               # predictor order (exact for one or two sines)
BLOCK = 512             # frames per least-squares fit
MERGE_GAP = ORDER       # flagged runs closer than this are one event (a click smears over ORDER samples)
ROBUST_RATIO = 8.0     # refit: rows whose error exceeds this multiple of their block median error are left out
ROBUST_FLOOR = 1e-5    # ... and never closer than this to the fit
DROPOUT_MIN_MS = 0.5    # a run of near-zero frames at least this long is a dropout
DROPOUT_EPS = 1e-4      # "near zero" magnitude
DROPOUT_GATE = 1e-3     # the run must sit inside signal: RMS in a window around it above this
DROPOUT_WINDOW_MS = 10.0


def _as_2d(samples) -> np.ndarray:
    x = np.asarray(samples, dtype=np.float64)
    if x.ndim == 1:
        x = x[:, None]
    if x.ndim != 2:
        raise ValueError("samples must be (n,) or (n, channels)")
    return x


def _ls_residual(x: np.ndarray) -> np.ndarray:
    """|x - prediction| for one channel (n,), with a block-wise order-ORDER least-squares predictor."""
    n = x.shape[0]
    out = np.empty(n, dtype=np.float64)
    chunk_blocks = 2048
    for c0 in range(0, n, chunk_blocks * BLOCK):
        c1 = min(n, c0 + chunk_blocks * BLOCK)
        nb = -(-(c1 - c0) // BLOCK)
        m = nb * BLOCK
        # history: the ORDER samples before c0 (zeros at the start of the signal)
        hist = np.zeros(ORDER, dtype=np.float64)
        if c0 > 0:
            hist = x[c0 - ORDER:c0].copy()
        seg = np.zeros(m + ORDER, dtype=np.float64)
        seg[:ORDER] = hist
        seg[ORDER:ORDER + (c1 - c0)] = x[c0:c1]
        # regressors for sample i of the chunk: seg[i + ORDER - k], k = 1..ORDER
        idx = np.arange(m)[:, None] + ORDER - np.arange(1, ORDER + 1)[None, :]
        X = seg[idx].reshape(nb, BLOCK, ORDER)
        y = seg[ORDER:ORDER + m].reshape(nb, BLOCK)
        # judged samples: real ones, and not the first ORDER of the signal (their history is zeros)
        valid = np.zeros(m, dtype=bool)
        valid[:c1 - c0] = True
        if c0 == 0:
            valid[:ORDER] = False
        valid = valid.reshape(nb, BLOCK)
        coef = _fit(X, y, valid)
        # One robust refit: samples far off the first fit (a click, a gap) are left out of the fit,
        # so an event does not drag the prediction of its whole block.
        pred = np.einsum("bnk,bk->bn", X, coef)
        err = np.abs(y - pred)
        scale = np.nanmedian(np.where(valid, err, np.nan), axis=1)
        scale = np.where(np.isfinite(scale), scale, 0.0)[:, None]
        inlier = valid & (err <= np.maximum(ROBUST_RATIO * scale, ROBUST_FLOOR))
        coef = _fit(X, y, inlier)
        pred = np.einsum("bnk,bk->bn", X, coef).reshape(-1)[: c1 - c0]
        out[c0:c1] = np.abs(x[c0:c1] - pred)
        if c0 == 0:
            out[:ORDER] = 0.0  # not judged: no history
    return out


def _fit(X: np.ndarray, y: np.ndarray, use: np.ndarray) -> np.ndarray:
    """Per block ridge least squares of y on X over the rows where `use` is True: coef (nb, ORDER)."""
    Xw = X * use[:, :, None]
    yw = y * use
    A = np.einsum("bnk,bnl->bkl", Xw, Xw)
    c = np.einsum("bnk,bn->bk", Xw, yw)
    ridge = (1e-9 * np.trace(A, axis1=1, axis2=2) / ORDER + 1e-12)[:, None, None]
    A = A + ridge * np.eye(ORDER)[None]
    return np.linalg.solve(A, c[:, :, None])[:, :, 0]


def _sine_residual(x: np.ndarray, expected_hz: float, rate: float) -> np.ndarray:
    """|x - prediction| for one channel, predicting with the exact recurrence of a sine at expected_hz."""
    a = 2.0 * math.cos(2.0 * math.pi * float(expected_hz) / float(rate))
    pred = np.zeros_like(x)
    pred[2:] = a * x[1:-1] - x[:-2]
    res = np.abs(x - pred)
    res[:2] = 0.0  # no history yet
    return res


def residual(samples, rate: int, expected_hz: float | None = None) -> np.ndarray:
    """Per-frame click residual (n,): the worst channel's |x - prediction|."""
    x = _as_2d(samples)
    worst = np.zeros(x.shape[0], dtype=np.float64)
    for ch in range(x.shape[1]):
        col = x[:, ch]
        r = _sine_residual(col, expected_hz, rate) if expected_hz else _ls_residual(col)
        np.maximum(worst, r, out=worst)
    return worst


def detect_clicks(samples, rate: int, expected_hz: float | None = None) -> list[dict]:
    """Click events: [{"t_s": start time in s, "magnitude": peak residual (linear, full scale = 1.0)}]."""
    r = residual(samples, rate, expected_hz)
    if r.size == 0:
        return []
    median = float(np.median(r))
    threshold = max(CLICK_RATIO * median, CLICK_FLOOR)
    hits = np.flatnonzero(r > threshold)
    if hits.size == 0:
        return []
    breaks = np.flatnonzero(np.diff(hits) > MERGE_GAP) + 1
    events = []
    for run in np.split(hits, breaks):
        peak = float(r[run[0]:run[-1] + 1].max())
        events.append({"t_s": round(float(run[0]) / rate, 6), "magnitude": round(peak, 6)})
    return events


def detect_dropouts(samples, rate: int) -> list[dict]:
    """Runs of near-zero frames (all channels) of at least DROPOUT_MIN_MS with signal on both sides:
    [{"t_s": start, "duration_ms": length}]."""
    x = _as_2d(samples)
    n = x.shape[0]
    if n == 0:
        return []
    quiet = np.all(np.abs(x) < DROPOUT_EPS, axis=1)
    min_len = max(1, int(math.ceil(DROPOUT_MIN_MS * rate / 1000.0)))
    # runs of True
    padded = np.concatenate([[False], quiet, [False]]).astype(np.int8)
    edges = np.diff(padded)
    starts = np.flatnonzero(edges == 1)
    ends = np.flatnonzero(edges == -1)
    lengths = ends - starts
    keep = lengths >= min_len
    if not np.any(keep):
        return []
    # windowed power (mean square over all channels) to tell a gap in signal from real silence
    w = max(1, int(DROPOUT_WINDOW_MS * rate / 1000.0))
    power = np.mean(x * x, axis=1)
    csum = np.concatenate([[0.0], np.cumsum(power)])
    def level(lo: int, hi: int) -> float:
        lo, hi = max(0, lo), min(n, hi)
        if hi <= lo:
            return 0.0
        return math.sqrt((csum[hi] - csum[lo]) / (hi - lo))

    out = []
    for s, e in zip(starts[keep], ends[keep]):
        # signal on both sides: a silence at the start or end of a capture is not a dropout
        if level(s - w, s) > DROPOUT_GATE and level(e, e + w) > DROPOUT_GATE:
            out.append({"t_s": round(float(s) / rate, 6), "duration_ms": round((e - s) * 1000.0 / rate, 3)})
    return out


def summarize(samples, rate: int, expected_hz: float | None = None) -> dict:
    """Clicks and dropouts of one capture: counts, the event lists and the worst click."""
    clicks = detect_clicks(samples, rate, expected_hz)
    dropouts = detect_dropouts(samples, rate)
    return {
        "click_count": len(clicks),
        "clicks": clicks,
        "max_click_magnitude": max((c["magnitude"] for c in clicks), default=0.0),
        "dropout_count": len(dropouts),
        "dropouts": dropouts,
    }
