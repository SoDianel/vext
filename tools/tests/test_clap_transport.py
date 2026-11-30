"""CLAP host transport (app/hosting/clap.py): the clap_event_transport_t layout, the fixed-point values,
play/stop flags, song position advancing only while playing, the bpm clamp, and set_transport from threads.

No real plugin is loaded: the ClapPlugin object is built with __new__ and only the transport state is set.

Run:  .venv-native\\Scripts\\python.exe -m pytest tools/tests/test_clap_transport.py -q
"""
import ctypes
import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.setdefault("VEXT_ROOT", tempfile.mkdtemp(prefix="vext-clap-transport-test-"))  # before app.config

import pytest

from app.hosting import clap, tempo_hint

RATE = 48000


def make_plugin(rate=RATE):
    """A ClapPlugin with only the transport state: no library, no plugin instance."""
    plugin = clap.ClapPlugin.__new__(clap.ClapPlugin)
    plugin.sample_rate = rate
    plugin._tempo = tempo_hint.DEFAULT_BPM
    plugin._transport_lock = threading.Lock()
    plugin._playing = False
    plugin._project_samples = 0
    plugin._cont_samples = 0
    plugin._transport_ev = clap.clap_event_transport()
    return plugin


def advance(plugin, seconds):
    """Runs the per-block calls the way ClapPlugin.__call__ does, in blocks of 512 frames."""
    total = int(seconds * plugin.sample_rate)
    block = 512
    while total > 0:
        n = min(block, total)
        plugin._sync_transport()
        plugin._advance_transport(n)
        total -= n


def test_struct_size_and_offsets_match_c_layout():
    # clap/events.h, 64-bit: header 16 bytes (4+4+2+2+4); then flags (4, padded to 8 for the int64 fields)
    # int64 song_pos_beats 24, song_pos_seconds 32, double tempo 40, tempo_inc 48, loop beats 56/64,
    # loop seconds 72/80, int64 bar_start 88, int32 bar_number 96, uint16 tsig_num 100, tsig_denom 102.
    expected = {
        "header": 0, "flags": 16, "song_pos_beats": 24, "song_pos_seconds": 32, "tempo": 40,
        "tempo_inc": 48, "loop_start_beats": 56, "loop_end_beats": 64, "loop_start_seconds": 72,
        "loop_end_seconds": 80, "bar_start": 88, "bar_number": 96, "tsig_num": 100, "tsig_denom": 102,
    }
    for name, offset in expected.items():
        assert getattr(clap.clap_event_transport, name).offset == offset, name
    # the header itself is 16 bytes and the whole struct is 104 bytes (aligned to 8)
    assert ctypes.sizeof(clap.clap_event_header) == 16
    assert ctypes.sizeof(clap.clap_event_transport) == 104
    # manual sum: header 16 + flags 4 + pad 4 + beats/seconds 16 + tempo pair 16 + loop 32 + bar_start 8
    # + bar_number 4 + tsig 2 + 2 = 104 (already a multiple of 8, so no tail padding)
    assert 16 + 4 + 4 + 16 + 16 + 32 + 8 + 4 + 2 + 2 == 104


def test_event_constants_match_clap_headers():
    assert clap.CLAP_EVENT_TRANSPORT == 9
    assert clap.CLAP_CORE_EVENT_SPACE_ID == 0
    assert clap.CLAP_TRANSPORT_HAS_TEMPO == 1 << 0
    assert clap.CLAP_TRANSPORT_HAS_BEATS_TIMELINE == 1 << 1
    assert clap.CLAP_TRANSPORT_HAS_SECONDS_TIMELINE == 1 << 2
    assert clap.CLAP_TRANSPORT_HAS_TIME_SIGNATURE == 1 << 3
    assert clap.CLAP_TRANSPORT_IS_PLAYING == 1 << 4


def test_fixed_point_is_value_times_2_31():
    plugin = make_plugin()
    plugin._tempo = 120.0
    plugin._project_samples = RATE * 2  # 2 seconds: 4 beats at 120 BPM
    plugin._sync_transport()
    ev = plugin._transport_ev
    assert ev.song_pos_seconds == 2 * (1 << 31)
    assert ev.song_pos_beats == 4 * (1 << 31)
    assert ev.bar_number == 1  # 4 beats = one 4/4 bar: bar 0 at position 0, bar 1 starts at beat 4
    assert ev.bar_start == 4 * (1 << 31)


def test_header_and_tempo_fields_are_filled():
    plugin = make_plugin()
    plugin._tempo = 133.5
    plugin._sync_transport()
    ev = plugin._transport_ev
    assert ev.header.size == ctypes.sizeof(clap.clap_event_transport)
    assert ev.header.type == clap.CLAP_EVENT_TRANSPORT
    assert ev.header.space_id == clap.CLAP_CORE_EVENT_SPACE_ID
    assert ev.tempo == 133.5
    assert (ev.tsig_num, ev.tsig_denom) == (4, 4)


def test_flags_when_stopped():
    plugin = make_plugin()
    plugin._sync_transport()
    flags = plugin._transport_ev.flags
    assert flags & clap.CLAP_TRANSPORT_IS_PLAYING == 0
    assert flags == (clap.CLAP_TRANSPORT_HAS_TEMPO | clap.CLAP_TRANSPORT_HAS_BEATS_TIMELINE
                     | clap.CLAP_TRANSPORT_HAS_SECONDS_TIMELINE | clap.CLAP_TRANSPORT_HAS_TIME_SIGNATURE)


def test_flags_when_playing():
    plugin = make_plugin()
    plugin.set_transport(playing=True)
    plugin._sync_transport()
    assert plugin._transport_ev.flags & clap.CLAP_TRANSPORT_IS_PLAYING
    plugin.set_transport(playing=False)
    plugin._sync_transport()
    assert plugin._transport_ev.flags & clap.CLAP_TRANSPORT_IS_PLAYING == 0


def test_position_advances_only_while_playing():
    plugin = make_plugin()
    advance(plugin, 1.0)  # stopped: the continuous count moves, the song position does not
    assert plugin._cont_samples == RATE
    assert plugin._project_samples == 0
    plugin.set_transport(playing=True)
    advance(plugin, 0.5)
    assert plugin._project_samples == RATE // 2
    assert plugin._cont_samples == RATE + RATE // 2
    plugin.set_transport(playing=False)
    advance(plugin, 1.0)
    assert plugin._project_samples == RATE // 2  # held while stopped
    assert plugin._cont_samples == RATE * 2 + RATE // 2


def test_set_transport_position_is_seconds():
    plugin = make_plugin()
    plugin.set_transport(position=3.25)
    assert plugin._project_samples == int(3.25 * RATE)
    plugin.set_transport(position=-1.0)
    assert plugin._project_samples == 0  # never negative


def test_bpm_is_clamped_through_tempo_hint():
    plugin = make_plugin()
    plugin.set_transport(bpm=10.0)
    assert plugin.tempo == tempo_hint.MIN_BPM
    plugin.set_transport(bpm=9999.0)
    assert plugin.tempo == tempo_hint.MAX_BPM
    plugin.set_transport(bpm=float("nan"))  # ignored, the tempo stays as it was
    assert plugin.tempo == tempo_hint.MAX_BPM
    plugin.set_transport(bpm=True)  # bool is not a tempo
    assert plugin.tempo == tempo_hint.MAX_BPM
    plugin.set_transport(bpm=90.0)
    assert plugin.tempo == 90.0


def test_default_tempo_is_100():
    plugin = make_plugin()
    plugin._tempo = tempo_hint.DEFAULT_BPM
    assert plugin.tempo == 100.0


def test_set_transport_thread_smoke():
    plugin = make_plugin()
    errors = []

    def writer(seed):
        try:
            for i in range(300):
                plugin.set_transport(bpm=60 + (i + seed) % 200, playing=(i % 2 == 0), position=i * 0.001)
        except Exception as exc:  # noqa: BLE001 - the test reports any failure
            errors.append(exc)

    def audio():
        try:
            for _ in range(300):
                plugin._sync_transport()
                plugin._advance_transport(256)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(s,)) for s in range(3)] + [threading.Thread(target=audio)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert not errors
    assert not any(t.is_alive() for t in threads)
    assert clap.tempo_hint.MIN_BPM <= plugin.tempo <= clap.tempo_hint.MAX_BPM
    assert plugin._cont_samples == 300 * 256


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
