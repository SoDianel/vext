"""Focused coverage tests for app/audio_setup.py, app/browser_audio.py,
app/categories.py, app/logbuf.py, and app/report.py."""
import asyncio
import json
import logging
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import numpy as np
import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import audio_setup, browser_audio, categories, logbuf, report


# ---------------------------------------------------------------------------
# app/audio_setup.py
# ---------------------------------------------------------------------------

def test_audio_setup_tool_command_and_run_tool(monkeypatch):
    monkeypatch.setattr(audio_setup.sys, "frozen", False, raising=False)
    assert audio_setup.tool_command(["list"])[1:3] == ["-m", "app.audio_setup"]
    monkeypatch.setattr(audio_setup.sys, "frozen", True, raising=False)
    assert audio_setup.tool_command(["list"])[1:] == ["--audio-tool", "list"]

    # _run_tool parses JSON from last line, handles bad json / timeout / OSError
    monkeypatch.setattr(audio_setup.subprocess, "run",
                        lambda *a, **kw: SimpleNamespace(stdout="noise\n{\"ok\": true, \"x\": 1}\n", returncode=0))
    assert audio_setup._run_tool(["list"]) == {"ok": True, "x": 1}

    monkeypatch.setattr(audio_setup.subprocess, "run",
                        lambda *a, **kw: SimpleNamespace(stdout="{broken", returncode=2))
    assert "exit code 2" in audio_setup._run_tool(["list"])["error"]

    monkeypatch.setattr(audio_setup.subprocess, "run",
                        Mock(side_effect=subprocess.TimeoutExpired("cmd", 5)))
    assert "didn't answer" in audio_setup._run_tool(["list"], timeout=5)["error"]

    monkeypatch.setattr(audio_setup.subprocess, "run", Mock(side_effect=OSError("missing")))
    assert "couldn't start" in audio_setup._run_tool(["list"])["error"]


def test_audio_setup_drivers_pick_known_test_and_panel(monkeypatch):
    monkeypatch.setattr(audio_setup.host_worker, "asio_driver_names", lambda: ["Focusrite"])
    drvs = {d["id"]: d for d in audio_setup.drivers()}
    assert drvs["asio"]["available"] is True and drvs["asio"]["drivers"] == ["Focusrite"]

    devs = [
        {"id": "Spk, Windows WASAPI", "name": "Spk", "hostapi": "Windows WASAPI", "api_default": True,
         "default_samplerate": 48000, "channels": 2, "index": 0},
        {"id": "DAC, Windows WASAPI", "name": "DAC", "hostapi": "Windows WASAPI", "api_default": False,
         "default_samplerate": 96000, "channels": 2, "index": 1},
    ]
    assert audio_setup._pick(devs, "DAC, Windows WASAPI", "Windows WASAPI")["id"] == "DAC, Windows WASAPI"
    assert audio_setup._pick(devs, "DAC, MME", "Windows WASAPI")["id"] == "DAC, Windows WASAPI"
    assert audio_setup._pick(devs, "Missing", "Windows WASAPI")["id"] == "Spk, Windows WASAPI"

    # describe non-ASIO happy path
    monkeypatch.setattr(audio_setup, "_local_listing", lambda: (object(), devs))
    monkeypatch.setattr(audio_setup.host_worker, "supported_rates",
                        lambda sd, d, drv: {"rates": [48000, 96000], "native": [48000]})
    desc = audio_setup.describe("wasapi", "DAC, Windows WASAPI")
    assert desc["device"] == "DAC, Windows WASAPI" and desc["device_rate"] == 96000

    # device_known ASIO & WASAPI
    assert audio_setup.device_known("Focusrite, ASIO") is True
    assert audio_setup.device_known("Other, ASIO") is False
    assert audio_setup.device_known("DAC, Windows WASAPI") is True
    assert audio_setup.device_known("Nope, Windows WASAPI") is False

    # test(): via active plugin vs subprocess
    from app import plugin_host
    monkeypatch.setattr(plugin_host, "test_tone", lambda: {"rate": 48000})
    assert audio_setup.test({"driver": "wasapi"})["via"] == "plugin"
    monkeypatch.setattr(plugin_host, "test_tone", lambda: None)
    monkeypatch.setattr(audio_setup, "_run_tool", lambda args, timeout=40: {"ok": True, "audio": {}})
    assert audio_setup.test({"driver": "wasapi"})["via"] == "test"

    # control_panel validation & dispatch
    assert audio_setup.control_panel({"driver": "wasapi"})["ok"] is False
    monkeypatch.setattr(audio_setup.host_worker, "asio_driver_names", lambda: [])
    assert audio_setup.control_panel({"driver": "asio"})["ok"] is False
    monkeypatch.setattr(audio_setup.host_worker, "asio_driver_names", lambda: ["Focusrite", "SSL ASIO Driver 1"])
    monkeypatch.setattr(audio_setup, "_run_tool", lambda args, timeout=600: {"ok": True, "buffer_size": 256})
    assert audio_setup.control_panel({"driver": "asio"})["buffer_size"] == 256

    # Non-modal ASIO panel (e.g. SSL USB Control Panel): fresh `list --asio` after close wins over stale pre-close size
    def fake_tool_panel_then_fresh_list(args, timeout=600):
        if args[0] == "panel":
            return {"ok": True, "device": "SSL ASIO Driver 1, ASIO", "buffer_size": 2048, "rates": {"rates": [44100], "native": [44100]}}
        return {"ok": True, "asio": True, "outputs": [
            {"id": "SSL ASIO Driver 1, ASIO", "name": "SSL ASIO Driver 1", "hostapi": "ASIO", "index": 0,
             "default_samplerate": 44100, "buffer_size": 16, "rates": {"rates": [44100, 48000], "native": [44100, 48000]}},
        ]}

    monkeypatch.setattr(audio_setup, "_run_tool", fake_tool_panel_then_fresh_list)
    ssl_panel = audio_setup.control_panel({"driver": "asio", "device": "SSL ASIO Driver 1, ASIO"})
    assert ssl_panel["ok"] is True and ssl_panel["buffer_size"] == 16
    assert ssl_panel["rates"]["rates"] == [44100, 48000]
    brand = audio_setup._panel_brand_tokens("SSL ASIO Driver 1")
    assert "ssl" in brand
    assert audio_setup._matches_asio_panel_title("SSL USB Control Panel", brand) is True
    assert audio_setup._matches_asio_panel_title("VEXT", brand) is False


def test_audio_setup_subprocess_helpers(monkeypatch):
    # _list(asio=True) attaches per-driver rates
    fake_sd = object()
    asio_dev = {"id": "ASIO4ALL, ASIO", "name": "ASIO4ALL", "hostapi": "ASIO", "index": 3}
    monkeypatch.setattr(audio_setup.host_worker, "sounddevice_module", lambda asio: fake_sd)
    monkeypatch.setattr(audio_setup.host_worker, "output_devices", lambda sd: [dict(asio_dev)])
    monkeypatch.setattr(audio_setup.host_worker, "has_asio", lambda sd: True)
    monkeypatch.setattr(audio_setup.host_worker, "supported_rates", lambda sd, d, drv: {"rates": [48000], "native": [48000]})
    listed = audio_setup._list(True)
    assert listed["ok"] is True and listed["outputs"][0]["rates"]["rates"] == [48000]

    # _test(): busy error & happy path counting xruns
    monkeypatch.setattr(audio_setup.host_worker.Player, "_open_stream",
                        staticmethod(lambda sd, audio, notes: (_ for _ in ()).throw(RuntimeError("Device unavailable -9985"))))
    busy_res = audio_setup._test({"driver": "wasapi"})
    assert busy_res["ok"] is False and busy_res["busy"] is True

    class FakeOut:
        def __init__(self):
            self.writes = 0
            self.closed = False

        def start(self): pass

        def write(self, chunk):
            self.writes += 1
            return self.writes == 1  # simulate 1 xrun

        def stop(self): pass

        def close(self): self.closed = True

    fake_out = FakeOut()
    monkeypatch.setattr(audio_setup.host_worker.Player, "_open_stream",
                        staticmethod(lambda sd, audio, notes: (fake_out, 8000, 1024, {"rate": 8000, "block": 1024})))
    monkeypatch.setattr(audio_setup.host_worker, "TEST_TONE", {"seconds": 0.2})
    monkeypatch.setattr(audio_setup.host_worker, "tone_block", lambda s, n, r, t: np.zeros((2, n), dtype=np.float32))
    ok_res = audio_setup._test({"driver": "wasapi"})
    assert ok_res["ok"] is True and ok_res["audio"]["xruns"] == 1 and fake_out.closed

    # _panel(): missing device, error opening panel, success
    monkeypatch.setattr(audio_setup.host_worker, "find_output_device", lambda sd, dev, drv: None)
    assert audio_setup._panel({"device": ""})["ok"] is False

    monkeypatch.setattr(audio_setup.host_worker, "find_output_device", lambda sd, dev, drv: asio_dev)
    monkeypatch.setattr(audio_setup.host_worker, "_com_init", lambda: True)
    monkeypatch.setattr(audio_setup.host_worker, "_com_done", lambda c: None)
    monkeypatch.setattr(audio_setup.host_worker, "asio_control_panel", lambda sd, idx: "refused")
    assert "refused" in audio_setup._panel({"device": "ASIO4ALL, ASIO"})["error"]

    monkeypatch.setattr(audio_setup.host_worker, "asio_control_panel", lambda sd, idx: None)
    monkeypatch.setattr(audio_setup.host_worker, "asio_preferred_buffer", lambda sd, idx: 256)
    ok_panel = audio_setup._panel({"device": "ASIO4ALL, ASIO"})
    assert ok_panel["ok"] is True and ok_panel["buffer_size"] == 256


# ---------------------------------------------------------------------------
# app/browser_audio.py
# ---------------------------------------------------------------------------

def test_browser_audio_media_endpoints_and_router_tap(monkeypatch):
    r = browser_audio._Router.__new__(browser_audio._Router)
    r.loop = None
    r.conns = set()
    r.active = None
    r.route = False
    r.tap = True
    r.target = None
    r.writer = None
    r._connecting = False
    r._retry_at = 0.0
    r.forwarded_bytes = 0
    r.dropped_frames = 0
    r.gap_pending = 0
    r._gap_logged_at = float("-inf")
    r._gap_timer = None
    r._tasks = set()

    # Tap-only frame writes directly to analysis_tap.browser
    ensure_mock = Mock()
    write_mock = Mock()
    monkeypatch.setattr(browser_audio.analysis_tap.browser, "ensure", ensure_mock)
    monkeypatch.setattr(browser_audio.analysis_tap.browser, "write", write_mock)
    ws = SimpleNamespace(send_json=AsyncMock())
    conn = browser_audio._Conn(ws, 48000)
    r.add(conn)
    loud = np.ones((4, 2), dtype=np.float32).tobytes()
    r.frame(conn, loud)
    ensure_mock.assert_called_once()
    write_mock.assert_called_once()

    # media_state advances position while playing and clamps to duration
    now = [100.0]
    monkeypatch.setattr(browser_audio.time, "monotonic", lambda: now[0])
    r._media_report(conn, {"playing": True, "t": 10.0, "d": 15.0, "rate": 2.0, "loop": [2.0, 12.0], "title": "Track"})
    now[0] = 104.0
    st = r.media_state()
    assert st["has"] is True and st["t"] == 15.0 and st["loop"] == [2.0, 12.0]

    # Status and endpoints via monkeypatched module router
    monkeypatch.setattr(browser_audio, "_router", r)
    assert asyncio.run(browser_audio.browser_audio_status())["connections"] == 1
    assert asyncio.run(browser_audio.browser_audio_pause()) == {"told": 1}
    assert asyncio.run(browser_audio.browser_media())["title"] == "Track"
    asyncio.run(browser_audio.browser_media_control(browser_audio.MediaBody(action="seek", t=5.0)))
    asyncio.run(browser_audio.browser_media_loop(browser_audio.MediaLoopBody(range=[1.0, 4.0])))
    asyncio.run(browser_audio.browser_media_loop(browser_audio.MediaLoopBody(range="all")))

    with pytest.raises(HTTPException) as exc:
        asyncio.run(browser_audio.browser_media_control(browser_audio.MediaBody(action="bad")))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        asyncio.run(browser_audio.browser_media_loop(browser_audio.MediaLoopBody(range=[5.0, 2.0])))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        asyncio.run(browser_audio.browser_media_loop(browser_audio.MediaLoopBody(range="nope")))
    assert exc.value.status_code == 400

    # Removing active connection clears media & causes 409 on commands
    monkeypatch.setattr(browser_audio.plugin_host, "browser_transport", Mock())
    r.remove(conn)
    assert r.media_state()["has"] is False
    with pytest.raises(HTTPException) as exc:
        asyncio.run(browser_audio.browser_media_control(browser_audio.MediaBody(action="play")))
    assert exc.value.status_code == 409


# ---------------------------------------------------------------------------
# app/categories.py, app/logbuf.py, app/report.py
# ---------------------------------------------------------------------------

def test_categories_resolve_subcategory_tokens():
    assert categories.resolve_subcategory_tokens([]) == []
    assert categories.resolve_subcategory_tokens(["Fx", "Distortion"]) == ["distortion"]
    assert categories.resolve_subcategory_tokens(["Fx", "Instrument", "UnknownSub"]) == ["fx-instrument"]
    assert categories.resolve_subcategory_tokens(["Custom", "Weird"]) == ["custom:Custom|Weird"]


def test_logbuf_ring_clear_format_and_handler():
    logbuf.clear()
    assert logbuf.status() == {"latest": 0, "last_error": 0}
    logbuf.add("test", "   ")  # empty ignored
    logbuf.add("host:eq", "loaded ok", "info")
    s1 = logbuf.status()["latest"]
    logbuf.add("worker:eq", "boom", "error")
    s2 = logbuf.status()
    assert s2["latest"] > s1 and s2["last_error"] == s2["latest"]
    assert len(logbuf.recent(after=s1)) == 1
    txt = logbuf.as_text()
    assert "ERROR" in txt and "worker:eq: boom" in txt

    logbuf.install()
    logbuf.install()  # idempotent
    logging.getLogger("vext.test.logbuf").warning("via handler")
    assert any("via handler" in line["text"] for line in logbuf.recent(after=s2["latest"]))
    logbuf.clear()
    assert logbuf.recent() == [] and logbuf.status()["last_error"] == 0


def test_report_write_database_md_all_sections(tmp_path):
    assert report._fmt_size(None) == "-"
    assert report._fmt_size(500) == "500B"
    assert report._fmt_size(2048) == "2.0KB"
    assert report._fmt_size(3 * 1024 ** 4) == "3.0TB"

    rows = [
        {"id": 1, "name": "ProEQ", "vendor": "Acme", "vendor_source": "inferred", "vendor_note": "matched web",
         "version": "1.0", "format": "VST3", "plugin_type": "effect", "host_path": r"C:\VST3\ProEQ.vst3",
         "size_bytes": 4096, "status": "ok", "status_reason": None, "bitness": 64, "waves_shell": None},
        {"id": 2, "name": "ProEQ", "vendor": "Acme", "vendor_source": "file", "vendor_note": None,
         "version": "1.0", "format": "VST2", "plugin_type": "effect", "host_path": r"C:\VST2\ProEQ.dll",
         "size_bytes": 2048, "status": "flagged", "status_reason": "duplicate", "bitness": 64, "waves_shell": None},
        {"id": 3, "name": "Mystery", "vendor": None, "vendor_source": None, "vendor_note": "2 vendors match",
         "version": None, "format": "CLAP", "plugin_type": None, "host_path": r"C:\CLAP\Mystery.clap",
         "size_bytes": 1024, "status": "ok", "status_reason": None, "bitness": 64, "waves_shell": None},
    ]
    cat_map = {1: [("EQ", "eq", "heuristic")], 2: [("EQ", "eq", "vendor")]}
    out = tmp_path / "DATABASE.md"
    report.write_database_md(rows, cat_map, str(out))
    md = out.read_text(encoding="utf-8")
    assert "superseded" in md
    assert "*(inferred)*" in md
    assert "EQ*" in md
    assert "## Flagged for review" in md
    assert "## Vendor identified by research" in md
    assert "## Vendor could not be determined" in md
