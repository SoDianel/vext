"""Focused tests for app/midi_monitor.py, app/hosting/midi.py, and app/midi_loopback.py."""
from pathlib import Path
import sys
from unittest.mock import Mock
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import midi_loopback, midi_monitor
from app.hosting import midi


def test_midi_monitor_decode_and_note_name():
    assert midi_monitor.note_name(60) == "C4"
    assert midi_monitor.note_name(69) == "A4"
    assert midi_monitor.decode(b"") == ""
    assert midi_monitor.decode(bytes([0x90, 60, 100])) == "Note On · C4 (60)"
    assert midi_monitor.decode(bytes([0x90, 60, 0])) == "Note Off · C4 (60)"
    assert midi_monitor.decode(bytes([0x82, 61, 40])) == "Note Off · C#4 (61)"
    assert midi_monitor.decode(bytes([0xA1, 60, 50])) == "Poly aftertouch · C4 (60) = 50 · ch 2"
    assert midi_monitor.decode(bytes([0xB0, 64, 127])) == "CC 64 (Sustain) = 127 · ch 1"
    assert midi_monitor.decode(bytes([0xB3, 99, 12])) == "CC 99 = 12 · ch 4"
    assert midi_monitor.decode(bytes([0xC0, 5])) == "Program 5 · ch 1"
    assert midi_monitor.decode(bytes([0xD4, 70])) == "Aftertouch = 70 · ch 5"
    assert midi_monitor.decode(bytes([0xE0, 0x00, 0x40])) == "Pitch bend +0 (8192) · ch 1"
    assert midi_monitor.decode(bytes([0xE0, 0x7F, 0x7F])) == "Pitch bend +8191 (16383) · ch 1"
    assert midi_monitor.decode(bytes([0xF8, 0x01])) == "F8 01"


def test_midi_monitor_ring_filtering_reconcile_and_activity(monkeypatch):
    cfg = {"inputs": ["Keystation"], "channel": 2, "block_pitchbend": True, "reserved": ["VEXT"]}
    busy = [False]
    plugin_in = [None]
    opened_calls = []

    class FakeMidiInputs:
        def __init__(self, cb):
            self.cb = cb
            self.closed = 0
            self.shut = 0

        def open(self, wanted, reserved):
            opened_calls.append((wanted, list(reserved)))
            if len(opened_calls) == 1:
                return {"open": [], "failed": [{"id": "Keystation", "error": "busy"}], "available": ["Keystation"]}
            return {"open": ["Keystation"], "failed": [], "available": ["Keystation"]}

        def close(self):
            self.closed += 1

        def shutdown(self):
            self.shut += 1

    monkeypatch.setattr(midi, "MidiInputs", FakeMidiInputs)
    now = [100.0]
    monkeypatch.setattr(midi_monitor.time, "monotonic", lambda: now[0])

    mon = midi_monitor.MidiMonitor(lambda: dict(cfg), lambda: busy[0], lambda: plugin_in[0])
    mon.reconcile()
    assert len(opened_calls) == 1
    assert mon.activity()["failed"][0]["id"] == "Keystation"

    # Before RETRY_S elapses, reconcile does not re-open
    now[0] = 102.0
    mon.reconcile()
    assert len(opened_calls) == 1

    # After RETRY_S elapses with failed inputs, reconcile retries
    now[0] = 110.0
    mon.reconcile()
    assert len(opened_calls) == 2
    assert mon.activity()["owner"] == "monitor"

    # Record messages: non-channel and bypassed pitch bend are dropped; other channel is flagged
    mon.record(b"")
    mon.record(bytes([0xF8]))
    mon.record(bytes([0xE1, 0, 64]), "Keystation")
    mon.record(bytes([0x90, 60, 100]), "Keystation", t=1.0)  # ch 1 != ch 2 -> filtered
    mon.record(bytes([0x91, 64, 90]), "Keystation", t=2.0)   # ch 2 -> clean
    mon.record_worker([[3.0, "Keystation", [0xB1, 1, 64]], "bad-item"])
    mon._on_message(bytes([0x81, 64, 0]), 4.0, "Keystation")

    act0 = mon.activity(since=0)
    assert act0["seq"] == 4
    assert len(act0["events"]) == 4
    assert act0["events"][0]["flags"] == ["filtered"]
    assert act0["events"][1]["flags"] == []
    assert act0["events"][2]["source"] == "plugin"
    assert len(mon.activity(since=2)["events"]) == 2
    assert mon.activity(since=4)["events"] == []

    # Plugin takes ownership -> activity reports plugin and reconcile closes monitor inputs
    busy[0] = True
    plugin_in[0] = {"open": ["Keystation"], "failed": []}
    assert mon.activity()["owner"] == "plugin"
    mon.reconcile()
    assert mon._opened_for is None

    # Thread lifecycle start / poke / shutdown
    mon.start()
    mon.poke()
    mon.shutdown()
    assert mon._inputs is None


def test_hosting_midi_helpers_and_open_close(monkeypatch):
    assert midi.message_length(0x90) == 3
    assert midi.message_length(0xC3) == 2
    assert midi.message_length(0xF8) == 0

    assert "another application" in midi._error_text(midi.MMSYSERR_ALLOCATED)
    assert midi._error_text(midi.MMSYSERR_BADDEVICEID) == "not connected"
    assert midi._error_text(midi.MMSYSERR_NODRIVER) == "not connected"
    monkeypatch.setattr(midi._winmm, "midiInGetErrorTextW", lambda code, buf, n: 1)
    assert midi._error_text(99) == "WinMM error 99"

    # list_inputs: duplicates get #2, blank name gets fallback, strict raises on failure
    names = {0: "Board", 1: "Board", 2: "   ", 3: None}
    monkeypatch.setattr(midi._winmm, "midiInGetNumDevs", lambda: 4)

    def fake_caps(index, caps_ptr, size):
        if names[index] is None:
            return 1
        caps_ptr._obj.szPname = names[index]
        return 0

    monkeypatch.setattr(midi._winmm, "midiInGetDevCapsW", fake_caps)
    listed = midi.list_inputs()
    assert [d["id"] for d in listed] == ["Board", "Board #2", "MIDI input 3"]
    with pytest.raises(OSError, match="Could not inspect"):
        midi.list_inputs(strict=True)

    # MidiInputs.open with mocked winmm handles open, start error, missing, reserved
    monkeypatch.setattr(midi, "list_inputs", lambda: [
        {"index": 0, "id": "Board", "name": "Board"},
        {"index": 1, "id": "BadStart", "name": "BadStart"},
        {"index": 2, "id": "VEXT Port", "name": "VEXT Port"},
    ])
    next_handle = [100]
    closed_handles = []

    def fake_open(href, idx, tid, inst, flags):
        if idx == 99:
            return midi.MMSYSERR_ALLOCATED
        next_handle[0] += 1
        href._obj.value = next_handle[0]
        return 0

    def fake_start(h):
        return midi.MMSYSERR_ALLOCATED if h.value == 102 else 0

    monkeypatch.setattr(midi._winmm, "midiInOpen", fake_open)
    monkeypatch.setattr(midi._winmm, "midiInStart", fake_start)
    monkeypatch.setattr(midi._winmm, "midiInStop", lambda h: 0)
    monkeypatch.setattr(midi._winmm, "midiInReset", lambda h: 0)
    monkeypatch.setattr(midi._winmm, "midiInClose", lambda h: closed_handles.append(h.value) or 0)

    mi = midi.MidiInputs(lambda *a: None)
    try:
        res = mi.open(["Board", "BadStart", "Missing"], reserved_inputs=["vext port"])
        assert res["open"] == ["Board"]
        assert res["available"] == ["Board", "BadStart"]
        assert {f["id"] for f in res["failed"]} == {"Missing", "BadStart"}
        assert mi.open_ids == ["Board"]

        res_all = mi.open("*", reserved_inputs=["VEXT Port"])
        assert res_all["open"] == ["Board", "BadStart"]
    finally:
        mi.shutdown()
    assert closed_handles


def test_midi_loopback_inspect_states(monkeypatch):
    monkeypatch.setattr(midi, "list_inputs", lambda strict=False: [{"name": "LoopA"}])
    from app.hosting import midi_output
    monkeypatch.setattr(midi_output, "list_outputs", lambda strict=False: ["LoopA"])
    ok = midi_loopback.inspect("LoopA")
    assert ok["state"] == "available" and ok["input_matches"] == 1 and ok["output_matches"] == 1

    monkeypatch.setattr(midi_output, "list_outputs", lambda strict=False: ["LoopA", "LoopA"])
    assert midi_loopback.inspect("LoopA")["state"] == "ambiguous"

    monkeypatch.setattr(midi_output, "list_outputs", lambda strict=False: ["Other"])
    assert midi_loopback.inspect("LoopA")["state"] == "missing"

    monkeypatch.setattr(midi, "list_inputs", Mock(side_effect=OSError("no winmm")))
    assert midi_loopback.inspect("LoopA")["state"] == "unavailable"
