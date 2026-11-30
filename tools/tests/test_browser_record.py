from io import BytesIO
from pathlib import Path
import sys
from unittest.mock import Mock
import numpy as np
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import browser_record as record


@pytest.mark.parametrize('failure', ['rate', 'length', 'exception'])
def test_run_records_loud_bounds_then_finalizes_on_error(monkeypatch, tmp_path, failure):
    job = record._Job(tmp_path / 'fake.wav', BytesIO(), {}, 'signal')
    samples = np.array([[0, 0], [.25, -.5], [0, 0]], dtype=np.float32)
    reader = Mock()
    second = RuntimeError('lost') if failure == 'exception' else (1, 44100 if failure == 'rate' else 48000, job.modes[0], 0, 6, None, samples)
    reader.read.side_effect = [(1, 48000, job.modes[0], 0, 3, None, samples), second]
    monkeypatch.setattr(record.analysis_tap, 'recording_pick', lambda modes: (reader, 'plugin'))
    if failure == 'length':
        monkeypatch.setattr(record, 'MAX_FRAMES', 4)
    finish = Mock()
    monkeypatch.setattr(record, '_finish', finish)
    record._run(job)
    assert (job.frames, job.first, job.last, job.peak, job.through) == (3, 1, 1, .5, 'plugin')
    assert job.file.getvalue() == samples.tobytes() and not job.active
    assert ('sample rate changed' if failure == 'rate' else 'too long' if failure == 'length' else 'lost') in job.error
    finish.assert_called_once_with(job)
