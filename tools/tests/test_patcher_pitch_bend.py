import threading
from app.patcher_engine import Engine

def test_patcher_pitch_bend_bypass_centers_and_blocks_all_sources():
    engine = Engine.__new__(Engine)
    engine._midi_lock = threading.Lock()
    engine._events = [('keys', bytes([0xe2, 0, 127]), 1.0)]
    engine._block_pitchbend = False
    engine._graph = {'nodes': [{'kind': 'midi', 'device': 'keys'}, {'kind': 'midi', 'device': 'other'}]}
    engine.set_block_pitchbend(True)
    engine._on_midi(bytes([0xe2, 0, 100]), 2.0, 'keys')
    engine._on_midi(bytes([0x92, 60, 100]), 2.0, 'keys')
    assert len(engine._events) == 33
    assert all(data[1:] == bytes([0, 64]) for _, data, _ in engine._events[:-1])
    assert {device for device, _, _ in engine._events[:-1]} == {'keys', 'other'}
    assert engine._events[-1][1] == bytes([0x92, 60, 100])
    engine.set_block_pitchbend(False)
    engine._on_midi(bytes([0xe2, 0, 100]), 3.0, 'keys')
    assert engine._events[-1][1][0] == 0xe2
