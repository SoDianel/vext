"""Routes the in-app browser's audio to the open plugin.

The Playground's browser webview captures what its pages play and streams it
to WS /api/browser/audio?token=<token> as binary messages of interleaved
float32 stereo at `rate`. The server tells each connection whether to route:

  on connect:                    {"route": bool, "rate": n, "tap": bool}
  when route or tap changes      {"route": bool, "rate": n, "tap": bool}

route = a plugin is open and ready, and its source is the browser. While it's
false the page plays its own audio as usual; while it's true the page mutes
itself and the audio is only heard after the plugin (app/host_worker.py live
input, reached over a local TCP socket).

tap = somebody wants to see the sound (an Analyzer stream is connected or a
browser recording runs, tap_wanted()). The page then sends its frames even when
it isn't routed, and stays audible. Frames that aren't routed to a plugin go to
the in-process analysis ring (app/analysis_tap.py, mode 4) while tap is on; the
routed ones reach the same tap through the worker (mode 2).

Each frame and tab has its own connection. The one that most recently started
sending sound wins: a connection that has been silent (or is new) takes over as
soon as it sends sound, and the current one keeps the route while it plays.
Frames are forwarded whole; when the worker falls behind, whole frames are
dropped (it keeps its own short buffer), so the stream never misaligns.

Packets (docs/AUDIO_ENGINE_SPEC.md section 8): the page's capture sends each block as one binary message with
a 24-byte little-endian header followed by the interleaved float32 stereo it describes:

  'VXA1' (4 bytes) | u32 seq | u64 frame_counter | u32 rate | u16 channels | u16 frames | f32[frames*channels]

seq counts packets (a block the page dropped spends its number), frame_counter is the capture clock's frame
index of the packet's first frame. The router detects the magic, counts lost packets (seq jumps), reordered or
repeated ones (seq behind: dropped, they would play out of order) and frames skipped (frame_counter jumps:
lost blocks, but also a source that paused) per connection, strips the header and forwards the bare float32 to
the worker as before. A message without the magic (an older page, the native client) is bare float32 stereo
and is accepted as it always was.

The page also reports, as a text message, the capture blocks it lost (its callback was late, or its socket
was backed up; 1024 frames a block with the AudioWorklet, 4096 with the ScriptProcessor fallback):

  page -> server, text           {"gaps": n}   (the total on this connection; sent at most once a second while it grows)
  page -> server, text           {"capture": {"mode": "worklet"|"script", "worker": bool, "bypass_csp": bool}}

The count shows in the status (page_gaps), and the Log gets a warning at most
every 10 s when it grows. status()["capture"] says how the page captures and the packet accounting.

The page's player (the media element that played last in that frame) is the
Analyzer's timeline and its Play / Pause (GET / POST /api/browser/media,
POST /api/browser/media/loop):

  page -> server, text           {"media": {playing, t, d, rate, loop, title}}
                                 (on play / pause / seek, and 4 times a second while it plays)
  server -> page                 {"media": {"action": "play"|"pause"|"toggle"|"seek", "t": s}}
                                 {"loop": [a, b] | "all" | null}   (the page's script keeps the loop)

Commands go to the page whose player plays (else the one that reported last).
Anything else in a text message is ignored.

Roles (docs/NATIVE_BROWSER_CAPTURE_SPEC.md): a connection says what it is with a text message
{"role": "page" | "native" | "control"} (it may change later). "page" is the default: the page's own
script captures audio and reports media, as described above. "native" is VEXT's WASAPI process
loopback client (desktop/src-tauri/src/native_capture.rs): it is the audio source (frames, gaps, the
same route/tap messages) but has no player. "control" is the page's script when the native client
captures: it never sends frames, only {"media"} reports, which count as the active source's transport
while a native connection is the active one. When the native client reports {"native": "failed"} (its
capture broke and it unmuted the browser) the router tells the control connections the same, and their
script then captures by itself (it sends {"role": "page"}).
"""

import asyncio
import json
import logging
import math
import socket
import struct
import time

import numpy as np
from fastapi import APIRouter, HTTPException, WebSocket
from pydantic import BaseModel

from app import analysis_tap, db, plugin_host, security
from app.config import DB_PATH

router = APIRouter()
log = logging.getLogger(__name__)

LOUD = 1e-4  # a frame quieter than this counts as silence
LOUD_STRIDE = 8  # the loudness check looks at every 8th sample: sound lasts far longer than that
MAGIC = b"VXA1"
HEADER = struct.Struct("<4sIQIHH")  # magic, seq, frame_counter, rate, channels, frames
HEADER_SIZE = HEADER.size  # 24
SEQ_MOD = 1 << 32
TAKEOVER_S = 0.3  # silence that ends a connection's claim to the route
# ~1 s at 48 kHz stereo float32: a burst after the page stalled is delivered, not dropped
# (the worker's own buffer takes it from there). Beyond this, whole frames are dropped.
MAX_PENDING_BYTES = 384 * 1024
GAP_LOG_S = 10  # at most one "lost blocks" warning per this many seconds
ACTIVITY_FRAME_S = 3.0


class _Conn:
    def __init__(self, ws: WebSocket, rate: int):
        self.ws = ws
        self.rate = rate
        self.reported_rate = False
        self.last_loud = float("-inf")
        self.gaps = 0  # capture blocks the page reported lost (its own running total)
        self.media: dict | None = None  # its player: {playing, t, d, rate, loop, title} as last reported
        self.media_at = float("-inf")  # time.monotonic() of that report
        self.last_frame_at = float("-inf")  # time.monotonic() of the last valid audio frame
        self.role = "page"  # "page" (all-in-one script, the default) | "native" (WASAPI loopback source) | "control" (media only)
        self.capture: dict | None = None  # what the page reported: {mode, worker, bypass_csp}
        # Packet accounting (VXA1 header): exact, per connection.
        self.next_seq: int | None = None
        self.next_frame: int | None = None
        self.packets = 0
        self.legacy_packets = 0
        self.bad_packets = 0  # header present but inconsistent: dropped
        self.seq_lost = 0  # packets missing (seq jumped forward)
        self.reordered = 0  # packets behind the expected seq (repeated or late): dropped
        self.frames_lost = 0  # frames skipped according to frame_counter (lost blocks or a paused source)
        self.header_rate = 0


ROLES = ("page", "native", "control")


class _Router:
    """All of its state is only touched on the event loop's thread; other
    threads only call notify()."""

    native_failed = False  # the native client reported {"native": "failed"} (cleared when one reconnects)

    def __init__(self):
        self.loop: asyncio.AbstractEventLoop | None = None
        self.conns: set[_Conn] = set()
        self.active: _Conn | None = None
        self.route = False
        self.tap = False  # tap_wanted(): the pages send their frames even when not routed
        self.target: tuple | None = None  # (port, key, rate) of the worker's live input
        self.writer: asyncio.StreamWriter | None = None
        self._connecting = False
        self._retry_at = 0.0
        self.forwarded_bytes = 0
        self.dropped_frames = 0
        self.gap_pending = 0  # lost capture blocks reported since the last warning
        self._gap_logged_at = float("-inf")
        self._gap_timer: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task] = set()
        plugin_host.add_listener(self.notify)
        analysis_tap.add_listener(self.notify)

    def attach(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def notify(self) -> None:
        """Called from any thread when the plugin host's state changed."""
        loop = self.loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self.refresh)
            except RuntimeError:  # the loop is shutting down
                pass

    def refresh(self) -> None:
        from app import browser_direct, patcher_service
        engine = patcher_service.active_engine()
        direct_route = False
        if engine is not None:
            target = ((engine.live.port, engine.live.key, int(engine.player._live_rate))
                      if engine.source == 'browser' and engine.player._mode == 'live' else None)
            route = engine.source == 'browser'
        else:
            target = plugin_host.browser_target()
            if target is not None:
                route = True
            elif browser_direct.enabled():
                target = browser_direct.target()
                route = True
                direct_route = True
            else:
                route = False
        self._direct_route = direct_route
        if target != self.target:
            self._drop_writer()
            self.target = target
            if target:
                self._schedule_connect(target)
        tap = tap_wanted()
        if route != self.route or tap != self.tap:
            self.route, self.tap = route, tap
            if not tap:
                analysis_tap.browser.idle()
            for conn in self.conns:
                task = asyncio.create_task(self._tell(conn))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    def message(self, conn: _Conn) -> dict:
        if self.target and not getattr(conn, "reported_rate", False):
            conn.rate = self.target[2]
        message = {"route": self.route, "rate": conn.rate, "tap": self.tap}
        if self.native_failed and conn.role == "control":
            message["native"] = "failed"
        return message

    async def _tell(self, conn: _Conn) -> None:
        try:
            await conn.ws.send_json(self.message(conn))
        except Exception:  # noqa: BLE001 - the page went away
            pass

    def _drop_writer(self) -> None:
        if self.writer is not None:
            try:
                self.writer.close()
            except Exception:  # noqa: BLE001
                pass
            self.writer = None

    async def _connect(self, target: tuple) -> None:
        port, key, _rate = target
        try:
            _reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), timeout=3)
        except (OSError, asyncio.TimeoutError):
            return
        finally:
            self._connecting = False
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        writer.write(key.encode("ascii") + b"\n")
        if self.target != target or self.writer is not None:
            writer.close()
            return
        self.writer = writer
        pending = getattr(self, "_pending_frames", None)
        if pending:
            items = list(pending)
            pending.clear()
            for chunk in items:
                self._forward_frame(chunk)

    def _schedule_connect(self, target):
        if not self._connecting and time.monotonic() >= self._retry_at:
            self._connecting = True
            self._retry_at = time.monotonic() + 1
            task = asyncio.create_task(self._connect(target))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def pause_media(self) -> int:
        """Tells every page that has media connected to pause it; returns how many were told."""
        told = 0
        for conn in list(self.conns):
            if conn.role == "native":  # the audio source has no media
                continue
            try:
                await conn.ws.send_json({"pause": True})
                told += 1
            except Exception:  # noqa: BLE001 - the page went away
                pass
        return told

    def add(self, conn: _Conn) -> None:
        self.conns.add(conn)

    def remove(self, conn: _Conn) -> None:
        self.conns.discard(conn)
        if self.active is conn:
            self.active = None
            plugin_host.browser_transport(False, None)

    def _claim_frame(self, conn: _Conn, now: float, loud: bool, started: bool) -> bool:
        if conn is not self.active:
            active = self.active
            if active is None or active not in self.conns or started or (
                    loud and now - active.last_loud > TAKEOVER_S):
                self.active = conn
            else:
                return False
        return True

    def _forward_frame(self, data: bytes) -> None:
        writer = self.writer
        if writer is None or writer.is_closing():
            if self.target:
                self._drop_writer()
                self._schedule_connect(self.target)
            elif getattr(self, "_direct_route", False):
                pending = getattr(self, "_pending_frames", None)
                if pending is None:
                    from collections import deque
                    pending = self._pending_frames = deque(maxlen=16)
                pending.append(data)
            return
        if writer.transport.get_write_buffer_size() > MAX_PENDING_BYTES:
            self.dropped_frames += len(data) // 8
            return
        writer.write(data)
        self.forwarded_bytes += len(data)

    @staticmethod
    def _account(conn: _Conn, seq: int, frame: int, frames: int, rate: int) -> bool:
        """Counts what the header says was lost; False for a packet that is behind (it must not be played)."""
        if conn.next_seq is not None:
            behind = (conn.next_seq - seq) % SEQ_MOD
            if 0 < behind < SEQ_MOD // 2:
                conn.reordered += 1
                return False
            conn.seq_lost += (seq - conn.next_seq) % SEQ_MOD
            if conn.next_frame is not None and frame > conn.next_frame:
                conn.frames_lost += frame - conn.next_frame
        conn.next_seq = (seq + 1) % SEQ_MOD
        conn.next_frame = frame + frames
        conn.header_rate = rate
        conn.packets += 1
        return True

    def frame(self, conn: _Conn, data: bytes) -> None:
        if not data or conn.role == "control":
            return  # (a control connection never sends audio)
        if data[:4] == MAGIC and len(data) >= HEADER_SIZE:
            _, seq, frame, rate, channels, frames = HEADER.unpack_from(data)
            if channels != 2 or not frames or len(data) != HEADER_SIZE + frames * 8:
                conn.bad_packets += 1
                return
            if not self._account(conn, seq, frame, frames, rate):
                return
            data = data[HEADER_SIZE:]  # the worker gets bare float32, as it always did
        elif len(data) % 8:
            return  # not whole stereo float32 frames
        else:
            conn.legacy_packets += 1
        now = time.monotonic()
        conn.last_frame_at = now
        # A strided look is enough (and cheap on the event loop): any sound spans many samples.
        loud = float(np.abs(np.frombuffer(data, dtype=np.float32)[::LOUD_STRIDE]).max()) > LOUD
        started = loud and now - conn.last_loud > TAKEOVER_S  # silence (or nothing) -> sound
        if loud:
            conn.last_loud = now
        if not self._claim_frame(conn, now, loud, started):
            return
        direct = getattr(self, "_direct_route", False)
        if direct and loud:
            from app import browser_direct
            if self.target is None:
                browser_direct.wake(conn.rate)
            else:
                browser_direct.touch()
        if not self.route:
            if self.tap:  # no plugin takes it: the page plays it itself, the analysis tap sees it
                sound = np.frombuffer(data, dtype=np.float32).reshape(-1, 2).T
                analysis_tap.browser.ensure(conn.rate, analysis_tap.BROWSER, True)
                analysis_tap.browser.write(sound, sound)
            return
        if direct and self.tap:
            sound = np.frombuffer(data, dtype=np.float32).reshape(-1, 2).T
            analysis_tap.browser.ensure(conn.rate, analysis_tap.BROWSER, True)
            analysis_tap.browser.write(sound, sound)
        self._forward_frame(data)

    def _transport_report(self, conn: _Conn, media: dict) -> None:
        previous, previous_at = conn.media, conn.media_at
        self._media_report(conn, media)
        source = conn  # the connection whose audio this player's transport belongs to
        if conn.role == "control" and self.active is not None and self.active.role == "native"                 and self.active in self.conns:
            source = self.active
        if (self.active is source) and conn.media:
            expected = previous["t"] + (time.monotonic() - previous_at) * previous["rate"] if previous and previous["playing"] else (previous or {}).get("t", 0)
            relocated = not previous or previous["playing"] != conn.media["playing"] or abs(expected - conn.media["t"]) > 1
            plugin_host.browser_transport(conn.media["playing"], conn.media["t"] if relocated else None)
        if getattr(self, "_direct_route", False) and conn.media is not None:
            from app import browser_direct
            if conn.media.get("playing"):
                browser_direct.wake(source.rate, playing=True)
            else:
                browser_direct.touch(playing=False)

    def _report_gaps(self, conn: _Conn, gaps: int) -> None:
        new = gaps - conn.gaps
        conn.gaps = gaps
        if new > 0:
            self.gap_pending += new
            if self._gap_timer is None:
                wait = max(0.0, self._gap_logged_at + GAP_LOG_S - time.monotonic())
                self._gap_timer = asyncio.get_running_loop().call_later(wait, self._gaps_log)

    def text(self, conn: _Conn, text: str) -> None:
        """A text message from a page: {"gaps": n}, its lost capture blocks so far, or {"media": {...}}, its
        player's state. Anything else is ignored."""
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return
        if isinstance(data, dict) and isinstance(data.get("media"), dict):
            self._transport_report(conn, data["media"])
            return
        if isinstance(data, dict) and "role" in data:
            self._set_role(conn, data["role"])
            return
        if isinstance(data, dict) and isinstance(data.get("capture"), dict):
            self._set_capture(conn, data["capture"])
            return
        if isinstance(data, dict) and data.get("native") == "failed":
            self._native_failed(conn)
            return
        sr = data.get("sampleRate") if isinstance(data, dict) else None
        if isinstance(sr, (int, float)) and not isinstance(sr, bool) and 8000 <= int(sr) <= 192000:
            conn.rate = int(sr)
            conn.reported_rate = True
            if self.active is conn or self.active is None:
                plugin_host.set_browser_rate(conn.rate)
            return
        gaps = data.get("gaps") if isinstance(data, dict) else None
        if isinstance(gaps, bool) or not isinstance(gaps, int) or gaps < 0:
            return
        self._report_gaps(conn, gaps)

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send(self, conn: _Conn, message: dict) -> None:
        try:
            await conn.ws.send_json(message)
        except Exception:  # noqa: BLE001 - the page went away
            pass

    def _set_role(self, conn: _Conn, role) -> None:
        if role not in ROLES:
            return
        conn.role = role
        if role == "native":
            self.native_failed = False  # a native client (re)connected: healthy until it says otherwise
        elif role == "control" and self.native_failed:
            self._spawn(self._send(conn, {"native": "failed"}))

    @staticmethod
    def _set_capture(conn: _Conn, report: dict) -> None:
        mode = report.get("mode")
        if mode not in ("worklet", "script"):
            return
        conn.capture = {"mode": mode, "worker": report.get("worker") is True, "bypass_csp": report.get("bypass_csp") is True}

    def _native_failed(self, conn: _Conn) -> None:
        if conn.role != "native":
            return
        self.native_failed = True
        log.warning("Native browser capture failed: the browser's pages capture their own audio instead.")
        for other in list(self.conns):
            if other.role == "control":
                self._spawn(self._send(other, {"native": "failed"}))

    def _gaps_log(self) -> None:
        self._gap_timer = None
        if self.gap_pending:
            log.warning("The browser page lost %d audio blocks (it was too busy to capture them): "
                        "what you hear has gaps.", self.gap_pending)
            self.gap_pending = 0
            self._gap_logged_at = time.monotonic()

    # ---- the page's player (the Analyzer's timeline and transport) ----

    @staticmethod
    def _media_report(conn: _Conn, m: dict) -> None:
        def num(key):
            v = m.get(key)
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else 0.0

        loop = m.get("loop")
        if not (loop == "all" or (isinstance(loop, list) and len(loop) == 2
                                  and all(isinstance(v, (int, float)) for v in loop))):
            loop = None
        conn.media = {"playing": bool(m.get("playing")), "t": max(0.0, num("t")), "d": max(0.0, num("d")),
                      "rate": num("rate") or 1.0, "loop": loop, "title": str(m.get("title") or "")[:200]}
        conn.media_at = time.monotonic()

    def player(self) -> _Conn | None:
        """The page whose player the timeline shows: one that plays (the latest report), else the latest."""
        have = [c for c in self.conns if c.media is not None]
        if not have:
            return None
        playing = [c for c in have if c.media["playing"]]
        return max(playing or have, key=lambda c: c.media_at)

    def media_state(self) -> dict:
        """{has, playing, t (now: moved on since the report while playing), d, loop, title}."""
        conn = self.player()
        if conn is None:
            return {"has": False, "playing": False, "t": 0.0, "d": 0.0, "loop": None, "title": ""}
        m = dict(conn.media)
        if m["playing"]:
            m["t"] += (time.monotonic() - conn.media_at) * m["rate"]
            if m["d"]:
                m["t"] = min(m["t"], m["d"])
        m["t"] = round(m["t"], 3)
        return {"has": True, **{k: m[k] for k in ("playing", "t", "d", "loop", "title")}}

    async def media_command(self, message: dict) -> bool:
        """Sends {"media": {...}} or {"loop": ...} to the page of the timeline's player."""
        conn = self.player()
        if conn is None:
            return False
        try:
            await conn.ws.send_json(message)
            return True
        except Exception:  # noqa: BLE001 - the page went away
            return False

    def capture_status(self) -> dict:
        """How the page captures ({mode, worker, bypass_csp} of the active connection, else of any that
        reported) and the packets' exact accounting summed over the connections."""
        conns = list(self.conns)
        source = self.active if self.active in conns and self.active.capture else next(
            (c for c in conns if c.capture), None)
        report = source.capture if source is not None else {}
        return {
            "mode": report.get("mode"), "worker": report.get("worker", False), "bypass_csp": report.get("bypass_csp", False),
            "seq_lost": sum(c.seq_lost for c in conns), "reordered": sum(c.reordered for c in conns),
            "frames_lost": sum(c.frames_lost for c in conns), "packets": sum(c.packets for c in conns),
            "legacy_packets": sum(c.legacy_packets for c in conns), "bad_packets": sum(c.bad_packets for c in conns),
        }

    def status(self) -> dict:
        return {
            "connections": len(self.conns), "route": self.route, "tap": self.tap, "has_active": self.active is not None,
            "worker_connected": self.writer is not None and not self.writer.is_closing(),
            "forwarded_frames": self.forwarded_bytes // 8, "dropped_frames": self.dropped_frames,
            "page_gaps": sum(conn.gaps for conn in self.conns),
            "capture": self.capture_status(),
            "native": {"connected": any(conn.role == "native" for conn in self.conns), "failed": self.native_failed},
        }

    def activity(self) -> dict:
        """Cheap, fail-safe signal for the desktop idle-close decision."""
        now = time.monotonic()
        conns = list(self.conns)
        latest = max((c.last_frame_at for c in conns), default=float("-inf"))
        age = None if latest == float("-inf") else max(0.0, now - latest)
        recent_frames = latest != float("-inf") and now - latest <= ACTIVITY_FRAME_S
        media_playing = any(c.media is not None and c.media.get("playing") for c in conns)
        route_or_tap = self.route or self.tap
        return {
            "active": bool(media_playing or (route_or_tap and recent_frames)),
            "route": bool(self.route),
            "frames_age_s": age,
            "media_playing": bool(media_playing),
            "connections": len(conns),
        }


def active_rate() -> int | None:
    """The browser AudioContext's native sample rate, once a page has reported it."""
    active = _router.active
    if active is not None and getattr(active, "reported_rate", False):
        return active.rate
    for conn in list(_router.conns):
        if getattr(conn, "reported_rate", False):
            return conn.rate
    return None


def active_playing() -> bool | None:
    """Whether the page whose audio is routed reports it plays (None: no page has reported yet)."""
    active = _router.active
    media = getattr(active, "media", None) if active is not None else None
    return None if media is None else bool(media.get("playing"))


def tap_wanted() -> bool:
    """An Analyzer stream is connected or a browser recording runs."""
    return analysis_tap.wanted()


_router = _Router()


def attach(loop: asyncio.AbstractEventLoop) -> None:
    """Called once the server's event loop runs (startup)."""
    _router.attach(loop)
    loop.call_soon(_router.refresh)


def _setting_rate() -> int:
    with db.connect(DB_PATH) as conn:
        value = db.get_setting(conn, "audio_sample_rate", "48000")
    try:
        return int(value or 48000)
    except ValueError:
        return 48000


@router.websocket("/api/browser/audio")
async def browser_audio(ws: WebSocket, token: str = ""):
    if not security.token_ok(token):
        await ws.close(code=1008)  # before accept: the handshake is refused (HTTP 403)
        return
    await ws.accept()
    if _router.loop is None:
        attach(asyncio.get_running_loop())
    conn = _Conn(ws, await asyncio.to_thread(_setting_rate))
    _router.add(conn)
    try:
        _router.refresh()
        await ws.send_json(_router.message(conn))
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes"):
                _router.frame(conn, msg["bytes"])
            elif msg.get("text"):
                _router.text(conn, msg["text"])
            # A complete receive/write cycle can otherwise run repeatedly
            # without yielding when frames are already buffered.
            await asyncio.sleep(0)
    except Exception:  # noqa: BLE001 - a dropped connection ends the same way
        pass
    finally:
        _router.remove(conn)


@router.post("/api/browser/audio/pause")
async def browser_audio_pause():
    """Pauses what plays in the Playground's browser (a YouTube video, say): the page's capture script
    pauses every <video> / <audio> in its frame. Used when a recording of the browser ends and the Audio
    tab opens, so the page doesn't play on behind it."""
    return {"told": await _router.pause_media()}


class MediaBody(BaseModel):
    action: str  # play | pause | toggle | seek
    t: float | None = None  # seek: seconds


class MediaLoopBody(BaseModel):
    range: list[float] | str | None = None  # [start_s, end_s], "all", or None (no loop)


@router.get("/api/browser/media")
async def browser_media():
    """The browser's player (the media element that played last in a page of the Playground's browser):
    {has, playing, t, d, loop, title}. The Analyzer's timeline and its Play / Pause show it."""
    return _router.media_state()


@router.post("/api/browser/media")
async def browser_media_control(body: MediaBody):
    """Plays, pauses, toggles or seeks the browser's player. 409 when no page has one."""
    if body.action not in ("play", "pause", "toggle", "seek") or (body.action == "seek" and body.t is None):
        raise HTTPException(400, "action must be play, pause, toggle or seek (with t)")
    sent = {"action": body.action, **({"t": max(0.0, float(body.t))} if body.action == "seek" else {})}
    if not await _router.media_command({"media": sent}):
        raise HTTPException(409, "Nothing in the browser can be played: start a video or a song there first.")
    return _router.media_state()


@router.post("/api/browser/media/loop")
async def browser_media_loop(body: MediaLoopBody):
    """Loops the browser's player: [start_s, end_s], "all", or None. The page's script keeps the loop."""
    r = body.range
    if isinstance(r, list) and not (len(r) == 2 and 0 <= r[0] < r[1]):
        raise HTTPException(400, "range must be [start_s, end_s] with start < end, \"all\" or null")
    if isinstance(r, str) and r != "all":
        raise HTTPException(400, "range must be [start_s, end_s], \"all\" or null")
    if not await _router.media_command({"loop": r}):
        raise HTTPException(409, "Nothing in the browser can be played: start a video or a song there first.")
    return _router.media_state()


@router.get("/api/browser/audio/status")
async def browser_audio_status():  # async: reads the router on its own thread
    """Routing diagnostics: connections, whether audio is routed, frames forwarded/dropped."""
    return _router.status()


@router.get("/api/browser/activity")
async def browser_activity():
    """Whether browser audio is active enough that its hidden WebView must stay alive."""
    return _router.activity()
