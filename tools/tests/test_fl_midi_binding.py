"""FL MIDI binding detection: pure rules, version selection, and connection messages. Never touches the real registry."""
import os
from pathlib import Path
import sys
import tempfile
import time

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-midi-binding-tests-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from app import fl_launch


def good_input(**changes):
    row = {'Port': 2, 'Type': -3, 'Enabled': 1, 'ScriptFolder': 'VEXT', 'ConnectionCounter': 4}
    row.update(changes)
    return row


def good_output(**changes):
    row = {'Port': 2}
    row.update(changes)
    return row


@pytest.mark.parametrize('input_row, output_row, state', [
    (None, good_output(), 'no_input'),
    (good_input(Enabled=0), good_output(), 'input_disabled'),
    (good_input(Enabled=None), good_output(), 'input_disabled'),
    (good_input(ScriptFolder='Other'), good_output(), 'wrong_controller'),
    (good_input(Type=0), good_output(), 'wrong_controller'),
    (good_input(Port=-1), good_output(), 'no_input_port'),
    (good_input(), None, 'no_output_port'),
    (good_input(), good_output(Port=-1), 'no_output_port'),
    (good_input(), good_output(Port=3), 'port_mismatch'),
    (good_input(), good_output(), 'ok'),
])
def test_evaluate_binding_every_state(input_row, output_row, state):
    result = fl_launch.evaluate_binding(input_row, output_row)
    assert result['state'] == state
    assert result['ok'] is (state == 'ok')
    assert (result['steps'] == []) is (state in ('ok', 'unknown'))
    assert result['fl_version'] is None


def test_evaluate_binding_reports_input_and_output_without_secrets():
    result = fl_launch.evaluate_binding(good_input(), good_output())
    assert result['input'] == {'port': 2, 'enabled': True, 'script_folder': 'VEXT', 'type': -3}
    assert result['output'] == {'port': 2}


def test_registry_text_values_are_parsed_like_the_real_fl_rows():
    # Shape of the live FL 26 rows: every value is REG_SZ text.
    row = {'Type': '-3', 'ScriptFolder': 'VEXT', 'IDString': '-', 'ConnectionCounter': '261', 'Port': '2', 'Enabled': '1'}
    result = fl_launch.evaluate_binding(row, {'Port': '2', 'Sync': '1', 'SendAllNotesOff': '1'})
    assert result['state'] == 'ok'
    assert result['input'] == {'port': 2, 'enabled': True, 'script_folder': 'VEXT', 'type': -3}
    assert fl_launch.evaluate_binding({**row, 'Port': '-1'}, {'Port': '2'})['state'] == 'no_input_port'
    assert fl_launch.evaluate_binding({**row, 'Port': 'abc'}, {'Port': '2'})['state'] == 'no_input_port'


def test_script_folder_match_is_case_insensitive():
    assert fl_launch.evaluate_binding(good_input(ScriptFolder='vext'), good_output())['state'] == 'ok'


def test_version_selection_prefers_highest_connection_counter(monkeypatch):
    versions = [
        {'name': 'FL Studio 25', 'last_write': 300, 'input': good_input(Port=5, ConnectionCounter=9), 'output': good_output(Port=5)},
        {'name': 'FL Studio 26', 'last_write': 200, 'input': good_input(Port=2, ConnectionCounter=1), 'output': good_output(Port=2)},
    ]
    monkeypatch.setattr(fl_launch, '_read_registry', lambda name: versions)
    result = fl_launch.fl_midi_binding()
    assert result['fl_version'] == 'FL Studio 25'
    assert result['state'] == 'ok' and result['input']['port'] == 5


def test_version_selection_falls_back_to_most_recent_write(monkeypatch):
    versions = [
        {'name': 'FL Studio 24', 'last_write': 100, 'input': good_input(Port=1, ConnectionCounter=None), 'output': good_output(Port=1)},
        {'name': 'FL Studio 26', 'last_write': 200, 'input': good_input(Port=2, ConnectionCounter=None), 'output': good_output(Port=3)},
    ]
    monkeypatch.setattr(fl_launch, '_read_registry', lambda name: versions)
    result = fl_launch.fl_midi_binding()
    assert result['fl_version'] == 'FL Studio 26'
    assert result['state'] == 'port_mismatch'


def test_version_without_input_row_is_used_only_when_no_version_has_one(monkeypatch):
    versions = [
        {'name': 'FL Studio 24', 'last_write': 100, 'input': good_input(), 'output': good_output()},
        {'name': 'FL Studio 26', 'last_write': 200, 'input': None, 'output': None},
    ]
    monkeypatch.setattr(fl_launch, '_read_registry', lambda name: versions)
    assert fl_launch.fl_midi_binding()['fl_version'] == 'FL Studio 24'
    monkeypatch.setattr(fl_launch, '_read_registry', lambda name: [versions[1]])
    result = fl_launch.fl_midi_binding()
    assert result['state'] == 'no_input' and result['fl_version'] == 'FL Studio 26'


@pytest.mark.parametrize('reader', [lambda name: None, lambda name: [], lambda name: (_ for _ in ()).throw(OSError('denied'))])
def test_unreadable_registry_is_unknown(monkeypatch, reader):
    monkeypatch.setattr(fl_launch, '_read_registry', reader)
    result = fl_launch.fl_midi_binding()
    assert result['state'] == 'unknown' and result['ok'] is False and result['steps'] == []


def _connection_fixture(monkeypatch, binding):
    now = time.time()
    monkeypatch.setattr(fl_launch.time, 'time', lambda: now)
    monkeypatch.setattr(fl_launch, '_log_started', now - 30)
    monkeypatch.setattr(fl_launch, 'setup_info', lambda conn: {'installed': True, 'update_available': False})
    monkeypatch.setattr(fl_launch, 'fl_running', lambda: True)
    monkeypatch.setattr(fl_launch, '_read_json', lambda path: {'secret': 'fixture'})
    monkeypatch.setattr(fl_launch, 'fl_midi_binding', lambda device_name='VEXT': binding)
    # A current-revision heartbeat that is too old: the generic "no heartbeat" branch is what the binding must override.
    monkeypatch.setattr(fl_launch, '_controller_events', lambda: [
        {'kind': 'heartbeat', 'time': now - 20, 'session': 'same', 'alive': True, 'revision': fl_launch.CONTROLLER_REVISION}])


def _binding(state):
    return {'ok': state == 'ok', 'state': state, 'fl_version': 'FL Studio 26', 'input': None, 'output': None,
            'steps': [] if state in ('ok', 'unknown') else list(fl_launch.FL_MIDI_STEPS)}


@pytest.mark.parametrize('state, expected', [
    ('no_input_port', 'set a Port number on the VEXT input'),
    ('port_mismatch', 'SAME Port number'),
    ('ok', 'no heartbeat received'),
])
def test_connection_message_uses_binding_state(monkeypatch, state, expected):
    _connection_fixture(monkeypatch, _binding(state))
    result = fl_launch.connection(None)
    assert result['connected'] is False
    assert expected in result['message']
    assert result['binding']['state'] == state
    assert 'steps' in result['binding']


def test_connection_message_is_unchanged_when_registry_unreadable(monkeypatch):
    _connection_fixture(monkeypatch, _binding('unknown'))
    result = fl_launch.connection(None)
    assert result['message'] == 'Reload the VEXT controller in FL Studio MIDI settings; no heartbeat received.'
    assert result['connected'] is False
    assert result['binding']['state'] == 'unknown'


def test_connection_message_for_binding_state_is_not_shown_when_controller_is_outdated(monkeypatch):
    _connection_fixture(monkeypatch, _binding('port_mismatch'))
    monkeypatch.setattr(fl_launch, 'setup_info', lambda conn: {'installed': True, 'update_available': True})
    assert 'Update the VEXT controller' in fl_launch.connection(None)['message']


def test_fl_midi_binding_never_raises_on_bad_registry_data(monkeypatch):
    def boom(name):
        raise RuntimeError('corrupt')
    monkeypatch.setattr(fl_launch, '_read_registry', boom)
    assert fl_launch.fl_midi_binding()['state'] == 'unknown'
