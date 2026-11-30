"""Direct playback of the in-app browser's audio through VEXT's configured output device.

When no plugin (and no Patcher / Signal stream) owns the audio device, browser audio
still routes through VEXT's chosen Driver type, Output device, Sample rate, Buffer
length and Safe Mode via a lightweight headless worker (`--browser-direct`, using
the same Player._open_stream + live jitter engine as plugin workers).

Lifecycle:
- Inactive during unit tests or before the backend configures audio settings.
- Starts lazily on the first audible browser frame or `media.playing` report.
- Releases the hardware audio stream after `IDLE_CLOSE_S` of silence so ASIO /
  exclusive devices are free for other apps when nothing plays in the browser.
- Stops immediately before a plugin, Patcher, or Signal Live opens the audio device.
"""

from __future__ import annotations

import atexit
import itertools
import json
import os
import threading
import time

from app import logbuf, plugin_host

IDLE_CLOSE_S = 8.0
_FORCE_ENABLED = False  # unit tests can flip this with a mocked worker


class _DirectWorker:
    def __init__(self):
        self.proc, self.job = plugin_host._spawn_worker("--browser-direct", [])
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.ready = threading.Event()
        self.waiters: dict[int, dict] = {}
        self.ids = itertools.count(1)
        self.live_port: int | None = None
        self.live_key: str | None = None
        self.live_rate: int = 0
        self.live_on: bool = False
        self.audio_info: dict | None = None
        threading.Thread(target=self._read, daemon=True, name="browser-direct-events").start()
        if not self.ready.wait(10):
            self.close()
            raise RuntimeError("The browser audio worker did not start")

    def alive(self) -> bool:
        return self.proc.poll() is None

    def _read(self) -> None:
        try:
            for line in self.proc.stdout:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                kind = msg.get("event")
                notify = False
                with self.lock:
                    if kind == "loaded":
                        self.live_port = msg.get("live_port")
                        self.live_key = msg.get("live_key")
                        self.ready.set()
                    elif kind == "live_started":
                        self.live_on = True
                        self.live_rate = int(msg.get("rate") or self.live_rate or 48000)
                        self.audio_info = msg.get("audio") or {}
                        notify = True
                    elif kind in ("live_stopped", "closed"):
                        was_on = self.live_on
                        self.live_on = False
                        self.audio_info = None
                        notify = was_on
                    elif kind == "error":
                        self.live_on = False
                        self.audio_info = None
                        if msg.get("message"):
                            logbuf.add("audio:browser", str(msg["message"]), "warning")
                        notify = True
                    elif kind == "ack":
                        waiter = self.waiters.get(msg.get("id"))
                        if waiter:
                            waiter["error"] = msg.get("error")
                            waiter["done"].set()
                if notify:
                    plugin_host._changed()
        finally:
            with self.lock:
                was_on = self.live_on
                self.live_on = False
                self.audio_info = None
                for waiter in self.waiters.values():
                    waiter["error"] = "The browser audio worker closed"
                    waiter["done"].set()
            self.ready.set()
            if was_on:
                plugin_host._changed()

    def command(self, cmd: str, timeout: float = 10.0, **fields) -> None:
        if not self.alive():
            raise RuntimeError("The browser audio worker is not running")
        cid = next(self.ids)
        waiter = {"done": threading.Event(), "error": None}
        with self.lock:
            self.waiters[cid] = waiter
        try:
            with self.write_lock:
                self.proc.stdin.write(json.dumps({"cmd": cmd, "id": cid, **fields}) + "\n")
                self.proc.stdin.flush()
            if not waiter["done"].wait(timeout):
                raise RuntimeError("The browser audio worker timed out")
            if waiter["error"]:
                raise RuntimeError(str(waiter["error"]))
        finally:
            with self.lock:
                self.waiters.pop(cid, None)

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                self.command("quit", timeout=3.0)
                self.proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                plugin_host.kill_tree(self.proc)
        if self.job:
            self.job.close()


_lock = threading.RLock()
_worker: _DirectWorker | None = None
_starting = False
_wanted_rate = 48000
_last_active = 0.0
_media_playing = False
_idle_thread_started = False


def _other_owner_active() -> bool:
    """True when a plugin session, Patcher, or Signal Live owns audio playback."""
    from app import patcher_service, signal_live

    if patcher_service.active_engine() is not None:
        return True
    if signal_live._on:
        return True
    if plugin_host.browser_target() is not None:
        return True
    # Any open plugin session holding an audio stream (e.g. file playback on ASIO):
    for s in plugin_host._open_sessions():
        if s.snapshot().get("audio") is not None:
            return True
    return False


def enabled() -> bool:
    """True when VEXT's backend audio routing is configured and no plugin owns the route."""
    if not _FORCE_ENABLED:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return False
        if plugin_host._providers.get("audio") is None:
            return False
    return not _other_owner_active()


def target() -> tuple[int, str, int] | None:
    """(port, key, rate) while the direct browser stream is active."""
    if not enabled():
        return None
    with _lock:
        w = _worker
        if w is not None and w.alive() and w.live_on and w.live_port and w.live_key:
            return w.live_port, w.live_key, int(w.live_rate or _wanted_rate or 48000)
    return None


def touch(playing: bool | None = None) -> None:
    global _last_active, _media_playing
    with _lock:
        _last_active = time.monotonic()
        if playing is not None:
            _media_playing = bool(playing)


def _ensure_idle_watcher() -> None:
    global _idle_thread_started
    if _idle_thread_started:
        return
    _idle_thread_started = True

    def watch() -> None:
        while True:
            time.sleep(2.0)
            with _lock:
                w = _worker
                if w is None or not w.alive() or not w.live_on:
                    continue
                if _media_playing:
                    continue
                idle = time.monotonic() - _last_active
            if idle >= IDLE_CLOSE_S:
                stop_stream()

    threading.Thread(target=watch, daemon=True, name="browser-direct-idle").start()


def _effective_audio_settings() -> dict:
    audio = dict(plugin_host._audio_settings())
    # If an open plugin holds ASIO / WASAPI exclusive for another mode, fall back to shared WASAPI.
    if audio.get("driver") in ("asio", "wasapi_exclusive") and _other_owner_active():
        audio["driver"] = "wasapi"
    return audio


def wake(rate: int = 48000, playing: bool | None = None) -> None:
    """Starts the direct browser stream in the background if needed."""
    global _starting, _wanted_rate
    if not enabled():
        return
    rate = int(rate or 48000)
    touch(playing)
    _ensure_idle_watcher()
    with _lock:
        _wanted_rate = rate
        w = _worker
        if w is not None and w.alive() and w.live_on and w.live_rate == rate:
            return
        if _starting:
            return
        _starting = True

    def start() -> None:
        global _worker, _starting
        try:
            if not enabled():
                return
            with _lock:
                w = _worker
                if w is None or not w.alive():
                    if w is not None:
                        w.close()
                    w = _worker = _DirectWorker()
                target_rate = _wanted_rate
            if not enabled():
                stop_stream()
                return
            w.command("live", timeout=12.0, on=True, rate=target_rate, **_effective_audio_settings())
        except Exception as exc:  # noqa: BLE001
            logbuf.add("audio:browser", f"Couldn't open the audio device for the browser: {exc}", "warning")
        finally:
            with _lock:
                _starting = False
            plugin_host._changed()

    threading.Thread(target=start, daemon=True, name="browser-direct-start").start()


def set_rate(rate: int) -> None:
    """Updates the incoming browser sample rate if the direct stream is running."""
    global _wanted_rate
    rate = int(rate or 48000)
    with _lock:
        _wanted_rate = rate
        w = _worker
        if w is None or not w.alive() or not w.live_on or w.live_rate == rate:
            return
    wake(rate)


def reconfigure(audio: dict | None = None) -> None:
    """Applies changed Configuration > Audio settings immediately to the active browser stream."""
    with _lock:
        w = _worker
        if w is None or not w.alive() or not w.live_on:
            return
    try:
        settings = dict(audio) if audio is not None else _effective_audio_settings()
        w.command("reconfigure", timeout=12.0, **settings)
    except Exception as exc:  # noqa: BLE001
        logbuf.add("audio:browser", f"Could not reconfigure browser audio: {exc}", "warning")


def test_tone() -> dict | None:
    """Mixes Configuration > Audio's Test tone into the active browser stream."""
    with _lock:
        w = _worker
        if w is None or not w.alive() or not w.live_on:
            return None
        info = dict(w.audio_info) if w.audio_info else None
    if info is None:
        return None
    try:
        w.command("tone", timeout=5.0)
        return info
    except Exception:  # noqa: BLE001
        return None


def stop_stream() -> None:
    """Stops the hardware stream immediately (e.g. before a plugin opens ASIO), keeping the warm worker."""
    global _media_playing
    with _lock:
        _media_playing = False
        w = _worker
        if w is None or not w.alive() or not w.live_on:
            return
    try:
        w.command("live", timeout=5.0, on=False)
    except Exception:  # noqa: BLE001
        close()
    finally:
        plugin_host._changed()


def close() -> None:
    global _worker, _media_playing
    with _lock:
        _media_playing = False
        w, _worker = _worker, None
    if w is not None:
        w.close()
    plugin_host._changed()


atexit.register(close)
