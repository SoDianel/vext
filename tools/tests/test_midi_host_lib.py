"""VEXT MIDI host binding: DLL search order, the HostShim contract used by Cable, and one real host run."""

import ctypes
import os
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

import pytest

from app import midi_protocol
from app.hosting import midi_host_lib as lib
from app.hosting import virtual_midi

ERR_ALREADY_RUNNING = lib.ERR_ALREADY_RUNNING
REQUEST = 'a' * 32


class FakeHost:
    """Implements the HostLibrary surface the shim uses, with scripted poll results."""

    def __init__(self, polls=(), start_error=None):
        self.polls = deque(polls)
        self.start_error = start_error
        self.auth_error = None
        self.send_errors = deque()
        self.sent, self.authorized, self.revoked, self.stopped = [], [], [], []
        self.handle = 7

    def start(self):
        if self.start_error is not None:
            raise self.start_error
        return self.handle

    def stop(self, handle):
        self.stopped.append(handle)

    def send(self, handle, data):
        if self.send_errors:
            raise self.send_errors.popleft()
        self.sent.append(bytes(data))

    def poll(self, handle, buffer, timeout_ms):
        item = self.polls.popleft() if self.polls else None
        if item is None:  # nothing queued: behave like a timed-out host poll
            time.sleep(min(timeout_ms, 20) / 1000)
            return 0
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(buffer)
        return item

    def authorize(self, handle, request_id):
        if self.auth_error is not None:
            raise self.auth_error
        self.authorized.append(request_id)

    def revoke(self, handle, request_id):
        self.revoked.append(request_id)
        return True

    def stats(self, handle):
        return {'sent': len(self.sent)}


def record(kind, payload):
    """A poll result: writes kind byte + payload into the caller's buffer, returns 1 + len."""
    def fill(buffer):
        data = bytes([kind]) + payload
        ctypes.memmove(buffer, data, len(data))
        return len(data)
    return fill


def get_data(shim, token, capacity=lib.POLL_BUFFER - 1):
    buffer = (ctypes.c_ubyte * capacity)()
    size = ctypes.c_uint32(lib.MAX_MESSAGE)
    ok = shim.virtualMIDIGetData(token, buffer, ctypes.byref(size))
    return ok, buffer, size.value


def request_sysex(request=REQUEST):
    return midi_protocol.command(request)


# -- shim contract ---------------------------------------------------------------------------

def test_getdata_copies_payload_without_kind_byte():
    payload = request_sysex()
    host = FakeHost(polls=[record(2, payload[:]) ])
    shim = lib.HostShim(host)
    token = shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13)
    try:
        ok, buffer, size = get_data(shim, token)
        assert ok and size == len(payload)
        assert bytes(buffer[:size]) == payload
    finally:
        shim.virtualMIDIClosePort(token)


def test_getdata_blocks_until_shutdown_then_returns_false():
    host = FakeHost()
    shim = lib.HostShim(host)
    token = shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13)
    result = {}

    def reader():
        result['ok'], _buf, _size = get_data(shim, token)
        result['done'] = time.monotonic()
        result['error'] = ctypes.get_last_error()  # last error is per thread: read it here

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    time.sleep(0.3)
    assert thread.is_alive(), 'GetData returned without a message or a shutdown'
    started = time.monotonic()
    assert shim.virtualMIDIShutdown(token)
    thread.join(2)
    assert not thread.is_alive()
    assert result['ok'] is False
    assert result['done'] - started < 1.0  # within a few 100 ms poll slices
    assert result['error'] == lib.ABORTED
    shim.virtualMIDIClosePort(token)


def test_zero_length_records_are_skipped_and_real_messages_arrive_in_order():
    short = b'\x90\x3c\x64'
    first = request_sysex('1' * 32)
    second = request_sysex('2' * 32)
    # Zero-length records (count == 1 and a RESET-style control record) sit between real messages.
    polls = [record(3, b''), record(1, short), 1, record(2, first), record(3, b''),
             record(3, b''), 1, record(2, second)]
    shim = lib.HostShim(FakeHost(polls=polls))
    token = shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13)
    try:
        received = []
        for _ in range(3):  # exactly the three real messages; the zero-length ones never surface
            ok, buffer, size = get_data(shim, token)
            assert ok and size > 0
            received.append(bytes(buffer[:size]))
        assert received == [short, first, second]
    finally:
        shim.virtualMIDIClosePort(token)


def test_only_zero_length_records_still_unblock_on_shutdown():
    shim = lib.HostShim(FakeHost(polls=[record(3, b'')] * 50))
    token = shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13)
    result = {}

    def reader():
        result['ok'], _buf, _size = get_data(shim, token)
        result['done'] = time.monotonic()

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    time.sleep(0.2)
    assert thread.is_alive(), 'a zero-length record was returned as a message'
    started = time.monotonic()
    assert shim.virtualMIDIShutdown(token)
    thread.join(2)
    assert not thread.is_alive() and result['ok'] is False
    assert result['done'] - started < 1.0
    shim.virtualMIDIClosePort(token)


def test_getdata_reports_oversize_payload_through_size():
    big = record(2, b'x' * 100)
    shim = lib.HostShim(FakeHost(polls=[big]))
    token = shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13)
    try:
        ok, _buffer, size = get_data(shim, token, capacity=10)
        assert ok is False and size == 100
        assert ctypes.get_last_error() == lib.code_for_host_error(lib.ERR_BUFFER_TOO_SMALL)
    finally:
        shim.virtualMIDIClosePort(token)


def test_only_the_fixed_port_name_is_accepted():
    shim = lib.HostShim(FakeHost())
    assert shim.virtualMIDICreatePortEx2('Other', None, 0, 65535, 13) is None
    assert ctypes.get_last_error() == lib.UNKNOWN_PORT
    assert shim.virtualMIDICreatePortEx2('vext', None, 0, 65535, 13) is None
    assert lib.host_error_text(ctypes.get_last_error()).startswith('unknown port')


def test_start_failure_maps_to_last_error_and_readable_cable_error(monkeypatch):
    host = FakeHost(start_error=lib.HostCodeError('Start', ERR_ALREADY_RUNNING))
    shim = lib.HostShim(host)
    assert shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13) is None
    code = ctypes.get_last_error()
    assert code == lib.code_for_host_error(ERR_ALREADY_RUNNING)
    text = virtual_midi.error('Create port')
    assert 'another VEXT MIDI host is already running' in text
    assert 'Windows error' not in text  # host codes never go through FormatError

    with pytest.raises(OSError, match='already running'):
        virtual_midi.Cable(shim, 'VEXT')


@pytest.mark.parametrize('host_code', sorted(lib.HOST_ERROR_TEXT))
def test_every_host_code_has_readable_text(host_code):
    code = lib.code_for_host_error(host_code)
    text = lib.host_error_text(code)
    assert text and text == lib.HOST_ERROR_TEXT[host_code]
    assert lib.host_error_text(0) is None and lib.host_error_text(5) is None


def test_second_open_in_same_shim_is_refused_and_close_stops_host_once():
    host = FakeHost()
    shim = lib.HostShim(host)
    token = shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13)
    assert token
    assert shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13) is None
    assert lib.host_error_text(ctypes.get_last_error()) == 'the VEXT port is already open in this process'
    shim.virtualMIDIClosePort(token)
    shim.virtualMIDIClosePort(token)  # a second close is a no-op
    assert host.stopped == [host.handle]
    assert not shim.virtualMIDIShutdown(token)


def test_send_retries_while_queue_full_then_succeeds(monkeypatch):
    monkeypatch.setattr(lib.time, 'sleep', lambda _s: None)
    host = FakeHost()
    host.send_errors.extend([lib.HostCodeError('Send', lib.ERR_FULL)] * 2)
    shim = lib.HostShim(host)
    token = shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13)
    payload = request_sysex()
    buffer = (ctypes.c_ubyte * len(payload)).from_buffer_copy(payload)
    assert shim.virtualMIDISendData(token, buffer, len(payload)) is True
    assert host.sent == [payload]
    shim.virtualMIDIClosePort(token)


def test_send_refusal_sets_last_error_and_gives_up_after_retries(monkeypatch):
    monkeypatch.setattr(lib.time, 'sleep', lambda _s: None)
    host = FakeHost()
    host.send_errors.extend([lib.HostCodeError('Send', lib.ERR_FULL)] * lib.SEND_RETRIES)
    shim = lib.HostShim(host)
    token = shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13)
    buffer = (ctypes.c_ubyte * 3).from_buffer_copy(b'\x90\x3c\x64')
    assert shim.virtualMIDISendData(token, buffer, 3) is False
    assert lib.host_error_text(ctypes.get_last_error()) == lib.HOST_ERROR_TEXT[lib.ERR_FULL]
    host.send_errors.append(lib.HostCodeError('Send', lib.ERR_INVALID))
    assert shim.virtualMIDISendData(token, buffer, 3) is False
    assert lib.host_error_text(ctypes.get_last_error()) == lib.HOST_ERROR_TEXT[lib.ERR_INVALID]
    shim.virtualMIDIClosePort(token)


def test_authorize_forwards_exact_id_and_rejects_malformed_ids_before_native_call():
    host = FakeHost()
    shim = lib.HostShim(host)
    token = shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13)
    shim.authorize(REQUEST)
    assert host.authorized == [REQUEST]
    assert shim.revoke(REQUEST) is True
    for bad in ('A' * 32, 'a' * 31, 'a' * 33, 'g' * 32, ''):
        with pytest.raises(ValueError):
            shim.authorize(bad)
    assert host.authorized == [REQUEST]
    shim.virtualMIDIClosePort(token)
    with pytest.raises(OSError, match='not running'):
        shim.authorize(REQUEST)
    assert shim.revoke(REQUEST) is False


def test_host_refusal_surfaces_as_oserror():
    host = FakeHost()
    host.auth_error = lib.HostCodeError('Authorize', lib.ERR_AUTH)
    shim = lib.HostShim(host)
    token = shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13)
    with pytest.raises(OSError, match='too many pending'):
        shim.authorize(REQUEST)
    shim.virtualMIDIClosePort(token)


def test_cable_authorize_and_revoke_are_forwarded_to_host_and_refusal_leaves_no_local_entry():
    host = FakeHost()
    shim = lib.HostShim(host)
    cable = virtual_midi.Cable(shim, 'VEXT')
    try:
        cable.authorize(REQUEST)
        assert host.authorized == [REQUEST] and REQUEST in cable.authorizations
        cable.revoke(REQUEST)
        assert host.revoked == [REQUEST] and REQUEST not in cable.authorizations

        host.auth_error = lib.HostCodeError('Authorize', lib.ERR_AUTH)
        with pytest.raises(OSError):
            cable.authorize('b' * 32)
        assert 'b' * 32 not in cable.authorizations
    finally:
        cable.close()


def test_cable_over_shim_relays_only_the_authorized_request_and_strips_kind():
    authorized = request_sysex(REQUEST)
    other = request_sysex('c' * 32)
    polls = [record(1, b'\x90\x3c\x64'), record(2, other), record(2, authorized), record(2, authorized)]
    host = FakeHost()
    shim = lib.HostShim(host)
    cable = virtual_midi.Cable(shim, 'VEXT')  # its reader starts now, so authorize before queueing
    try:
        cable.authorize(REQUEST)
        host.polls.extend(polls)
        deadline = time.monotonic() + 5
        while cable.received < 4 and time.monotonic() < deadline:
            time.sleep(.005)
        assert cable.received == 4
        assert host.sent == [authorized]
        assert cable.sent == 1 and cable.ignored == 3 and not cable.muted
    finally:
        cable.close()


# -- DLL search order -----------------------------------------------------------------------

@pytest.fixture
def search_root(tmp_path, monkeypatch):
    root = tmp_path / 'repo'
    (root / 'desktop' / 'vextmidi').mkdir(parents=True)
    exe_dir = tmp_path / 'frozen'
    exe_dir.mkdir()
    monkeypatch.setattr(lib, 'ROOT', root)
    monkeypatch.delenv(lib.ENV_DLL, raising=False)
    monkeypatch.setattr(sys, 'executable', str(exe_dir / 'VEXT.exe'))
    monkeypatch.setattr(sys, 'frozen', False, raising=False)
    return root, exe_dir


def make_dll(path, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'MZ fixture')
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_search_order_env_then_frozen_then_dev_then_newest_build(search_root, monkeypatch, tmp_path):
    root, exe_dir = search_root
    dev = root / 'desktop' / 'vextmidi'
    assert lib.find_dll() is None

    old = make_dll(dev / 'target-a1' / 'release' / lib.DLL_NAME, mtime=1_000_000)
    new = make_dll(dev / 'target-b2' / 'release' / lib.DLL_NAME, mtime=2_000_000)
    assert lib.find_dll() == new  # newest target-* build wins over older ones

    main = make_dll(dev / 'target' / 'release' / lib.DLL_NAME, mtime=500_000)
    assert lib.find_dll() == main  # target/release is checked before target-*

    internal = make_dll(exe_dir / '_internal' / lib.DLL_NAME)
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    assert lib.find_dll() == internal  # frozen: _internal before the dev tree

    beside = make_dll(exe_dir / lib.DLL_NAME)
    assert lib.find_dll() == beside  # frozen: beside the executable beats _internal

    env_dll = make_dll(tmp_path / 'override' / lib.DLL_NAME)
    monkeypatch.setenv(lib.ENV_DLL, str(env_dll))
    assert lib.find_dll() == env_dll  # the explicit override beats everything

    monkeypatch.setenv(lib.ENV_DLL, str(tmp_path / 'missing.dll'))
    assert lib.find_dll() == beside  # a missing override falls through to the search


def test_load_reports_missing_library_clearly(search_root):
    with pytest.raises(OSError, match='VEXT MIDI host library not found'):
        lib.load()


def test_native_raises_clear_oserror_when_dll_absent(search_root, monkeypatch):
    if os.name != 'nt':
        pytest.skip('Windows only')
    with pytest.raises(OSError, match='VEXT MIDI host library not found'):
        virtual_midi.native()


@pytest.mark.skipif(os.name != 'nt', reason='needs Windows system DLLs')
def test_non_host_dll_is_rejected_without_import_error(tmp_path):
    kernel32 = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'kernel32.dll'
    with pytest.raises(OSError, match='not a VEXT MIDI host library'):
        lib.HostLibrary(kernel32)


# -- real host (cdylib) ---------------------------------------------------------------------

def _build_host():
    """Builds the host into desktop/vextmidi/target-b2 (only when no DLL exists anywhere)."""
    dev = lib.ROOT / 'desktop' / 'vextmidi'
    env = dict(os.environ, CARGO_TARGET_DIR=str(dev / 'target-b2'))
    try:
        proc = subprocess.run(['cargo', 'build', '-p', 'vextmidi-host', '--release'], cwd=str(dev),
                              env=env, capture_output=True, timeout=900, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    built = dev / 'target-b2' / 'release' / lib.DLL_NAME
    return built if built.is_file() else None


@pytest.mark.skipif(os.name != 'nt', reason='the host library is a Windows DLL')
def test_real_host_start_authorize_stop_and_shutdown():
    path = lib.find_dll() or _build_host()
    if path is None:
        pytest.skip('vextmidi_host.dll not found and `cargo build -p vextmidi-host --release` failed')
    host = lib.HostLibrary(path)
    shim = lib.HostShim(host)
    token = shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13)
    if not token:
        code = ctypes.get_last_error()
        if code == lib.code_for_host_error(ERR_ALREADY_RUNNING):
            pytest.skip('another VEXT MIDI host is running on this machine (single-instance mutex)')
        pytest.fail(virtual_midi.error('Create port'))
    try:
        stats = shim.stats()
        assert set(stats) >= {'received', 'sent', 'unauthorized'}

        # A second host in the same process is refused by the host's single-instance mutex.
        second = lib.HostShim(host)
        assert second.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13) is None
        assert ctypes.get_last_error() == lib.code_for_host_error(ERR_ALREADY_RUNNING)

        shim.authorize(REQUEST)
        assert shim.revoke(REQUEST) is True
        assert shim.revoke(REQUEST) is False

        # Nothing is driving the port, so GetData waits in poll slices until shutdown.
        result = {}
        reader = threading.Thread(target=lambda: result.update(ok=get_data(shim, token)[0]), daemon=True)
        reader.start()
        time.sleep(0.3)
        assert reader.is_alive()
        assert shim.virtualMIDIShutdown(token)
        reader.join(3)
        assert not reader.is_alive() and result.get('ok') is False
    finally:
        shim.virtualMIDIClosePort(token)
    # After close the host is released and a new port can be created.
    again = shim.virtualMIDICreatePortEx2('VEXT', None, 0, 65535, 13)
    assert again
    shim.virtualMIDIClosePort(again)


def test_service_without_host_library_is_unavailable_with_next_step(search_root, monkeypatch):
    from app import virtual_midi_service as service
    from app.hosting import midi_driver_state

    if os.name != 'nt':
        pytest.skip('Windows only')
    monkeypatch.setattr(service, '_cable', None)
    monkeypatch.setattr(service, '_attempted', False)
    monkeypatch.setattr(service, '_state', 'stopped')
    monkeypatch.setattr(service, '_message', service.STOPPED_MESSAGE)
    monkeypatch.setattr(midi_driver_state, 'driver_state',
                        lambda timeout=3.0: {'state': 'not_installed', 'detail': ''})
    try:
        status = service.start()
        assert status['state'] == 'unavailable' and status['owned'] is False
        assert 'VEXT MIDI host library not found' in status['message']
        assert 'Configuration > MIDI' in status['message']
        assert 'Windows error' not in status['message']
        assert status['driver'] == {'state': 'not_installed', 'detail': ''}
    finally:
        service.stop()
