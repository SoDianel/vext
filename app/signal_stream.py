"""Continuous, stateful Signal DSP. No files, devices, whole-file renders or UI.

Oscillator mip tables are shared with the explicit WAV exporter. Parameter changes
crossfade four milliseconds between phase-continuous banks. Noise filters and
impulse timing retain their history across arbitrary block boundaries.
"""
import copy
import math

import numpy as np

from app import signal_gen as sg


def prepare(patch):
    clean = sg.clean_patch(patch)
    return clean, sg._stack(clean['osc']).reshape(-1)


class _Noise:
    def __init__(self):
        self.state = np.zeros((7, 2), dtype=np.float64)
        self.brown = np.zeros(2)
        self.previous = np.zeros(2)

    @staticmethod
    def pole(x, a, b, state):
        # Bounded passes avoid underflow for the faster-decaying sections.
        out = np.empty_like(x)
        for start in range(0, x.shape[1], 128):
            part = x[:, start:start + 128]
            powers = a ** np.arange(part.shape[1], dtype=np.float64)
            y = a * powers * state[:, None] + b * powers * np.cumsum(part / powers, axis=1)
            out[:, start:start + part.shape[1]] = y
            state[:] = y[:, -1]
        return out

    def read(self, count, color, rng):
        white = rng.uniform(-1, 1, (count, 2)).T
        if color in ('pink', 'blue'):
            # Paul Kellet's pinking coefficients, expressed as vectorized sections:
            # https://www.firstpr.com.au/dsp/pink-noise/ (original music-dsp discussion).
            pink = white * .5362
            for i, (a, b) in enumerate(((.99886, .0555179), (.99332, .0750759),
                                       (.969, .153852), (.8665, .3104856),
                                       (.55, .5329522), (-.7616, -.016898))):
                pink += self.pole(white, a, b, self.state[i])
            delayed = np.concatenate((self.state[6, :, None], white[:, :-1] * .115926), axis=1)
            self.state[6] = white[:, -1] * .115926
            sound = (pink + delayed) * .11
        elif color == 'brown':
            sound = self.pole(white, .9995, .012, self.brown)
        else:
            sound = white
        if color in ('blue', 'violet'):
            difference = np.diff(np.concatenate((self.previous[:, None], sound), axis=1), axis=1)
            self.previous[:] = sound[:, -1]
            sound = difference * (3 if color == 'blue' else .5)
        return sound


class _Bank:
    def __init__(self, prepared, rate, rng, previous=None):
        self.patch, self.table = prepared
        self.rate, self.rng = rate, rng
        o = self.patch['osc']
        count = o['unison']
        share = np.linspace(-.5, .5, count) if count > 1 else np.zeros(1)
        self.hz = o['freq'] * 2 ** ((o['semitones'] + (o['detune'] + share * o['unison_detune']) / 100) / 12)
        self.level = np.clip(np.ceil(np.log2(self.hz * (sg.N // 2) / (.45 * rate))), 0, sg.LEVELS - 1).astype(np.int64)[:, None]
        pans = np.clip(o['pan'] + share * 2 * o['unison_spread'], -1, 1)
        angle = (pans + 1) * np.pi / 4
        self.gains = np.stack((np.cos(angle), np.sin(angle))) * math.sqrt(2 / count)
        self.gains *= (self.hz < rate / 2)[None, :]  # do not fold ultrasonic voices back into audio
        self.phase = rng.random(count) if o['random_phase'] else np.full(count, o['phase'] / 360)
        self.noise = _Noise()
        self.impulse_phase, self.impulse_count = 0.0, 0
        if previous is not None:
            kept = min(count, len(previous.phase))
            self.phase[:kept] = previous.phase[:kept]
            old = previous.patch['osc']
            if o['phase'] != old['phase'] and not o['random_phase']:
                self.phase += (o['phase'] - old['phase']) / 360
            if o['random_phase'] and not old['random_phase']:
                self.phase = rng.random(count)
            self.noise = copy.deepcopy(previous.noise)
            self.impulse_phase, self.impulse_count = previous.impulse_phase, previous.impulse_count

    def read(self, count):
        p, o = self.patch, self.patch['osc']
        positions = np.mod(self.phase[:, None] + self.hz[:, None] / self.rate * np.arange(count), 1)
        self.phase = np.mod(self.phase + self.hz / self.rate * count, 1)
        x = positions * sg.N
        index = np.floor(x).astype(np.int64)
        values = sg._read(self.table, self.level, index, x - index)
        if o['on']:
            polarity = -1 if o['invert'] else 1
            out = (self.gains @ values) * (10 ** (o['level_db'] / 20) * polarity)
        else:
            out = np.zeros((2, count))
        noise = p['noise']
        if noise['on']:
            sound = self.noise.read(count, noise['color'], self.rng)
            if noise['stereo'] == 'same':
                sound[1] = sound[0]
            out += sound * 10 ** (noise['level_db'] / 20)
        impulse = p['impulse']
        step = 1000 / (self.rate * impulse['every_ms'])
        phase = self.impulse_phase + np.arange(count) * step
        indices = np.flatnonzero(np.floor(phase + 1e-10) > np.floor(phase - step + 1e-10))
        if impulse['on'] and len(indices):
            signs = np.ones(len(indices))
            if impulse['polarity'] == 'negative':
                signs *= -1
            elif impulse['polarity'] == 'alternate':
                signs *= np.where((self.impulse_count + np.arange(len(indices))) % 2, -1, 1)
            out[:, indices] += signs * 10 ** (impulse['level_db'] / 20)
        self.impulse_count += len(indices)
        self.impulse_phase = (self.impulse_phase + count * step) % 1
        out += p['dc']
        sg._channels(out, p['channels'])
        # Whole-file normalization and seam processing apply to explicit WAV export only.
        return out * 10 ** ((p['level_db'] + p['master_db']) / 20)


class SignalStream:
    def __init__(self, prepared, rate, seed=None):
        self.rate = int(rate)
        self.rng = np.random.default_rng(seed)
        self.bank = _Bank(prepared, self.rate, self.rng)
        self.old = None
        self.fade_frames = max(1, round(.004 * self.rate))
        self.faded = self.fade_frames if prepared[0]['impulse']['on'] else 0
        self.frames = 0
        self.clipped = False

    def update(self, prepared):
        export_only = ('seconds', 'normalize', 'seam_ms', 'rate')
        if all(prepared[0][k] == self.bank.patch[k] for k in prepared[0] if k not in export_only):
            return
        self.old = self.bank
        self.bank = _Bank(prepared, self.rate, self.rng, self.old)
        self.faded = 0

    def read(self, count):
        if not 0 < count <= 65536:
            raise ValueError('Signal blocks must have 1..65536 frames')
        out = self.bank.read(count)
        if self.faded < self.fade_frames:
            old = self.old.read(count) if self.old else np.zeros_like(out)
            blend = np.minimum(1, (self.faded + np.arange(count)) / self.fade_frames)
            out = old * (1 - blend) + out * blend
            self.faded += count
            if self.faded >= self.fade_frames:
                self.old = None
        self.frames += count
        self.clipped = bool(np.any(np.abs(out) > 1))
        return np.clip(out, -1, 1).astype(np.float32)
