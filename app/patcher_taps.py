"""Separate playback-aligned patcher analyzer and General Output rings."""
import numpy as np
from app import analysis_tap


def write(taps, output, rate, source):
    write_analyzers(taps, rate, source, output.shape[1])
    mode = {'browser': analysis_tap.LIVE, 'audio': analysis_tap.FILE,
            'signal': analysis_tap.SIGNAL}.get(source, analysis_tap.INSTRUMENT)
    out = analysis_tap.patcher_output
    out.ensure(rate, mode, False)
    out.write(None, output)


def write_analyzers(taps, rate, source, frames=None):
    a, b = taps if taps is not None else (None, None)
    if frames is None:
        present = a if a is not None else b
        if present is None:
            return
        frames = present.shape[1]
    mode = {'browser': analysis_tap.LIVE, 'audio': analysis_tap.FILE,
            'signal': analysis_tap.SIGNAL}.get(source, analysis_tap.INSTRUMENT)
    tap = analysis_tap.patcher
    tap.ensure(rate, mode, a is not None)
    with tap.lock:
        tap._flags = (1 if a is not None else 0) | 4 | (8 if b is not None else 0)
        tap._u32[4] = tap._flags
    tap.write(a, b if b is not None else np.zeros((2, frames), dtype=np.float32))


def idle():
    analysis_tap.patcher.idle()
    analysis_tap.patcher_output.idle()
