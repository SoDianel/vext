"""Continuous Signal DSP and worker lifecycle. No real audio device, plugin or window."""
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-signal-stream-test-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import numpy as np
import pytest
from app import host_worker, signal_gen
from app.signal_stream import SignalStream, prepare


def patch(**changes):
    return signal_gen.clean_patch({'normalize': False, 'seam_ms': 0, 'level_db': 0, **changes})


def samples(p, count, block=512, seed=42):
    stream = SignalStream(prepare(p), p['rate'], seed=seed)
    return np.concatenate([stream.read(min(block, count - i)) for i in range(0, count, block)], axis=1)


@pytest.mark.parametrize('color', ['white', 'pink', 'brown', 'blue', 'violet'])
def test_noise_is_block_boundary_invariant_and_stereo_modes_work(color):
    p = patch(osc={'on': False}, noise={'on': True, 'color': color, 'stereo': 'independent'})
    a = samples(p, 12000, block=512)
    b = samples(p, 12000, block=117)
    np.testing.assert_allclose(a, b, atol=1e-6)
    assert np.isfinite(a).all()
    independent = samples(p, 96000)
    assert abs(np.corrcoef(independent[:, 1000:])[0, 1]) < .35
    p['noise']['stereo'] = 'same'
    linked = samples(p, 12000)
    np.testing.assert_array_equal(linked[0], linked[1])


def test_sine_stays_continuous_across_blocks():
    p = patch(osc={'freq': 997})
    out = samples(p, 48000, block=513)
    expected = np.sin(np.arange(48000) * 2 * np.pi * 997 / 48000)
    np.testing.assert_allclose(out[0, 300:], expected[300:], atol=2e-6)
    np.testing.assert_array_equal(out[0], out[1])


def test_parameter_changes_preserve_clock_and_crossfade_polarity():
    p = patch(osc={'freq': 997})
    engine = SignalStream(prepare(p), 48000, seed=1)
    engine.read(1000)
    previous_phase = engine.bank.phase.copy()
    p['osc'].update(freq=440, invert=True, unison=7)
    engine.update(prepare(p))
    assert engine.frames == 1000
    np.testing.assert_array_equal(engine.bank.phase[:1], previous_phase)
    out = engine.read(512)
    assert engine.frames == 1512
    assert np.max(np.abs(np.diff(out, axis=1))) < .6
    assert len(engine.bank.phase) == 7


def test_impulses_are_sample_accurate_across_blocks():
    p = patch(osc={'on': False}, impulse={'on': True, 'every_ms': 1000, 'polarity': 'alternate'})
    out = samples(p, 120000, block=513)
    indices = np.flatnonzero(out[0])
    np.testing.assert_array_equal(indices, [0, 48000, 96000])
    np.testing.assert_array_equal(out[0, indices], [1, -1, 1])
    np.testing.assert_array_equal(out[0], out[1])


@pytest.mark.parametrize('color,slope', [('white', 0), ('pink', -3), ('brown', -6), ('blue', 3), ('violet', 6)])
def test_noise_color_has_the_expected_broad_spectral_slope(color, slope):
    p = patch(level_db=-12, osc={'on': False}, noise={'on': True, 'color': color})
    data = samples(p, 192000)[0, 48000:]
    spectrum = abs(np.fft.rfft(data)) ** 2
    freq = np.fft.rfftfreq(len(data), 1 / 48000)
    centers = np.array([300, 600, 1200, 2400, 4800])
    power = [spectrum[(freq > f / 1.15) & (freq < f * 1.15)].mean() for f in centers]
    measured = np.polyfit(np.log2(centers), 10 * np.log10(power), 1)[0]
    assert abs(measured - slope) < .7, (color, measured)


def test_streaming_does_not_use_the_file_renderer(monkeypatch):
    def forbidden(*args):
        raise AssertionError('whole-file rendering must never be used for playback')
    monkeypatch.setattr(signal_gen, 'render', forbidden)
    monkeypatch.setattr(signal_gen, 'save', forbidden)
    p = patch()
    engine = SignalStream(prepare(p), 48000)
    for frequency in (100, 200, 300, 400):
        p['osc']['freq'] = frequency
        engine.update(prepare(p))
        assert engine.read(512).shape == (2, 512)


def test_wav_export_settings_do_not_change_the_live_samples():
    p = patch(noise={'on': True, 'color': 'pink'})
    a = SignalStream(prepare(p), 48000, seed=7)
    b = SignalStream(prepare(p), 48000, seed=7)
    np.testing.assert_array_equal(a.read(1024), b.read(1024))
    p.update(seconds=60, normalize=True, seam_ms=100)
    a.update(prepare(p))
    np.testing.assert_array_equal(a.read(2048), b.read(2048))


def test_worker_updates_do_not_reopen_the_device_or_reset_generation(monkeypatch, tmp_path):
    opened, frames = [], []
    class Output:
        latency = .01
        def start(self): pass
        def write(self, block):
            frames.append(block.copy())
            time.sleep(.001)
            return False
        def close(self): pass
    def open_stream(sd, audio, notes):
        opened.append(dict(audio))
        return Output(), 48000, 512, {'rate': 48000, 'block': 512}
    class Identity:
        def __call__(self, data, rate, reset=False): return data
    class Midi:
        def drain(self, *args): return []
        def listen(self, on): pass
    monkeypatch.setattr(host_worker, 'sounddevice_module', lambda *args: None)
    monkeypatch.setattr(host_worker.Player, '_open_stream', staticmethod(open_stream))
    monkeypatch.setattr(host_worker, '_com_init', lambda: None)
    monkeypatch.setattr(host_worker, '_com_done', lambda *args: None)
    monkeypatch.setattr(host_worker, '_pro_audio_thread', lambda: None)
    monkeypatch.setattr(host_worker, '_normal_thread', lambda *args: None)
    monkeypatch.setattr(host_worker, 'emit', lambda *args, **kwargs: None)
    player = host_worker.Player(Identity(), None, midi=Midi())
    p = patch(level_db=-18)
    audio = {'samplerate': 48000, 'blocksize': 512}
    try:
        player.signal(p, audio)
        generation = player._gen
        for frequency in range(200, 1200, 100):
            p['osc']['freq'] = frequency
            player.signal(p, audio)
            time.sleep(.003)
        assert len(opened) == 1
        assert player._gen == generation
        assert len(frames) > 4
        assert player._mode == 'signal'
        player.set_tap(str(tmp_path / 'late-analysis.bin'))
        deadline = time.monotonic() + 2
        while player._tap.header()['written'] < 1024:
            assert time.monotonic() < deadline, 'analysis attached after Start did not receive live blocks'
            time.sleep(.005)
        from app import analysis_tap
        assert player._tap.header()['mode'] == analysis_tap.SIGNAL
    finally:
        player.stop()
        player.close_tap()
    assert not player._thread.is_alive()
