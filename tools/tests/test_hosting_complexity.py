"""Python-only host decisions: fake factories and uninitialized hosts, no plugin DLLs."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-host-decisions-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from app.hosting import clap, vst2, vst3


def test_clap_descriptors_skips_nulls_decodes_and_caps_features():
    desc = SimpleNamespace(id=None, name=b'bad\xff', vendor=None, version=b'1', features=[b'instrument', None])
    capped = SimpleNamespace(id=b'id', name=b'Name', vendor=b'Vendor', version=None, features=[b'x'] * 65)
    empty = SimpleNamespace(id=b'empty', name=b'', vendor=b'', version=b'', features=None)
    values = [None, SimpleNamespace(contents=desc), SimpleNamespace(contents=capped), SimpleNamespace(contents=empty)]
    library = object.__new__(clap._Library)
    library.factory_p = 'fake-pointer'
    library.factory = SimpleNamespace(get_plugin_count=lambda ptr: len(values),
                                      get_plugin_descriptor=lambda ptr, index: values[index])
    result = library.descriptors()
    assert result[0] == {'id': '', 'name': 'bad\ufffd', 'vendor': '', 'version': '1', 'features': ['instrument']}
    assert len(result[1]['features']) == 64 and result[1]['version'] == ''
    assert result[2]['features'] == []


@pytest.mark.parametrize('wanted, index', [(None, 0), ('SYNTH', 1), ('id-1', 0), ('Synth Pro', 1), ('Unknown', None)])
def test_clap_pick_name_then_id_then_prefix(wanted, index):
    entries = [{'name': 'Other', 'id': 'id-1'}, {'name': 'Synth', 'id': 'id-2'}]
    result = clap._pick(entries, wanted)
    assert result is (entries[index] if index is not None else None)
    assert clap._pick(entries[:1], None) is entries[0]


def test_vst2_standard_transport_and_main_thread_rule():
    plugin = object.__new__(vst2.Vst2Plugin)
    plugin.sample_rate = 48000
    plugin._time = vst2.VstTimeInfo(tempo=120)
    dispatched = []
    plugin.main = SimpleNamespace(call=lambda fn: dispatched.append('main') or fn())
    plugin.set_transport(position=-1)
    assert dispatched == [] and plugin._time.samplePos == 0
    plugin.set_transport(bpm=90, playing=True, position=2)
    assert dispatched == ['main'] and plugin._time.samplePos == 96000
    assert plugin._time.flags & vst2.kVstTransportPlaying and plugin._time.tempo == 90
    assert plugin._time.ppqPos == 3
    plugin.set_transport(playing=False)
    assert not plugin._time.flags & vst2.kVstTransportPlaying
    plugin.set_transport(position=1)
    assert plugin._time.samplePos == 48000 and dispatched == ['main', 'main']


def test_vst3_midi_chunk_boundaries_note_types_and_controllers():
    plugin = object.__new__(vst3.Vst3Plugin)
    events, mapped = [], []
    plugin._events = SimpleNamespace(add=events.append)
    plugin._map_controller = lambda *args: mapped.append(args)
    plugin._midi_events([(9, b'\x90\x3c\x7f'), (10, b'\x92\x3c\x7f'),
        (11, b'\x92\x3d\x00'), (12, b'\x82\x3e\x40'), (13, b'\xa2\x3f\x20'),
        (14, b'\xb2\x01\x7f'), (15, b'\xd2\x60'), (16, b'\xe2\x00\x40'),
        (17, b'\xf8'), (18, b''), (19, b'\x80'), (20, b'\x90\x40\x01')], 10, 10)
    assert [e.sampleOffset for e in events] == [0, 1, 2, 3, 9]
    assert [e.type for e in events] == [vst3.kNoteOnEvent, vst3.kNoteOffEvent, vst3.kNoteOffEvent,
                                      vst3.kPolyPressureEvent, vst3.kNoteOffEvent]
    assert events[0].u.noteOn.channel == 2 and events[0].u.noteOn.velocity == 1
    assert events[1].u.noteOff.pitch == 61 and events[1].u.noteOff.velocity == 0
    assert events[2].u.noteOff.velocity == pytest.approx(64 / 127)
    assert events[3].u.polyPressure.pressure == pytest.approx(32 / 127)
    assert events[-1].u.noteOff.pitch == 0
    assert mapped == [(0xB0, 2, 1, 127, 4), (0xD0, 2, 96, 0, 5), (0xE0, 2, 0, 64, 6)]
