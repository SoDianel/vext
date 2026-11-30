"""Tests for VST3 / worker MIDI output routing (G4): midi_output.py, host_worker.py Player & loaded event."""

import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app import host_worker as hw
from app.hosting import midi_output


class Exit(BaseException):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def test_midi_output_send_midi_short_and_sysex(monkeypatch):
    class FakeApi:
        def __init__(self):
            self.opened = 0
            self.closed = 0
            self.short_msgs = []
            self.long_msgs = []

        def midiOutOpen(self, handle, index, *_):
            self.opened += 1
            handle._obj.value = 42
            return 0

        def midiOutShortMsg(self, handle, packed):
            self.short_msgs.append((handle, packed))
            return 0

        def midiOutPrepareHeader(self, handle, header, size):
            return 0

        def midiOutLongMsg(self, handle, header, size):
            h = header._obj
            self.long_msgs.append(ctypes_bytes(h.data, h.length))
            h.flags |= 1  # MHDR_DONE
            return 0

        def midiOutUnprepareHeader(self, *args):
            return 0

        def midiOutReset(self, handle):
            return 0

        def midiOutClose(self, handle):
            self.closed += 1
            return 0

    import ctypes

    def ctypes_bytes(ptr, length):
        return ctypes.string_at(ptr, length)

    api = FakeApi()
    monkeypatch.setattr(midi_output, "_outputs", lambda: [(0, "LoopOut")])
    monkeypatch.setattr(midi_output, "_api", lambda: api)
    monkeypatch.setattr(midi_output, "_persistent_outputs", {})

    try:
        midi_output.send_midi("LoopOut", b"\x90\x3c\x64")  # Note On: 0x643c90
        midi_output.send_midi("LoopOut", b"\xc0\x05")      # Program Change: 0x05c0
        midi_output.send_midi("LoopOut", b"\xb0\x01\x40")  # CC1 = 64: 0x4001b0
        midi_output.send_midi("LoopOut", b"\xf0\x7d\x01\xf7")  # SysEx via LongMsg
        assert api.opened == 1
        assert api.closed == 0
        assert [msg for _, msg in api.short_msgs] == [0x643C90, 0x0005C0, 0x4001B0]
        assert api.long_msgs == [b"\xf0\x7d\x01\xf7"]
    finally:
        midi_output.close_outputs()
    assert api.closed == 1


def test_render_drains_take_midi_out_in_order_and_skips_none(monkeypatch):
    sent = []
    done = threading.Event()
    emitted = []

    def fake_send_midi(port, data):
        sent.append((port, data))
        if len(sent) == 3:
            done.set()

    monkeypatch.setattr(midi_output, "send_midi", fake_send_midi)
    monkeypatch.setattr(midi_output, "close_outputs", lambda: None)
    monkeypatch.setattr(hw, "emit", lambda event, **fields: emitted.append((event, fields)))

    out_batches = [
        [
            {"type": "note_on", "offset": 0, "channel": 0, "midi": b"\x90\x3c\x64"},
            {"type": "note_expression", "offset": 4, "channel": 0, "midi": None},
            {"type": "cc", "offset": 8, "channel": 0, "midi": b"\xb0\x01\x7f"},
            {"type": "note_off", "offset": 12, "channel": 0, "midi": b"\x80\x3c\x00"},
        ]
    ]

    class FakePlugin:
        name = "Arp"
        is_instrument = False
        accepts_midi = True
        midi_out_capable = True
        no_output = False

        def __call__(self, data, rate, reset=False, midi=None):
            return np.zeros((2, data.shape[1]), dtype=np.float32)

        def take_midi_out(self):
            return out_batches.pop(0) if out_batches else []

    player = hw.Player(FakePlugin(), None)
    hw._source_command("midi_output", {"port": "LoopOut"}, player, {})
    try:
        player._process(np.zeros((2, 64), dtype=np.float32), 48000, [(0, b"\x90\x3c\x64")])
        assert done.wait(timeout=2.0)
    finally:
        player.midi_out.shutdown()

    assert sent == [
        ("LoopOut", b"\x90\x3c\x64"),
        ("LoopOut", b"\xb0\x01\x7f"),
        ("LoopOut", b"\x80\x3c\x00"),
    ]
    # No per-MIDI-message JSON events emitted.
    assert emitted == []


def test_slow_midi_output_sink_does_not_block_render_step(monkeypatch):
    sent = []
    all_done = threading.Event()

    def slow_send_midi(port, data):
        time.sleep(0.15)
        sent.append((port, data))
        if len(sent) == 3:
            all_done.set()

    monkeypatch.setattr(midi_output, "send_midi", slow_send_midi)
    monkeypatch.setattr(midi_output, "close_outputs", lambda: None)
    monkeypatch.setenv("VEXT_MIDI_OUTPUT", "SlowPort")

    class FakePlugin:
        name = "SlowMidiOut"
        is_instrument = False
        accepts_midi = True
        midi_out_capable = True
        no_output = False

        def __call__(self, data, rate, reset=False, midi=None):
            return np.zeros((2, data.shape[1]), dtype=np.float32)

        def take_midi_out(self):
            return [
                {"type": "note_on", "offset": 0, "channel": 0, "midi": b"\x90\x40\x7f"},
                {"type": "cc", "offset": 10, "channel": 0, "midi": b"\xb0\x0b\x40"},
                {"type": "note_off", "offset": 20, "channel": 0, "midi": b"\x80\x40\x00"},
            ]

    player = hw.Player(FakePlugin(), None)
    try:
        t0 = time.perf_counter()
        player._process(np.zeros((2, 64), dtype=np.float32), 48000)
        elapsed = time.perf_counter() - t0
        # 3 * 0.15s = 0.45s in the background; render step must return immediately.
        assert elapsed < 0.05
        assert all_done.wait(timeout=2.0)
    finally:
        player.midi_out.shutdown()

    assert [data for _, data in sent] == [b"\x90\x40\x7f", b"\xb0\x0b\x40", b"\x80\x40\x00"]


@pytest.mark.parametrize("capable", [True, False])
def test_loaded_event_reports_midi_out_capable(monkeypatch, capable):
    events = []
    monkeypatch.setattr(hw, "emit", lambda event, **fields: events.append((event, fields)))
    monkeypatch.setattr(hw, "_space", SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(hw, "_editor", SimpleNamespace(owner=None, ready=threading.Event()))
    monkeypatch.setattr(hw, "_LiveInput", lambda: SimpleNamespace(port=4444, key="secret"))
    monkeypatch.setattr(hw, "_start_session_watchers", lambda *args: None)
    monkeypatch.setattr(hw, "_release", lambda *args: None)
    monkeypatch.setattr(hw, "_exit_now", lambda code: (_ for _ in ()).throw(Exit(code)))

    plugin = SimpleNamespace(
        name="TestMidiFx",
        is_instrument=False,
        accepts_midi=True,
        no_output=capable,
        midi_out_capable=capable,
        show_editor=lambda close: None,
    )
    opts = {"probe": False, "capture": None, "hidden": False, "graph": False}
    with pytest.raises(Exit) as caught:
        hw._run_loaded_plugin(plugin, "MT", "VST3", "Chosen", 0.25, opts)
    assert caught.value.code == 0

    loaded = dict(events)[("loaded")]
    assert loaded["midi_out_capable"] is capable
    assert loaded["accepts_midi"] is True
    assert loaded["no_output"] is capable
    assert loaded["is_instrument"] is False
    assert loaded["format"] == "VST3"


def test_arpeggiator_no_audio_output_processes_silence_and_drains_midi(monkeypatch):
    sent = []
    done = threading.Event()
    calls = []
    events_emitted = []

    def fake_send_midi(port, data):
        sent.append(data)
        if len(sent) == 2:
            done.set()

    monkeypatch.setattr(midi_output, "send_midi", fake_send_midi)
    monkeypatch.setattr(midi_output, "close_outputs", lambda: None)
    monkeypatch.setattr(hw, "emit", lambda event, **fields: events_emitted.append((event, fields)))
    monkeypatch.setattr(hw, "_com_init", lambda: "com")
    monkeypatch.setattr(hw, "_com_done", lambda com: None)
    monkeypatch.setattr(hw, "_pro_audio_thread", lambda: "boost")
    monkeypatch.setattr(hw, "_normal_thread", lambda handle: None)
    monkeypatch.setattr(hw, "sounddevice_module", lambda asio=False: object())

    class ArpPlugin:
        name = "PureArp"
        is_instrument = False
        accepts_midi = True
        no_output = True
        midi_out_capable = True
        has_editor = True

        def __init__(self):
            self._out = []

        def __call__(self, data, rate, reset=False, midi=None):
            calls.append((data.shape, float(np.abs(data).max()), rate, list(midi or [])))
            if midi:
                self._out.extend([
                    {"type": "note_on", "offset": 0, "channel": 0, "midi": b"\x90\x40\x64"},
                    {"type": "note_off", "offset": 16, "channel": 0, "midi": b"\x80\x40\x00"},
                ])
            return np.zeros((2, data.shape[1]), dtype=np.float32)

        def take_midi_out(self):
            items, self._out = self._out, []
            return items

    plugin = ArpPlugin()
    player = hw.Player(plugin, None)
    player.midi_out.set_output(port="ArpOut")

    class FakeOut:
        latency = 0.002

        def __init__(self):
            self.writes = 0

        def start(self):
            pass

        def write(self, data):
            self.writes += 1
            if self.writes == 1:
                player.midi.push(b"\x90\x3c\x64")
            elif self.writes >= 2:
                player._gen += 1
            return False

        def close(self):
            pass

    monkeypatch.setattr(player, "_open_stream", lambda sd, audio, notes: (FakeOut(), 48000, 64, {"rate": 48000}))

    try:
        player.instrument({"driver": "wasapi", "samplerate": 48000, "blocksize": 64})
        assert done.wait(timeout=2.0)
    finally:
        player.midi_out.shutdown()
        player.midi.shutdown()

    assert len(calls) >= 2
    assert all(shape == (2, 64) and peak == 0.0 and rate == 48000 for shape, peak, rate, _ in calls)
    assert sent == [b"\x90\x40\x64", b"\x80\x40\x00"]

    # Also verify --probe drains take_midi_out() when no_output=True and is_instrument=False.
    probed_events = []
    monkeypatch.setattr(hw, "emit", lambda event, **fields: probed_events.append((event, fields)))
    plugin._out.append({"type": "note_on", "offset": 0, "channel": 0, "midi": b"\x90\x3c\x64"})
    hw._probe_plugin_sound(plugin, "VST3", "PureArp", 0.1, np)
    assert plugin.take_midi_out() == []
    assert [e for e, _ in probed_events] == ["probed"]
    assert probed_events[0][1]["ok"] is True


def test_plugin_without_take_midi_out_runs_safely():
    class LegacyPlugin:
        name = "Legacy"
        is_instrument = False
        accepts_midi = False

        def __call__(self, data, rate, reset=False):
            return data * 0.5

    player = hw.Player(LegacyPlugin(), None)
    assert player.midi_out_capable is False
    out = player._process(np.ones((2, 16), dtype=np.float32), 48000)
    np.testing.assert_allclose(out, np.full((2, 16), 0.5, dtype=np.float32))
    player.midi_out.shutdown()
