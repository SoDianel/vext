"""Focused tests for app/analysis_tap.py (ring writer/reader, mmap lifecycle, silence skip, selection, pack_frame)."""
from pathlib import Path
import struct
import sys
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import analysis_tap as tap


def test_inprocess_tap_wrap_silence_bypass_and_newest():
    ring = tap.InProcessTap(capacity=16)
    ring.start(48000, tap.FILE, has_before=True)
    ring.ensure(48000, tap.FILE, has_before=True)  # idempotent when unchanged
    g1 = ring.header()["gen"]
    assert g1 == 1

    # Write stereo block that wraps across ring capacity
    b1 = np.full((2, 10), 0.25, dtype=np.float32)
    a1 = np.full((2, 10), 0.5, dtype=np.float32)
    ring.write(b1, a1, bypass=False)
    b2 = np.full((2, 10), -0.25, dtype=np.float32)
    a2 = np.full((2, 10), -0.5, dtype=np.float32)
    ring.write(b2, a2, bypass=True)

    # Sequential read gets oldest still held (frames 4..20 -> 16 frames), newest=True gets tail
    gen, rate, mode, flags, end, before, after = ring.read(g1, 0, 8, newest=False)
    assert gen == g1 and rate == 48000 and mode == tap.FILE and (flags & 2) == 2
    assert end == 12 and len(after) == 8 and before[0, 0] == pytest.approx(0.25)

    gen2, _, _, _, end2, _, after2 = ring.read(g1, 0, 4, newest=True)
    assert gen2 == g1 and end2 == 20 and len(after2) == 4 and after2[-1, 0] == pytest.approx(-0.5)

    # Oversized block keeps newest `capacity` frames
    big = np.arange(40, dtype=np.float32).reshape(2, 20) + 1.0
    ring.write(big, big)
    assert ring.header()["written"] == 36

    # Silence skip stops advancing written once quiet exceeds SILENCE_S * rate
    ring.start(10, tap.INSTRUMENT, has_before=False)
    silent = np.zeros((2, 4), dtype=np.float32)
    ring.write(None, silent)  # 4 <= 5 (0.5s * 10Hz) -> written
    w1 = ring.header()["written"]
    ring.write(None, silent)  # 8 > 5 -> skipped
    assert ring.header()["written"] == w1
    # Instrument has_before=False returns zero before array
    _, _, _, _, _, bef_inst, aft_inst = ring.read(ring.header()["gen"], 0, 4)
    assert len(aft_inst) == 4 and np.all(bef_inst == 0)

    ring.idle()
    assert ring.header()["mode"] == tap.IDLE


def test_tap_writer_reader_remove_and_sweep(tmp_path):
    ring_path = tmp_path / "tap-1.bin"
    bad_path = tmp_path / "tap-bad.bin"
    bad_path.write_bytes(b"not a ring" * 16)
    with pytest.raises(ValueError):
        tap.TapReader(str(bad_path))

    writer = tap.TapWriter(str(ring_path), capacity=1024)
    reader = tap.TapReader(str(ring_path))
    try:
        writer.start(48000, tap.LIVE, has_before=True)
        block = np.ones((2, 32), dtype=np.float32) * 0.3
        writer.write(block, block * 2.0)
        gen, rate, mode, flags, end, before, after = reader.read(None, 0, 64)
        assert gen == 1 and rate == 48000 and mode == tap.LIVE and end == 32
        assert np.allclose(before, 0.3) and np.allclose(after, 0.6)
        # Pack wire frame & verify VXAN header
        wire = tap.pack_frame(gen, rate, mode, flags, end, before, after)
        magic, w_rate, w_mode, w_flags, w_gen, w_end, w_n = struct.unpack_from("<4sIIIIQI", wire, 0)
        assert (magic, w_rate, w_mode, w_flags, w_gen, w_end, w_n) == (b"VXAN", 48000, tap.LIVE, flags, 1, 32, 32)
    finally:
        reader.close()
        writer.close()

    # read_path caches TapReader; release + remove deletes the file
    assert tap.read_path(str(bad_path)) is None
    assert tap.read_path("") is None
    r2 = tap.read_path(str(ring_path))
    assert r2 is not None
    tap.remove(str(ring_path), tries=3)
    assert not ring_path.exists()

    # sweep removes stale tap-*.bin files and ignores other files
    stale = tmp_path / "tap-stale.bin"
    keep = tmp_path / "keep.bin"
    stale.write_bytes(b"x")
    keep.write_bytes(b"y")
    tap.sweep(str(tmp_path))
    assert not stale.exists() and keep.exists()


def test_wanted_listeners_patcher_and_status(monkeypatch):
    seen = []
    tap.add_listener(lambda: seen.append(tap.wanted()))
    tap.add_listener(lambda: (_ for _ in ()).throw(RuntimeError("ignore")))
    try:
        tap.client_added()
        assert tap.wanted() is True
        tap.set_recording(True)
        tap.client_removed()
        assert tap.wanted() is True
        tap.set_recording(False)
        assert tap.wanted() is False
        assert len(seen) >= 4

        # Patcher presence + status when idle & active
        tap.set_patcher_presence({
            "nodes": [{"id": "a", "kind": "analyzer_a"}, {"id": "b", "kind": "analyzer_b"}],
            "edges": [{"type": "audio", "to": "a"}],
        })
        tap.set_patcher_active(True)
        st_idle = tap.status()
        assert st_idle["patcher"] is True and st_idle["has_before"] is True and st_idle["has_after"] is False
        assert tap.recording_rings()[0][1] == "Patcher"
        assert tap.recording_pick() == (None, None)

        tap.patcher_output.start(48000, tap.SIGNAL, has_before=True)
        tap.patcher_output.write(np.ones((2, 8), dtype=np.float32), np.ones((2, 8), dtype=np.float32))
        picked_rec = tap.recording_pick()
        assert picked_rec[1] == "Patcher"
        st_active = tap.status(picked_rec)
        assert st_active["source"] == "signal" and st_active["rate"] == 48000
    finally:
        tap.set_patcher_active(False)
        tap._listeners.clear()
