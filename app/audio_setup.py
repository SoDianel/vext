"""Configuration > Audio: what the audio settings can be set to (driver
types, devices, the sample rates a device opens at) and the Test button.

ASIO, and every Test, run in a short-lived process of their own
(`python -m app.audio_setup ...`, or the sidecar's `--audio-tool ...`):
PortAudio's ASIO build loads every installed ASIO driver while it starts, and
drivers are native vendor code, so neither runs inside the backend. The other
driver types are listed in-process (milliseconds).

  python -m app.audio_setup list [--asio]        devices (+ the rates each opens at)
  python -m app.audio_setup test '<audio json>'  plays the test tone like the worker would
  python -m app.audio_setup panel '<audio json>' shows the ASIO driver's own control panel

Each prints one JSON object. The test opens its stream with the host worker's
own code (host_worker.Player._open_stream), so it reports the same fallbacks
(rate refused, exclusive mode refused, device gone) the Playground would use.
panel shows the driver's native control panel (PortAudio's PaAsio_ShowControlPanel;
see host_worker.asio_control_panel) and reports the buffer size it left active.
"""

import json
import os
import subprocess
import sys
import threading
import time

from app import host_worker

ASIO_CACHE_S = 60  # an ASIO listing costs seconds: reused this long unless refreshed
_lock = host_worker.PORTAUDIO_LOCK  # the in-process PortAudio restarts (shared with plugin_host)
_asio_lock = threading.Lock()  # one ASIO listing process at a time
_asio_cache: dict = {"at": 0.0, "data": None}


def tool_command(args: list[str]) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--audio-tool", *args]
    return [sys.executable, "-m", "app.audio_setup", *args]


def _run_tool(args: list[str], timeout: float = 40) -> dict:
    try:
        proc = subprocess.run(tool_command(args), capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"the audio check didn't answer in {int(timeout)} s"}
    except OSError as e:
        return {"ok": False, "error": f"the audio check couldn't start ({e})"}
    for line in reversed((proc.stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                break
    return {"ok": False, "error": f"the audio check failed (exit code {proc.returncode})"}


# ---------- what the settings can be ----------

def drivers() -> list[dict]:
    """The driver types, with ASIO only usable when an ASIO driver is installed."""
    asio = host_worker.asio_driver_names()
    out = []
    for driver_id, label in host_worker.DRIVER_LABELS.items():
        entry = {"id": driver_id, "label": label, "available": True}
        if driver_id == "asio":
            entry.update(available=bool(asio), drivers=asio)
        out.append(entry)
    return out


def _public(d: dict) -> dict:
    keys = ("id", "name", "hostapi", "default", "api_default", "channels", "default_samplerate", "low_latency_ms",
            "rates")
    return {k: d[k] for k in keys if k in d}


def _local_listing() -> tuple:
    """(sd, outputs) of the in-process PortAudio (no ASIO), restarted so
    devices plugged in since show up."""
    sd = host_worker.sounddevice_module(asio=False)
    try:
        sd._terminate()
        sd._initialize()
    except Exception:  # noqa: BLE001 - a stale list beats no list
        pass
    return sd, host_worker.output_devices(sd)


def _asio_listing(refresh: bool) -> dict:
    with _asio_lock:
        now = time.monotonic()
        if refresh or _asio_cache["data"] is None or now - _asio_cache["at"] > ASIO_CACHE_S:
            data = _run_tool(["list", "--asio"])
            _asio_cache.update(at=now, data=data)
        return _asio_cache["data"]


def _pick(devices: list[dict], wanted: str, api: str) -> dict | None:
    mine = [d for d in devices if d["hostapi"] == api]
    if wanted:
        found = (next((d for d in mine if d["id"] == wanted), None)
                 or next((d for d in mine if d["name"] == wanted.rsplit(", ", 1)[0]), None))
        if found:
            return found
    return next((d for d in mine if d.get("api_default")), None) or (mine[0] if mine else None)


def _describe_asio(device: str, api: str, refresh: bool, out: dict) -> tuple[list[dict], dict | None] | None:
    if not host_worker.asio_driver_names():
        out["error"] = "No ASIO driver is installed."
        return None
    data = _asio_listing(refresh)
    if not data.get("ok", True) or "outputs" not in data:
        out["error"] = data.get("error") or "Couldn't list the ASIO drivers."
        return None
    outputs = [d for d in data["outputs"] if d["hostapi"] == api]
    chosen = _pick(outputs, device, api)
    if chosen and chosen.get("rates"):
        out["rates"] = chosen["rates"]
    return outputs, chosen


def describe(driver: str, device: str = "", refresh: bool = False) -> dict:
    """Everything Configuration > Audio shows for a driver type: its output
    devices, the one the setting resolves to, and the sample rates it opens
    at ({rates, native}; see host_worker.supported_rates)."""
    if driver not in host_worker.DRIVERS:
        driver = "wasapi"
    api = host_worker.DRIVERS[driver]
    out = {"driver": driver, "drivers": drivers(), "outputs": [], "device": None,
           "rates": {"rates": list(host_worker.SAMPLE_RATES), "native": []}, "error": None}
    if driver == "asio":
        selection = _describe_asio(device, api, refresh, out)
        if selection is None:
            return out
        outputs, chosen = selection
    else:
        with _lock:
            try:
                sd, outputs = _local_listing()
            except Exception as e:  # noqa: BLE001 - PortAudio failing to start
                out["error"] = f"Couldn't list the audio devices: {e}"
                return out
            outputs = [d for d in outputs if d["hostapi"] == api]
            chosen = _pick(outputs, device, api)
            if chosen:
                out["rates"] = host_worker.supported_rates(sd, chosen, driver)
    out.update(outputs=[_public(d) for d in outputs], device=chosen["id"] if chosen else None,
               device_rate=int(chosen["default_samplerate"]) if chosen else None)
    if chosen and chosen.get("buffer_size"):
        out["buffer_size"] = int(chosen["buffer_size"])
    return out


def device_known(value: str) -> bool:
    """A device setting value names a device that exists now. ASIO devices
    ("<driver>, ASIO") are checked against the installed drivers (registry)."""
    name, _, api = value.rpartition(", ")
    if api == "ASIO":
        return name in host_worker.asio_driver_names()
    with _lock:
        _sd, outputs = _local_listing()
    return any(value in (d["id"], d["name"]) for d in outputs)


def test(audio: dict) -> dict:
    """The Test button: the test tone through the audio settings `audio`.
    While the open plugin (or direct browser stream) plays, the tone is mixed
    into its sound (it holds the device); otherwise a short-lived process plays it."""
    from app import browser_direct, plugin_host

    info = plugin_host.test_tone()
    if info:
        return {"ok": True, "via": "plugin", "audio": info, "notes": []}
    direct_info = browser_direct.test_tone()
    if direct_info:
        return {"ok": True, "via": "plugin", "audio": direct_info, "notes": []}
    result = _run_tool(["test", json.dumps(audio)], timeout=40)
    result.setdefault("via", "test")
    return result


PANEL_TIMEOUT_S = 600  # the native dialog is modal and user-paced; generous, not unbounded
PANEL_MODAL_FLOOR_S = 1.5  # PaAsio_ShowControlPanel returning faster than this launched an external app
PANEL_APPEAR_S = 2.0
_GENERIC_PANEL_TOKENS = {"usb", "audio", "driver", "drivers", "device", "output", "input", "stereo", "windows", "asio"}


def _visible_windows() -> dict[int, tuple[int, str]]:
    """Visible top-level windows now: {hwnd: (pid, title)}."""
    if os.name != "nt":
        return {}
    try:
        from ctypes import wintypes
        import ctypes

        u32 = host_worker._user32
        found: dict[int, tuple[int, str]] = {}

        @host_worker._ENUM_PROC
        def visit(hwnd, _):
            if not u32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            buf = ctypes.create_unicode_buffer(256)
            u32.GetWindowTextW(hwnd, buf, 256)
            title = (buf.value or "").strip()
            if title:
                found[int(hwnd)] = (int(pid.value), title)
            return True

        u32.EnumWindows(visit, 0)
        return found
    except Exception:  # noqa: BLE001 - best-effort window tracking
        return {}


def _panel_brand_tokens(device_name: str) -> list[str]:
    import re

    words = [w.lower() for w in re.split(r"[^A-Za-z0-9]+", device_name or "") if len(w) >= 3]
    return [w for w in words if w not in _GENERIC_PANEL_TOKENS and not w.isdigit()]


def _matches_asio_panel_title(title: str, brand_tokens: list[str]) -> bool:
    low = (title or "").lower()
    if not low or "vext" in low or low == "program manager":
        return False
    if "asio" in low and ("panel" in low or "control" in low or "settings" in low or "setup" in low or "config" in low):
        return True
    if "control panel" in low and (not brand_tokens or any(tok in low for tok in brand_tokens)):
        return True
    return bool(brand_tokens and any(tok in low for tok in brand_tokens)
                and ("panel" in low or "control" in low or "audio" in low or "usb" in low or "settings" in low))


def _wait_for_external_panel(device_name: str, before: dict[int, tuple[int, str]], timeout: float) -> None:
    """Some ASIO drivers (Thesycon / SSL USB Control Panel, Focusrite, etc.)
    launch or raise an external GUI process from IASIO::controlPanel() and return
    ASE_OK immediately. Wait for that external panel window to close so VEXT reads
    the buffer size the user actually picked."""
    if os.name != "nt" or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    own_pids = {os.getpid(), os.getppid()}
    brand = _panel_brand_tokens(device_name)
    tracked: set[int] = set()
    appear_deadline = time.monotonic() + PANEL_APPEAR_S
    while time.monotonic() < appear_deadline:
        now_wins = _visible_windows()
        for hwnd, (pid, title) in now_wins.items():
            if pid in own_pids or "vext" in title.lower() or title == "Program Manager":
                continue
            if hwnd not in before or _matches_asio_panel_title(title, brand):
                tracked.add(hwnd)
        if tracked:
            break
        time.sleep(0.1)
    if not tracked:
        return
    close_deadline = time.monotonic() + max(1.0, timeout)
    while time.monotonic() < close_deadline:
        now_wins = _visible_windows()
        for hwnd, (pid, title) in now_wins.items():
            if pid not in own_pids and _matches_asio_panel_title(title, brand):
                tracked.add(hwnd)
        tracked = {h for h in tracked if h in now_wins}
        if not tracked:
            time.sleep(0.15)  # let the driver flush its registry / shared buffer preference
            return
        time.sleep(0.2)


def control_panel(audio: dict) -> dict:
    """Shows the saved ASIO device's own driver control panel (blocks until the
    user closes it, including non-modal external control panels) and reports
    what a fresh ASIO initialization sees afterwards, so Configuration > Audio
    follows the exact value chosen: {ok, device, buffer_size, rates} or
    {ok: False, error}."""
    if audio.get("driver") != "asio":
        return {"ok": False, "error": "Select the ASIO driver type first."}
    if not host_worker.asio_driver_names():
        return {"ok": False, "error": "No ASIO driver is installed."}
    result = _run_tool(["panel", json.dumps(audio)], timeout=PANEL_TIMEOUT_S)
    if not result.get("ok"):
        return result
    # Re-query in a brand-new subprocess so PortAudio / IASIO::init() reads the
    # updated Preferred ASIO Buffer Size instead of pre-panel cached COM state,
    # and refresh _asio_cache at the same time.
    fresh = _asio_listing(refresh=True)
    if fresh.get("ok") and isinstance(fresh.get("outputs"), list):
        outputs = [d for d in fresh["outputs"] if d.get("hostapi") == "ASIO"]
        chosen = _pick(outputs, result.get("device") or audio.get("device", ""), "ASIO")
        if chosen:
            result["device"] = chosen["id"]
            if isinstance(chosen.get("buffer_size"), int) and chosen["buffer_size"] > 0:
                result["buffer_size"] = int(chosen["buffer_size"])
            if chosen.get("rates"):
                result["rates"] = chosen["rates"]
    return result


# ---------- the short-lived process ----------

def _list(asio: bool) -> dict:
    sd = host_worker.sounddevice_module(asio)
    outputs = host_worker.output_devices(sd)
    if asio:  # each ASIO driver's rates and preferred buffer now, while it's loaded anyway
        for d in outputs:
            if d["hostapi"] == "ASIO":
                d["rates"] = host_worker.supported_rates(sd, d, "asio")
                try:
                    pref = host_worker.asio_preferred_buffer(sd, d["index"])
                    if isinstance(pref, int) and pref > 0:
                        d["buffer_size"] = pref
                except Exception:  # noqa: BLE001
                    pass
    return {"ok": True, "asio": host_worker.has_asio(sd), "outputs": outputs}


def _test(audio: dict) -> dict:
    import numpy as np

    sd = host_worker.sounddevice_module(audio.get("driver") == "asio")
    notes: list[str] = []
    try:
        out, rate, block, info = host_worker.Player._open_stream(sd, audio, notes)
    except Exception as e:  # noqa: BLE001
        text = str(e)
        busy = "unavailable" in text.lower() or "-9985" in text or "busy" in text.lower()
        busy_reason = "the device is busy (another app, or a plugin playing in exclusive mode / ASIO, holds it)"
        why = busy_reason if busy else text
        return {"ok": False, "error": f"The device refused to play: {why}", "busy": busy}
    total = int(host_worker.TEST_TONE["seconds"] * rate)
    xruns = 0
    chunk = np.zeros((block, 2), dtype=np.float32)
    try:
        out.start()
        for start in range(0, total, block):
            n = min(block, total - start)
            tone = host_worker.tone_block(start, n, rate, total)
            chunk[:n] = tone.T
            if n < block:
                chunk[n:] = 0.0
            if out.write(chunk):
                xruns += 1
        out.stop()  # plays out what's queued
    finally:
        out.close()
    return {"ok": True, "audio": {**info, "xruns": xruns}, "notes": notes}


def _panel(audio: dict) -> dict:
    sd = host_worker.sounddevice_module(True)
    device = host_worker.find_output_device(sd, audio.get("device", ""), "asio")
    if device is None or device["hostapi"] != "ASIO":
        return {"ok": False, "error": "No ASIO device is selected."}
    before = _visible_windows()
    t0 = time.monotonic()
    com = host_worker._com_init()
    try:
        error = host_worker.asio_control_panel(sd, device["index"])
        elapsed = time.monotonic() - t0
        if not error and elapsed < PANEL_MODAL_FLOOR_S:
            _wait_for_external_panel(device.get("name", ""), before, PANEL_TIMEOUT_S - elapsed)
        if not error:
            try:
                sd._terminate()
                sd._initialize()
                refreshed = host_worker.find_output_device(sd, device["id"], "asio")
                if refreshed is not None:
                    device = refreshed
            except Exception:  # noqa: BLE001 - fresh `list --asio` in control_panel() backs this up
                pass
    finally:
        host_worker._com_done(com)
    if error:
        return {"ok": False, "error": f"The driver's control panel couldn't open: {error}"}
    return {"ok": True, "device": device["id"], "buffer_size": host_worker.asio_preferred_buffer(sd, device["index"]),
            "rates": host_worker.supported_rates(sd, device, "asio")}


def main(argv: list[str]) -> int:
    try:
        if argv and argv[0] == "list":
            result = _list("--asio" in argv)
        elif argv and argv[0] == "test" and len(argv) > 1:
            result = _test(json.loads(argv[1]))
        elif argv and argv[0] == "panel" and len(argv) > 1:
            result = _panel(json.loads(argv[1]))
        else:
            result = {"ok": False, "error": "usage: list [--asio] | test <audio json> | panel <audio json>"}
    except Exception as e:  # noqa: BLE001
        result = {"ok": False, "error": str(e) or type(e).__name__}
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()
    os._exit(0)  # no driver unload code (some hang)


if __name__ == "__main__":
    main(sys.argv[1:])
