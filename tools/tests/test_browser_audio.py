import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import browser_audio as audio


def bare_router():
    router = audio._Router.__new__(audio._Router)
    router.active = None
    router.conns = set()
    router.route, router.tap, router.target = True, False, None
    router.writer = Mock()
    router.writer.is_closing.return_value = False
    router.writer.transport.get_write_buffer_size.return_value = 0
    router.forwarded_bytes = router.dropped_frames = router.gap_pending = 0
    router._gap_timer = None
    router._gap_logged_at = 0
    router._tasks = set()
    return router


def test_frame_takeover_validation_and_backpressure(monkeypatch):
    monkeypatch.setattr(audio.time, 'monotonic', lambda: 10)
    r = bare_router()
    a, b = audio._Conn(None, 48000), audio._Conn(None, 44100)
    r.conns = {a, b}
    loud = np.ones((2, 2), dtype=np.float32).tobytes()
    silence = bytes(len(loud))
    r.frame(a, b'bad')
    assert r.active is None
    r.frame(a, loud)
    assert r.active is a and r.forwarded_bytes == len(loud)
    r.frame(b, silence)
    assert r.active is a and r.forwarded_bytes == len(loud)
    r.writer.transport.get_write_buffer_size.return_value = audio.MAX_PENDING_BYTES + 1
    r.frame(b, loud)
    assert r.active is b and r.dropped_frames == 2
    assert r.forwarded_bytes == len(loud)
    r.writer.write.assert_called_once_with(loud)


def test_text_rejects_invalid_gaps_coalesces_and_resets():
    async def check():
        r, c = bare_router(), audio._Conn(None, 48000)
        for value in ('bad', '[]', '{"gaps":true}', '{"gaps":-1}', '{"gaps":1.5}'):
            r.text(c, value)
        assert c.gaps == r.gap_pending == 0
        r.text(c, '{"gaps":3}')
        timer = r._gap_timer
        r.text(c, '{"gaps":5}')
        r.text(c, '{"gaps":1}')
        r.text(c, '{"gaps":2}')
        assert c.gaps == 2 and r.gap_pending == 6 and r._gap_timer is timer
        timer.cancel()
    asyncio.run(check())


def test_text_media_transport_seeks_only_on_relocation(monkeypatch):
    now = [10.0]
    monkeypatch.setattr(audio.time, 'monotonic', lambda: now[0])
    transport = Mock()
    monkeypatch.setattr(audio.plugin_host, 'browser_transport', transport)
    r, c = bare_router(), audio._Conn(None, 48000)
    r.active = c
    r.text(c, '{"media":{"playing":true,"t":2,"rate":1}}')
    transport.assert_called_with(True, 2)
    now[0] = 11
    r.text(c, '{"media":{"playing":true,"t":3,"rate":1}}')
    transport.assert_called_with(True, None)
    r.text(c, '{"media":{"playing":true,"t":8,"rate":1}}')
    transport.assert_called_with(True, 8)
    r.text(c, '{"media":{"playing":false,"t":8}}')
    transport.assert_called_with(False, 8)
    r.active = None
    r.text(c, '{"media":{"playing":true,"t":20}}')
    assert transport.call_count == 4 and c.media['t'] == 20


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send_json(self, message):
        self.sent.append(message)


def test_roles_default_validate_and_change():
    r, c = bare_router(), audio._Conn(None, 48000)
    assert c.role == 'page'
    for bad in ('{"role":"boss"}', '{"role":1}', '{"role":null}'):
        r.text(c, bad)
    assert c.role == 'page'
    r.text(c, '{"role":"control"}')
    assert c.role == 'control'
    r.text(c, '{"role":"page"}')
    assert c.role == 'page'
    r.text(c, '{"role":"native"}')
    assert c.role == 'native'


def test_native_is_the_audio_source_and_control_never_sends_frames(monkeypatch):
    monkeypatch.setattr(audio.time, 'monotonic', lambda: 10)
    r = bare_router()
    native, control = audio._Conn(None, 48000), audio._Conn(None, 48000)
    r.text(native, '{"role":"native"}')
    r.text(control, '{"role":"control"}')
    r.conns = {native, control}
    loud = np.ones((2, 2), dtype=np.float32).tobytes()
    r.frame(control, loud)
    assert r.active is None and r.forwarded_bytes == 0
    r.frame(native, loud)
    assert r.active is native and r.forwarded_bytes == len(loud)


def test_control_media_drives_transport_when_native_is_active(monkeypatch):
    now = [10.0]
    monkeypatch.setattr(audio.time, 'monotonic', lambda: now[0])
    transport = Mock()
    monkeypatch.setattr(audio.plugin_host, 'browser_transport', transport)
    r = bare_router()
    native, control, other = audio._Conn(None, 48000), audio._Conn(None, 48000), audio._Conn(None, 48000)
    r.text(native, '{"role":"native"}')
    r.text(control, '{"role":"control"}')
    r.conns = {native, control, other}
    # no active source yet: the report is stored but not forwarded
    r.text(control, '{"media":{"playing":true,"t":2,"rate":1}}')
    transport.assert_not_called()
    assert control.media['t'] == 2
    r.active = native
    now[0] = 11
    r.text(control, '{"media":{"playing":true,"t":3,"rate":1}}')
    transport.assert_called_with(True, None)
    r.text(control, '{"media":{"playing":false,"t":3}}')
    transport.assert_called_with(False, 3)
    # the timeline's player is the control connection
    assert r.player() is control
    assert r.media_state()['has'] is True
    # a page-role connection that is not the active source is still not forwarded
    transport.reset_mock()
    r.text(other, '{"media":{"playing":true,"t":1}}')
    transport.assert_not_called()


def test_native_failure_is_broadcast_to_control_conns_and_cleared_on_reconnect():
    async def check():
        r = bare_router()
        native, ctl, late, page = (audio._Conn(FakeWS(), 48000) for _ in range(4))
        r.conns = {native, ctl, late, page}
        r.text(native, '{"role":"native"}')
        r.text(ctl, '{"role":"control"}')
        r.text(page, '{"native":"failed"}')  # only a native connection can report it
        assert not r.native_failed
        r.text(native, '{"native":"failed"}')
        assert r.native_failed and r.status()['native'] == {'connected': True, 'failed': True}
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert ctl.ws.sent == [{'native': 'failed'}] and page.ws.sent == [] and native.ws.sent == []
        assert r.message(ctl)['native'] == 'failed' and 'native' not in r.message(page)
        r.text(late, '{"role":"control"}')  # a control connection arriving afterwards is told too
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert late.ws.sent == [{'native': 'failed'}]
        r.text(native, '{"role":"native"}')  # reconnected healthy
        assert not r.native_failed and r.status()['native']['failed'] is False
    asyncio.run(check())


def test_status_native_disconnected_and_pause_skips_native():
    async def check():
        r = bare_router()
        native, page = audio._Conn(FakeWS(), 48000), audio._Conn(FakeWS(), 48000)
        r.conns = {native, page}
        assert r.status()['native'] == {'connected': False, 'failed': False}
        r.text(native, '{"role":"native"}')
        assert r.status()['native']['connected'] is True
        assert await r.pause_media() == 1
        assert page.ws.sent == [{'pause': True}] and native.ws.sent == []
    asyncio.run(check())


def test_activity_no_connections_is_inactive():
    r = bare_router()
    r.conns = set()
    assert r.activity() == {
        'active': False, 'route': True, 'frames_age_s': None,
        'media_playing': False, 'connections': 0,
    }


def test_activity_recent_routed_frames_and_stale_frames(monkeypatch):
    now = [10.0]
    monkeypatch.setattr(audio.time, 'monotonic', lambda: now[0])
    r = bare_router()
    c = audio._Conn(None, 48000)
    r.conns = {c}
    r.frame(c, np.ones((2, 2), dtype=np.float32).tobytes())
    assert r.activity()['active'] is True
    now[0] = 13.01
    assert r.activity()['active'] is False
    assert r.activity()['frames_age_s'] == 3.01


def test_activity_media_playing_without_frames_and_paused(monkeypatch):
    monkeypatch.setattr(audio.time, 'monotonic', lambda: 10.0)
    r = bare_router()
    c = audio._Conn(None, 48000)
    r.conns = {c}
    c.media = {'playing': True}
    assert r.activity()['active'] is True
    c.media = {'playing': False}
    assert r.activity()['active'] is False


# ---- VXA1 packets (docs/AUDIO_ENGINE_SPEC.md section 8) ----

def packet(seq, frame, frames=4, value=0.5, rate=48000, channels=2, magic=b'VXA1', pad=0):
    pcm = np.full(frames * channels, value, dtype=np.float32).tobytes()
    header = audio.struct.pack('<4sIQIHH', magic, seq, frame, rate, channels, frames)
    return header + pcm + bytes(pad)


def test_header_is_stripped_and_float32_forwarded(monkeypatch):
    monkeypatch.setattr(audio.time, 'monotonic', lambda: 10)
    r = bare_router()
    c = audio._Conn(None, 48000)
    r.conns = {c}
    r.frame(c, packet(0, 0, frames=4, value=0.5))
    assert r.active is c
    sent = r.writer.write.call_args[0][0]
    assert len(sent) == 4 * 8 and np.frombuffer(sent, dtype=np.float32).tolist() == [0.5] * 8
    assert r.forwarded_bytes == 32
    assert (c.packets, c.legacy_packets, c.seq_lost, c.reordered, c.frames_lost) == (1, 0, 0, 0, 0)
    assert c.header_rate == 48000


def test_header_loss_reorder_and_wrap_accounting(monkeypatch):
    monkeypatch.setattr(audio.time, 'monotonic', lambda: 10)
    r = bare_router()
    c = audio._Conn(None, 48000)
    r.conns = {c}
    r.frame(c, packet(10, 1000))
    r.frame(c, packet(11, 1004))
    assert (c.seq_lost, c.frames_lost) == (0, 0)
    r.frame(c, packet(14, 1016))  # packets 12 and 13 (8 frames) never arrived
    assert (c.seq_lost, c.frames_lost, c.packets) == (2, 8, 3)
    r.frame(c, packet(14, 1016))  # a repeat
    r.frame(c, packet(12, 1008))  # a late one: both are dropped, not played out of order
    assert (c.reordered, c.packets) == (2, 3)
    assert r.writer.write.call_count == 3
    r.frame(c, packet(15, 1020))
    assert (c.seq_lost, c.frames_lost, c.reordered) == (2, 8, 2)
    # a block the page dropped spent its seq number but not extra frames (frame jump only)
    r.frame(c, packet(17, 1024 + 4))
    assert c.seq_lost == 3 and c.frames_lost == 8 + 4
    # u32 seq wraps
    w = audio._Conn(None, 48000)
    r.frame(w, packet(2**32 - 1, 0))
    r.frame(w, packet(0, 4))
    assert (w.seq_lost, w.reordered, w.packets) == (0, 0, 2)
    r.frame(w, packet(2, 12))
    assert w.seq_lost == 1


def test_frame_counter_above_4_gib_and_silent_source_jump(monkeypatch):
    monkeypatch.setattr(audio.time, 'monotonic', lambda: 10)
    r = bare_router()
    c = audio._Conn(None, 44100)
    r.conns = {c}
    big = 5 * 2**32
    r.frame(c, packet(0, big))
    r.frame(c, packet(1, big + 4))
    assert (c.frames_lost, c.seq_lost) == (0, 0)
    r.frame(c, packet(2, big + 4096))  # the source paused: frames skipped, no packet lost
    assert (c.frames_lost, c.seq_lost) == (4096 - 8, 0)


def test_bad_headers_are_dropped_and_counted(monkeypatch):
    monkeypatch.setattr(audio.time, 'monotonic', lambda: 10)
    r = bare_router()
    c = audio._Conn(None, 48000)
    r.conns = {c}
    r.frame(c, packet(0, 0, channels=1))
    r.frame(c, packet(0, 0, pad=8))  # longer than frames says
    r.frame(c, packet(0, 0)[:-8])  # shorter
    r.frame(c, packet(0, 0, frames=0))
    assert c.bad_packets == 4 and c.packets == 0 and r.active is None and r.writer.write.call_count == 0
    # fewer than 24 bytes after the magic is not a header: bare float32 or noise, rejected by length
    r.frame(c, b'VXA1' + bytes(8))
    assert r.active is None


def test_legacy_headerless_frames_still_accepted(monkeypatch):
    monkeypatch.setattr(audio.time, 'monotonic', lambda: 10)
    r = bare_router()
    c = audio._Conn(None, 48000)
    r.conns = {c}
    loud = np.ones((4, 2), dtype=np.float32).tobytes()
    r.frame(c, loud)
    r.writer.write.assert_called_once_with(loud)
    assert (c.legacy_packets, c.packets, c.seq_lost) == (1, 0, 0)
    r.frame(c, packet(0, 0))
    assert (c.legacy_packets, c.packets) == (1, 1)


def test_loudness_check_is_strided_not_per_sample(monkeypatch):
    monkeypatch.setattr(audio.time, 'monotonic', lambda: 10)
    seen = []
    real_abs = np.abs
    monkeypatch.setattr(audio.np, 'abs', lambda a, *x, **k: (seen.append(len(a)), real_abs(a, *x, **k))[1])
    r = bare_router()
    c = audio._Conn(None, 48000)
    r.conns = {c}
    r.frame(c, packet(0, 0, frames=1024, value=0.0))
    assert seen == [2048 // audio.LOUD_STRIDE], 'only every 8th sample is examined on the event loop'
    assert r.active is c  # a silent first packet claims the idle route like any other frame
    r.frame(c, packet(1, 1024, frames=1024, value=0.25))
    assert c.last_loud == 10


def test_capture_report_validation_and_status_block():
    r = bare_router()
    a, b = audio._Conn(None, 48000), audio._Conn(None, 48000)
    r.conns = {a, b}
    assert r.status()['capture'] == {
        'mode': None, 'worker': False, 'bypass_csp': False, 'seq_lost': 0, 'reordered': 0,
        'frames_lost': 0, 'packets': 0, 'legacy_packets': 0, 'bad_packets': 0}
    for bad in ('{"capture":{"mode":"native"}}', '{"capture":{}}', '{"capture":[]}', '{"capture":"worklet"}'):
        r.text(a, bad)
    assert a.capture is None
    r.text(a, '{"capture":{"mode":"script","worker":"yes"}}')
    assert a.capture == {'mode': 'script', 'worker': False, 'bypass_csp': False}
    r.text(b, '{"capture":{"mode":"worklet","worker":true,"bypass_csp":true}}')
    r.active = b
    a.seq_lost, b.seq_lost, b.reordered, b.frames_lost, b.packets = 2, 3, 1, 40, 7
    cap = r.status()['capture']
    assert (cap['mode'], cap['worker'], cap['bypass_csp']) == ('worklet', True, True), 'the active connection speaks'
    assert (cap['seq_lost'], cap['reordered'], cap['frames_lost'], cap['packets']) == (5, 1, 40, 7)
    r.active = None
    r.conns = {a}
    assert r.status()['capture']['mode'] == 'script'
