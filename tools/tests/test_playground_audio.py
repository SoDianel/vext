from pathlib import Path
import sys
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import playground_audio as audio


def test_on_record_ignores_stale_news_and_marks_rebuilt_recording(monkeypatch, tmp_path):
    current = str(tmp_path / 'current.wav')
    monkeypatch.setattr(audio, 'recording_path', lambda: current)
    monkeypatch.setattr(audio, '_rec', {'version': 10, 'armed': False})
    monkeypatch.setattr(audio, '_recording', None)
    track = Mock(rate=48000, frames=100)
    factory = Mock(return_value=track)
    monkeypatch.setattr(audio, '_Track', factory)
    monkeypatch.setattr(audio.host_worker, 'read_wav_layout', lambda p: {'rate': 48000})
    audio.on_record({'path': 'older.wav', 'on': True, 'rate': 48000})
    assert audio._rec == {'version': 10, 'armed': False}
    audio.on_record({'path': current, 'on': True, 'rate': 48000, 'dirty': [20, 30]})
    assert audio._rec == {'version': 11, 'armed': True}
    assert [c.args for c in track.mark.call_args_list] == [(0, 100), (20, 30)]
    audio.on_record({'path': current, 'rate': 48000})
    factory.assert_called_once()
