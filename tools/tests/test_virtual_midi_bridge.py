"""The managed cable forwards only one authorized VEXT command, never FL feedback."""

import ctypes
from ctypes import wintypes
import json
import queue
import time

import pytest

from app import midi_protocol, virtual_midi_service
from app.hosting import virtual_midi


class Driver:
    def __init__(self):
        self.incoming = queue.Queue()
        self.forwarded = []
        self.closed = False

    def virtualMIDICreatePortEx2(self, *_args):
        return 1

    def virtualMIDIGetData(self, _handle, buffer, size):
        message = self.incoming.get(timeout=5)
        if message is None:
            return 0
        ctypes.memmove(buffer, message, len(message))
        ctypes.cast(size, ctypes.POINTER(wintypes.DWORD)).contents.value = len(message)
        return 1

    def virtualMIDISendData(self, _handle, buffer, size):
        self.forwarded.append(bytes(buffer[:size]))
        return 1

    def virtualMIDIShutdown(self, _handle):
        self.incoming.put(None)
        return 1

    def virtualMIDIClosePort(self, _handle):
        self.closed = True


def wait_until(predicate):
    deadline = time.monotonic() + 5
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError('MIDI relay did not process the fixture messages')
        time.sleep(.005)


def test_only_authorized_command_is_forwarded_once_during_feedback_flood():
    driver = Driver()
    cable = virtual_midi.Cable(driver, 'Fixture')
    request = '1234567890abcdef1234567890abcdef'
    authorized = midi_protocol.command(request)
    try:
        cable.authorize(request)
        # FL can emit ordinary notes, clock, or unrelated SysEx on the same
        # output. None should return to FL or trip the accepted-message limiter.
        for _ in range(3000):
            driver.incoming.put(b'\x90\x3c\x64')
        for message in (b'\xf8', b'\xf0\x7dother\xf7',
                        midi_protocol.command('f' * 32), authorized, authorized):
            driver.incoming.put(message)
        wait_until(lambda: cable.received == 3005)
        assert driver.forwarded == [authorized]
        assert cable.sent == 1 and cable.ignored == 3004
        assert not cable.muted and cable.overflows == 0
    finally:
        cable.close()
    assert driver.closed


def test_revoked_and_expired_requests_are_not_forwarded(monkeypatch):
    driver = Driver()
    cable = virtual_midi.Cable(driver, 'Fixture')
    try:
        revoked, expired = 'a' * 32, 'b' * 32
        cable.authorize(revoked)
        cable.revoke(revoked)
        monkeypatch.setattr(virtual_midi, 'AUTHORIZATION_TTL', .01)
        cable.authorize(expired)
        time.sleep(.03)
        driver.incoming.put(midi_protocol.command(revoked))
        driver.incoming.put(midi_protocol.command(expired))
        wait_until(lambda: cable.received == 2)
        assert driver.forwarded == [] and cable.ignored == 2
    finally:
        cable.close()


def test_real_request_authorizes_once_and_failed_send_revokes(monkeypatch, tmp_path):
    from app import fl_launch
    from app.hosting import midi_output

    driver = Driver()
    cable = virtual_midi.Cable(driver, 'Fixture')
    monkeypatch.setattr(virtual_midi_service, '_cable', cable)
    monkeypatch.setattr(virtual_midi_service, '_state', 'active')
    monkeypatch.setattr(virtual_midi_service, '_attempted', True)
    monkeypatch.setattr(fl_launch, 'BRIDGE_DIR', tmp_path)
    monkeypatch.setattr(fl_launch, '_result', {'state': 'idle'})
    monkeypatch.setattr(fl_launch, 'setup_info', lambda _conn: {
        'installed': True, 'update_available': False, 'port': 'VEXT',
    })
    (tmp_path / 'config.json').write_text(json.dumps({'secret': 'fixture', 'directory': str(tmp_path)}))
    try:
        sent_requests = []
        def send(_port, messages, before_send=None, keep_open=False):
            message = next(iter(messages))
            if before_send: before_send(message)
            sent_requests.append(message)
            driver.incoming.put(message)
        monkeypatch.setattr(midi_output, 'stream_sysex', send)
        assert fl_launch.send(None)['state'] == 'pending'
        request = json.loads(sent_requests[-1][39:-1])
        message = sent_requests[-1]
        wait_until(lambda: cable.sent == 1)
        driver.incoming.put(message)  # Simulate FL returning the same command.
        wait_until(lambda: cable.received == 2)
        assert driver.forwarded == [message] and cable.ignored == 1

        # When the output rejects a send, the registered request cannot leak
        # through later if a device happens to emit those bytes.
        fl_launch._result = {'state': 'idle'}
        failed = []
        def fail(_port, messages, before_send=None, keep_open=False):
            payload = next(iter(messages))
            if before_send: before_send(payload)
            failed.append(payload)
            raise OSError('fixture output failure')
        monkeypatch.setattr(midi_output, 'stream_sysex', fail)
        assert fl_launch.send(None)['state'] == 'pending'  # local queue remains usable
        driver.incoming.put(failed[0])
        wait_until(lambda: cable.received == 3)
        assert driver.forwarded == [message] and cable.ignored == 2
        assert not virtual_midi_service.authorize_for_port('External cable', 'c' * 32)

        # A user-selected external cable must keep its existing direct output
        # path; VEXT does not own or filter that device.
        fl_launch._result = {'state': 'idle'}
        monkeypatch.setattr(fl_launch, 'setup_info', lambda _conn: {
            'installed': True, 'update_available': False, 'port': 'External cable',
        })
        sent = []
        monkeypatch.setattr(midi_output, 'stream_sysex', lambda port, messages, before_send=None, keep_open=False: sent.append((port, next(iter(messages)))))
        assert fl_launch.send(None)['state'] == 'pending'
        request = json.loads(sent_requests[-1][39:-1])
        assert sent[0][0] == 'External cable'
        assert json.loads(sent[0][1][39:-1])['command'] == 'ping'
        assert not cable.authorizations
    finally:
        cable.close()
