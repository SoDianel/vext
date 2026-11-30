"""Opt-in Windows driver check using only a uniquely named temporary port."""

import ctypes
from ctypes import wintypes
import os
import threading
import time

import pytest

from app import midi_protocol
from app.hosting import midi, midi_output, virtual_midi


@pytest.mark.skipif(os.name != 'nt' or os.environ.get('VEXT_TEST_VIRTUAL_MIDI') != '1',
                    reason='requires explicit opt-in, the installed VEXT MIDI driver and vextmidi_host.dll')
def test_real_port_forwards_only_one_authorized_command():
    # The VEXT MIDI port has a fixed name, so this uses the real port rather than a temporary one.
    name = 'VEXT'
    cable = virtual_midi.Cable(virtual_midi.native(), name)
    winmm = ctypes.WinDLL('winmm')
    handle = wintypes.HANDLE()
    header = midi_output.Header()
    data = ctypes.create_string_buffer(256)
    header.data = ctypes.cast(data, ctypes.c_void_p)
    header.length = len(data)
    seen = []
    got_message = threading.Event()
    prepared = opened = False
    callback_type = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, wintypes.UINT,
                                      ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t)

    @callback_type
    def callback(_handle, kind, _instance, param, _time):
        if kind == 0x3C4 and param:  # MIM_LONGDATA
            received = ctypes.cast(param, ctypes.POINTER(midi_output.Header)).contents
            if received.recorded:
                seen.append(ctypes.string_at(received.data, received.recorded))
                got_message.set()

    winmm.midiInOpen.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.UINT, ctypes.c_size_t,
                                 ctypes.c_size_t, wintypes.DWORD]
    winmm.midiInPrepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(midi_output.Header), wintypes.UINT]
    winmm.midiInAddBuffer.argtypes = [wintypes.HANDLE, ctypes.POINTER(midi_output.Header), wintypes.UINT]
    winmm.midiInStart.argtypes = [wintypes.HANDLE]
    winmm.midiInStop.argtypes = [wintypes.HANDLE]
    winmm.midiInReset.argtypes = [wintypes.HANDLE]
    winmm.midiInUnprepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(midi_output.Header), wintypes.UINT]
    winmm.midiInClose.argtypes = [wintypes.HANDLE]

    try:
        deadline = time.monotonic() + 5
        while True:
            inputs = [item for item in midi.list_inputs() if item['name'] == name]
            outputs = [item for item in midi_output.list_outputs() if item == name]
            if len(inputs) == len(outputs) == 1:
                break
            assert time.monotonic() < deadline, 'Temporary MIDI endpoints did not appear'
            time.sleep(.05)
        assert winmm.midiInOpen(ctypes.byref(handle), inputs[0]['index'],
                                ctypes.cast(callback, ctypes.c_void_p).value, 0, 0x30000) == 0
        opened = True
        assert winmm.midiInPrepareHeader(handle, ctypes.byref(header), ctypes.sizeof(header)) == 0
        prepared = True
        assert winmm.midiInAddBuffer(handle, ctypes.byref(header), ctypes.sizeof(header)) == 0
        assert winmm.midiInStart(handle) == 0
        payload = midi_protocol.command('a' * 32)
        midi_output.send_sysex(name, payload)  # not authorized
        deadline = time.monotonic() + 5
        while cable.ignored < 1 and time.monotonic() < deadline:
            time.sleep(.01)
        assert cable.ignored >= 1 and cable.sent == 0
        cable.authorize('a' * 32)
        midi_output.send_sysex(name, payload)  # accepted once
        assert got_message.wait(5), 'Authorized VEXT SysEx did not reach the input endpoint'
        midi_output.send_sysex(name, payload)  # echo/replay
        deadline = time.monotonic() + 5
        while cable.received < 3 and time.monotonic() < deadline:
            time.sleep(.01)
        assert seen == [payload]
        assert cable.sent == 1 and cable.ignored >= 2 and not cable.muted
    finally:
        if opened:
            winmm.midiInStop(handle)
            winmm.midiInReset(handle)
            if prepared:
                winmm.midiInUnprepareHeader(handle, ctypes.byref(header), ctypes.sizeof(header))
            winmm.midiInClose(handle)
        cable.close()
