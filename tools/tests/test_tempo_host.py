"""Host tempo (docs/specs/spec_host_tempo.md, Parts 1-2): the tempo hint heuristics (app/hosting/tempo_hint.py),
the BPM clamp, the worker's transport routing with fake plugins and players (app/host_worker.py), and the
per-plugin tempo memory in app/plugin_host.py. No plugin DLL, no worker process, no device.

Runs with a temporary VEXT_ROOT (set before the app is imported; the suite must never touch the live database).

Run:  .venv-native\\Scripts\\python.exe -m pytest tools/tests/test_tempo_host.py -q
"""
import math
import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ["VEXT_ROOT"] = tempfile.mkdtemp(prefix="vext-tempo-test-")

import pytest

from app import host_worker
from app.hosting import tempo_hint, vst3_abi

# ---------- clamp ----------

@pytest.mark.parametrize("value, expected", [
    (100, 100.0), (100.0, 100.0), (5, 20.0), (-3, 20.0), (999, 300.0), (20, 20.0), (300, 300.0), (119.5, 119.5),
])
def test_clamp_bpm_clamps_numbers(value, expected):
    assert tempo_hint.clamp_bpm(value) == expected


@pytest.mark.parametrize("value", [None, True, False, "abc", "120", [120], {"bpm": 120}, float("nan"),
                                   float("inf"), float("-inf")])
def test_clamp_bpm_ignores_anything_not_a_finite_number(value):
    assert tempo_hint.clamp_bpm(value) is None


def test_clamp_bpm_result_is_always_in_range():
    for value in (-1e9, 0, 19.999, 300.001, 1e9):
        result = tempo_hint.clamp_bpm(value)
        assert result is not None and tempo_hint.MIN_BPM <= result <= tempo_hint.MAX_BPM
        assert math.isfinite(result)


# ---------- VST3 declared flags ----------

def test_vst3_need_flags_have_the_sdk_bit_values():
    assert vst3_abi.kNeedProjectTimeMusic == 1 << 2
    assert vst3_abi.kNeedBarPositionMusic == 1 << 3
    assert vst3_abi.kNeedCycleMusic == 1 << 4
    assert vst3_abi.kNeedSamplesToNextClock == 1 << 5
    assert vst3_abi.kNeedTempo == 1 << 6
    assert vst3_abi.kNeedTimeSignature == 1 << 7


@pytest.mark.parametrize("needs, names", [
    (1 << 6, ["kNeedTempo"]),
    (1 << 2, ["kNeedProjectTimeMusic"]),
    (1 << 3, ["kNeedBarPositionMusic"]),
    (1 << 4, ["kNeedCycleMusic"]),
    (1 << 5, ["kNeedSamplesToNextClock"]),
    (1 << 7, ["kNeedTimeSignature"]),
    ((1 << 6) | (1 << 7), ["kNeedTempo", "kNeedTimeSignature"]),
])
def test_declared_flags_name_the_requests(needs, names):
    hint = tempo_hint.from_context_needs(needs)
    assert hint["level"] == "declared"
    assert hint["reason"] == "Asks the host for " + ", ".join(names)


@pytest.mark.parametrize("needs", [0, 1 << 0, 1 << 1, 1 << 8, 1 << 9, 1 << 10])
def test_flags_without_a_tempo_field_declare_nothing(needs):
    # kNeedSystemTime, kNeedContinousTimeSamples, chord, frame rate, transport state: not tempo.
    assert tempo_hint.from_context_needs(needs) is None


def test_canDo_receiveVstTimeInfo_declares_and_no_canDo_does_not():
    hint = tempo_hint.from_can_do(True)
    assert hint["level"] == "declared" and "receiveVstTimeInfo" in hint["reason"]
    assert tempo_hint.from_can_do(False) is None


# ---------- name heuristic ----------

@pytest.mark.parametrize("name", [
    "Sync", "Tempo", "BPM", "bpm", "Beat", "Beats", "Bar", "Bars", "Host Sync", "Sync Rate", "Synced",
    "Note Value", "1/4", "1/16", "3/4", "4/4", "Rate (Division)", "Rate Div",
])
def test_name_heuristic_positives(name):
    hint = tempo_hint.from_names(["Cutoff", name])
    assert hint["level"] == "likely"
    assert hint["reason"].endswith(name)


@pytest.mark.parametrize("name", [
    "Cutoff", "Resonance", "Drive", "Mix", "Output Gain", "Attack", "Feedback", "Hostile", "Barrel",
    "Time", "Delay Time", "Rate", "Tempered Pitch", "", "   ",
])
def test_name_heuristic_negatives(name):
    assert tempo_hint.from_names([name])["level"] == "unknown"


def test_name_heuristic_reason_lists_at_most_three_matches():
    names = ["Sync A", "BPM", "Tempo", "Beat", "Bars", "Host"]
    hint = tempo_hint.from_names(names)
    assert hint["level"] == "likely"
    assert hint["reason"] == "Parameters that look tempo-related: Sync A, BPM, Tempo"


def test_name_heuristic_does_not_repeat_a_name():
    hint = tempo_hint.from_names(["Sync", "Sync", None])
    assert hint["reason"] == "Parameters that look tempo-related: Sync"


def test_no_names_is_unknown():
    assert tempo_hint.from_names([]) == {"level": "unknown", "reason": tempo_hint.UNKNOWN_REASON}


def test_unknown_never_means_no_tempo_need():
    # The contract: unknown is "not detectable", not "does not need BPM". The text says so in the reason.
    assert "tempo" in tempo_hint.UNKNOWN["reason"].lower()
    assert tempo_hint.UNKNOWN["level"] == "unknown"


# ---------- sanitize (what the snapshot shows) ----------

def test_sanitize_accepts_the_three_levels_and_rejects_the_rest():
    assert tempo_hint.sanitize({"level": "declared", "reason": "x"}) == {"level": "declared", "reason": "x"}
    assert tempo_hint.sanitize({"level": "likely", "reason": "y"})["level"] == "likely"
    assert tempo_hint.sanitize({"level": "bogus", "reason": "z"}) == tempo_hint.UNKNOWN
    assert tempo_hint.sanitize(None) == tempo_hint.UNKNOWN
    assert tempo_hint.sanitize("declared") == tempo_hint.UNKNOWN


def test_sanitize_caps_a_long_reason():
    hint = tempo_hint.sanitize({"level": "likely", "reason": "P" * 1000})
    assert len(hint["reason"]) == tempo_hint.MAX_REASON_CHARS
    assert hint["reason"].endswith("...")


# ---------- command routing (host_worker) with fakes ----------

class FakeTransport:
    """A plugin object with the set_transport signature the hosts have (bpm, playing, position)."""

    def __init__(self):
        self.calls = []

    def set_transport(self, bpm=None, playing=None, position=None):
        self.calls.append({"bpm": bpm, "playing": playing, "position": position})


class FakePlayer:
    def __init__(self, mode=None, paused=False):
        self._mode = mode
        self._paused = paused
        self._lock = threading.Lock()


def route(cmd, msg, player=None, plugin=None):
    plugin = plugin or FakeTransport()
    host_worker._plugin_transport_command(plugin, cmd, msg, player or FakePlayer())
    return plugin.calls


def test_transport_passes_a_clamped_bpm_through():
    assert route("transport", {"cmd": "transport", "bpm": 500}) == [{"bpm": 300.0, "playing": None, "position": None}]
    assert route("transport", {"cmd": "transport", "bpm": 12.5}) == [{"bpm": 20.0, "playing": None, "position": None}]


def test_transport_ignores_an_invalid_bpm():
    assert route("transport", {"cmd": "transport", "bpm": "fast"}) == []
    assert route("transport", {"cmd": "transport", "bpm": float("nan")}) == []
    assert route("transport", {"cmd": "transport"}) == []


def test_transport_keeps_playing_and_position_as_before():
    assert route("transport", {"cmd": "transport", "playing": True, "position": 3.5}) == [
        {"bpm": None, "playing": True, "position": 3.5}]
    assert route("transport", {"cmd": "transport", "playing": False, "bpm": 120}) == [
        {"bpm": 120.0, "playing": False, "position": None}]


@pytest.mark.parametrize("cmd, msg, expected", [
    ("play", {"cmd": "play", "start_s": 2.0}, {"bpm": None, "playing": True, "position": 2.0}),
    ("live", {"cmd": "live", "on": True}, {"bpm": None, "playing": True, "position": None}),
    ("signal", {"cmd": "signal", "on": True}, {"bpm": None, "playing": True, "position": None}),
    ("instrument", {"cmd": "instrument", "on": True}, {"bpm": None, "playing": True, "position": None}),
    ("resume", {"cmd": "resume"}, {"bpm": None, "playing": True, "position": None}),
    ("stop", {"cmd": "stop"}, {"bpm": None, "playing": False, "position": None}),
    ("pause", {"cmd": "pause"}, {"bpm": None, "playing": False, "position": None}),
    ("seek", {"cmd": "seek", "seconds": 7}, {"bpm": None, "playing": None, "position": 7}),
])
def test_playback_commands_drive_the_transport(cmd, msg, expected):
    assert route(cmd, msg, player=FakePlayer())[-1] == expected


def test_a_signal_off_with_no_signal_running_does_not_touch_the_transport():
    assert route("signal", {"cmd": "signal", "on": False}, player=FakePlayer(mode="file")) == []


def test_a_signal_off_while_the_signal_runs_stops_the_transport():
    calls = route("signal", {"cmd": "signal", "on": False}, player=FakePlayer(mode="signal"))
    assert calls == [{"bpm": None, "playing": False, "position": None}]


def test_a_late_idle_stop_does_not_stop_a_playback_started_since():
    # The file was switched or the browser went live: the stop for the old one arrives after the new start.
    assert route("transport", {"cmd": "transport", "playing": False, "idle": True},
                 player=FakePlayer(mode="file")) == []
    assert route("transport", {"cmd": "transport", "playing": False, "idle": True},
                 player=FakePlayer(mode="live")) == []


def test_an_idle_stop_applies_when_nothing_plays_or_when_paused():
    assert route("transport", {"cmd": "transport", "playing": False, "idle": True},
                 player=FakePlayer(mode=None)) == [{"bpm": None, "playing": False, "position": None}]
    assert route("transport", {"cmd": "transport", "playing": False, "idle": True},
                 player=FakePlayer(mode="file", paused=True)) == [{"bpm": None, "playing": False, "position": None}]


def test_an_idle_stop_keeps_a_bpm_change_that_rides_with_it():
    calls = route("transport", {"cmd": "transport", "playing": False, "idle": True, "bpm": 90},
                  player=FakePlayer(mode="live"))
    assert calls == [{"bpm": 90.0, "playing": None, "position": None}]


def test_restore_after_a_failed_start_reports_what_the_player_really_does():
    plugin = FakeTransport()
    host_worker._restore_transport(plugin, FakePlayer(mode="live"))
    host_worker._restore_transport(plugin, FakePlayer(mode=None))
    assert [c["playing"] for c in plugin.calls] == [True, False]


def test_a_plugin_without_set_transport_is_ignored():
    class Bare:
        pass
    host_worker._plugin_transport_command(Bare(), "transport", {"bpm": 120}, FakePlayer())
    host_worker._restore_transport(Bare(), FakePlayer())


# ---------- per-plugin tempo memory (plugin_host) ----------

class FakeSession:
    def __init__(self, open_now=True):
        self.calls = []
        self._open = open_now

    def alive(self):
        return True

    def set_tempo(self, bpm):
        self.calls.append(bpm)


@pytest.fixture()
def host(monkeypatch):
    from app import plugin_host
    monkeypatch.setattr(plugin_host, "_sessions", {})
    monkeypatch.setattr(plugin_host, "_tempo_memory", {})
    return plugin_host


def test_set_tempo_clamps_remembers_and_reaches_the_open_session(host):
    session = FakeSession()
    host._sessions[7] = session
    assert host.set_tempo(7, 1000) == 300.0
    assert session.calls == [300.0]
    assert host._tempo_memory[7] == 300.0


def test_set_tempo_without_a_session_is_remembered_for_the_next_open(host):
    assert host.set_tempo(9, 140) == 140.0
    closed = host.state(9)
    assert closed["tempo_bpm"] == 140.0
    assert closed["tempo_hint"] == tempo_hint.UNKNOWN


def test_set_tempo_refuses_a_non_number(host):
    with pytest.raises(host.HostError):
        host.set_tempo(3, "fast")
    with pytest.raises(host.HostError):
        host.set_tempo(3, float("nan"))
    assert 3 not in host._tempo_memory


def test_a_closed_plugin_reports_the_default_tempo_and_an_unknown_hint(host):
    closed = host.state(42)
    assert closed["tempo_bpm"] == tempo_hint.DEFAULT_BPM
    assert closed["tempo_hint"] == {"level": "unknown", "reason": tempo_hint.UNKNOWN_REASON}
