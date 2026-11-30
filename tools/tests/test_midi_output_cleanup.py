from app.hosting import midi_output


def test_completed_command_does_not_reset_output(monkeypatch):
    class Api:
        reset_count = 0

        def midiOutOpen(self, handle, *args):
            return 0

        def midiOutPrepareHeader(self, handle, header, size):
            return 0

        def midiOutLongMsg(self, handle, header, size):
            header._obj.flags |= 1  # MHDR_DONE
            return 0

        def midiOutReset(self, handle):
            self.reset_count += 1
            return 0

        def midiOutUnprepareHeader(self, *args):
            return 0

        def midiOutClose(self, *args):
            return 0

    api = Api()
    monkeypatch.setattr(midi_output, '_outputs', lambda: [(0, 'VEXT')])
    monkeypatch.setattr(midi_output, '_api', lambda: api)
    midi_output.send_sysex('VEXT', b'\xf0\x7d\xf7')
    assert api.reset_count == 0


def test_timeout_resets_pending_buffer(monkeypatch):
    class Api:
        reset_count = 0

        def midiOutOpen(self, *args): return 0
        def midiOutPrepareHeader(self, *args): return 0
        def midiOutLongMsg(self, *args): return 0
        def midiOutUnprepareHeader(self, *args): return 0
        def midiOutClose(self, *args): return 0
        def midiOutReset(self, *args):
            self.reset_count += 1
            return 0

    import pytest
    api = Api()
    ticks = iter((0, 3))
    monkeypatch.setattr(midi_output, '_outputs', lambda: [(0, 'VEXT')])
    monkeypatch.setattr(midi_output, '_api', lambda: api)
    monkeypatch.setattr(midi_output.time, 'monotonic', lambda: next(ticks))
    with pytest.raises(OSError, match='timed out'):
        midi_output.send_sysex('VEXT', b'\xf0\x7d\xf7')
    assert api.reset_count == 1


def test_controller_stream_reuses_output_between_ping_and_load(monkeypatch):
    class Api:
        opened = closed = sent = reset = 0
        def midiOutOpen(self, *args): self.opened += 1; return 0
        def midiOutPrepareHeader(self, *args): return 0
        def midiOutLongMsg(self, handle, header, size): self.sent += 1; header._obj.flags |= 1; return 0
        def midiOutUnprepareHeader(self, *args): return 0
        def midiOutClose(self, *args): self.closed += 1; return 0
        def midiOutReset(self, *args): self.reset += 1; return 0
    api = Api()
    monkeypatch.setattr(midi_output, '_outputs', lambda: [(0, 'Fixture')])
    monkeypatch.setattr(midi_output, '_api', lambda: api)
    monkeypatch.setattr(midi_output, '_persistent_outputs', {})
    try:
        midi_output.stream_sysex('Fixture', [b'ping'], keep_open=True)
        midi_output.stream_sysex('Fixture', [b'load', b'tick', b'tick'], keep_open=True)
        assert (api.opened, api.closed, api.sent, api.reset) == (1, 0, 4, 0)
    finally:
        midi_output.close_outputs()
    assert api.closed == 1
