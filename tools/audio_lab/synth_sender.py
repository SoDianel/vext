"""Synthetic browser sender for the audio lab (WP-0).

Produces the stream the browser capture would deliver to the live worker: interleaved float32 stereo
chunks (little-endian, 2 channels) of a sine, `chunk` frames each (browser_capture.js sends 2048; the
worker's BROWSER_CHUNK is the same value), at `in_rate`.

Impairments, all deterministic for a given seed:
  ppm          the producer's clock runs faster (+) or slower (-) than nominal: chunks become ready
               that much sooner (or later) on the simulated clock. The sample values stay the sine at
               nominal `in_rate`, so the engine sees the drift as a rate mismatch.
  jitter_ms    stall model: every `jitter_every_s` seconds the sender holds everything it produces for
               `jitter_ms`, then delivers the whole backlog at once.
  loss         probability that a whole chunk is lost (never delivered). The sample index still advances,
               so the sine stays continuous around the hole.

`stream()` yields (send_time_s, bytes) in delivery order on a simulated clock (no sleeping). With
`realtime=True` it sleeps until each send time, for driving a live path by hand.
"""
from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass

import numpy as np

BROWSER_CHUNK = 2048  # frames per message: keep in step with app/host_worker.py BROWSER_CHUNK


@dataclass
class SenderStats:
    chunks_ready: int = 0
    chunks_sent: int = 0
    chunks_lost: int = 0
    frames_lost: int = 0


class SynthSender:
    def __init__(self, in_rate: int = 48000, chunk: int = BROWSER_CHUNK, freq_hz: float = 997.0,
                 level_dbfs: float = -12.0, ppm: float = 0.0, jitter_ms: float = 0.0,
                 jitter_every_s: float = 5.0, loss: float = 0.0, seed: int = 0):
        if in_rate <= 0 or chunk <= 0:
            raise ValueError("in_rate and chunk must be positive")
        if not 0.0 <= loss < 1.0:
            raise ValueError("loss must be in [0, 1)")
        if jitter_every_s <= 0 and jitter_ms > 0:
            raise ValueError("jitter_every_s must be positive when jitter_ms is set")
        self.in_rate = int(in_rate)
        self.chunk = int(chunk)
        self.freq_hz = float(freq_hz)
        self.amplitude = 10.0 ** (float(level_dbfs) / 20.0)
        self.ppm = float(ppm)
        self.jitter_s = float(jitter_ms) / 1000.0
        self.jitter_every_s = float(jitter_every_s)
        self.loss = float(loss)
        self.seed = int(seed)
        self.effective_rate = self.in_rate * (1.0 + self.ppm * 1e-6)  # the producer's real sample rate
        self.stats = SenderStats()

    # ---- the stream -------------------------------------------------------------------

    def ready_time(self, k: int) -> float:
        """Simulated time (s) at which chunk k (0-based) has been produced."""
        return (k + 1) * self.chunk / self.effective_rate

    def arrival_time(self, ready: float) -> float:
        """Stall model: a chunk produced inside a stall window is held to the window's end."""
        if self.jitter_s <= 0.0:
            return ready
        m = math.floor(ready / self.jitter_every_s)
        window_start = m * self.jitter_every_s
        if m >= 1 and ready - window_start < self.jitter_s:
            return window_start + self.jitter_s
        return ready

    def samples(self, k: int) -> np.ndarray:
        """Chunk k as (chunk, 2) float32: the sine at nominal in_rate, both channels alike."""
        n = np.arange(k * self.chunk, (k + 1) * self.chunk, dtype=np.float64)
        wave = self.amplitude * np.sin(2.0 * np.pi * self.freq_hz * n / self.in_rate)
        return np.repeat(wave[:, None].astype(np.float32), 2, axis=1)

    def stream(self, seconds: float, realtime: bool = False):
        """Yields (send_time_s, bytes) for every chunk that is delivered before `seconds`."""
        rng = random.Random(self.seed)
        self.stats = SenderStats()
        total = int(math.floor(seconds * self.effective_rate / self.chunk))
        t0 = time.monotonic()
        for k in range(total):
            ready = self.ready_time(k)
            self.stats.chunks_ready += 1
            lost = self.loss > 0.0 and rng.random() < self.loss  # drawn for every chunk, in order
            if lost:
                self.stats.chunks_lost += 1
                self.stats.frames_lost += self.chunk
                continue
            send = self.arrival_time(ready)
            if send >= seconds:
                break
            if realtime:
                delay = t0 + send - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
            self.stats.chunks_sent += 1
            yield send, self.samples(k).astype("<f4").tobytes()


def frames_from_bytes(data: bytes) -> np.ndarray:
    """The (n, 2) float32 frames of one message (what the worker's TCP reader makes of it)."""
    usable = len(data) - len(data) % 8
    return np.frombuffer(data[:usable], dtype="<f4").reshape(-1, 2)
