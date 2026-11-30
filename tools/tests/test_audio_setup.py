"""Audio listing branches with device enumeration mocked."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import audio_setup as audio


def test_describe_asio_errors_and_chosen_rates(monkeypatch):
    monkeypatch.setattr(audio, 'drivers', lambda: [])
    monkeypatch.setattr(audio.host_worker, 'asio_driver_names', lambda: [])
    assert audio.describe('asio')['error'] == 'No ASIO driver is installed.'
    monkeypatch.setattr(audio.host_worker, 'asio_driver_names', lambda: ['Driver'])
    monkeypatch.setattr(audio, '_asio_listing', lambda refresh: {'ok': False, 'error': 'busy'})
    assert audio.describe('asio')['error'] == 'busy'
    device = dict(id='Driver, ASIO', name='Driver', hostapi=audio.host_worker.DRIVERS['asio'],
                  default_samplerate=48000, rates={'rates': [48000], 'native': [48000]})
    monkeypatch.setattr(audio, '_asio_listing', lambda refresh: {'outputs': [device]})
    out = audio.describe('asio', 'Driver, ASIO')
    assert out['error'] is None and out['device'] == 'Driver, ASIO'
    assert out['rates'] == device['rates'] and out['device_rate'] == 48000


def test_describe_invalid_driver_and_listing_failure(monkeypatch):
    monkeypatch.setattr(audio, 'drivers', lambda: [])
    def fail():
        raise RuntimeError('offline')
    monkeypatch.setattr(audio, '_local_listing', fail)
    out = audio.describe('unknown')
    assert out['driver'] == 'wasapi' and out['device'] is None
    assert out['error'] == "Couldn't list the audio devices: offline"
