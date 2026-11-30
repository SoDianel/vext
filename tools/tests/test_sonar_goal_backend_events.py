"""Deterministic characterization of backend event, file-render and FL load boundaries.

No plugin DLLs, audio devices, FL instance, watcher threads or production database.
Run standalone: existing suites intentionally use different process-wide VEXT_ROOTs.
"""
import asyncio
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace as NS

os.environ.setdefault("VEXT_ROOT", tempfile.mkdtemp(prefix="vext-sonar-backend-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import numpy as np
import pytest
from app import fl_reorganize as fr, host_worker as hw, plugin_host as ph, waves_watch as ww, web


@pytest.mark.parametrize("result,ready", [(None, False), ({"ok": False}, False), ({"ok": True}, True)])
def test_capture_ready_stops_only_reusable_workers(monkeypatch, result, ready):
    observed = {"result": result, "reusable_ready": False}
    proc = NS(stdout=io.StringIO('{"event":"capture_ready"}\n{"event":"captured_auto"}\n'))
    ph._read_capture_events(proc, True, {}, {}, 0, {}, observed)
    assert observed == {"result": result, "reusable_ready": ready}
    assert json.loads(proc.stdout.readline())["event"] == "captured_auto"


def test_capture_event_sequence_preserves_first_error_then_success(monkeypatch):
    records, errors = [], []
    monkeypatch.setattr(ph.time, "monotonic", lambda: 12)
    monkeypatch.setattr(ph, "record_result", lambda *a, **k: records.append((a, k)))
    monkeypatch.setattr(ph, "_capture_error_event", lambda msg, phase, row: errors.append(msg) or {"ok": False})
    messages = ["invalid", {"event": "loaded", "load_s": 3}, {"event": "error"},
                {"event": "error"}, {"event": "captured_auto", "seconds": 2, "method": "window"},
                {"event": "capture_ready"}]
    proc = NS(stdout=io.StringIO("\n".join(m if isinstance(m, str) else json.dumps(m) for m in messages)))
    observed = {"result": None, "reusable_ready": False}
    phase, timings = {}, {}
    ph._read_capture_events(proc, False, phase, timings, 10, {"host_path": "fixture"}, observed)
    assert phase == {"loaded": True, "since": 12}
    assert timings == {"loaded_s": 2, "load_s": 3, "draw_s": 2}
    assert len(errors) == 1
    assert records == [(("fixture",), {"ok": True, "load_s": 3})]
    assert observed["result"] == {"ok": True, "code": None, "reason": None, "method": "window"}


def test_capture_dialog_kills_before_reading_later_success(monkeypatch):
    killed = []
    monkeypatch.setattr(ph, "kill_tree", killed.append)
    monkeypatch.setattr(ph, "_dialog_reason", lambda s: "dialog:" + s)
    proc = NS(stdout=io.StringIO('{"event":"status","dialog":true,"message":"license"}\n'
                                '{"event":"captured_auto"}\n'))
    observed = {"result": None}
    ph._read_capture_events(proc, False, {}, {}, 0, {}, observed)
    assert killed == [proc]
    assert observed["result"] == {"ok": False, "code": "dialog", "reason": "dialog:license"}
    assert proc.stdout.readline()


@pytest.mark.parametrize("memory,closing,loaded,clean,issue,expected", [
    ("limit", False, False, True, None, "Can't open this plugin: limit."),
    ("limit", False, True, False, None, "The plugin stopped: limit."),
    ("limit", True, False, False, None, "previous"),
    (None, False, True, False, None, "The plugin host stopped unexpectedly (the plugin may have crashed)."),
    (None, False, True, True, None, "previous"),
    (None, False, True, False, {"code": "failed"}, "previous"),
])
def test_session_exit_error_precedence(memory, closing, loaded, clean, issue, expected):
    session = NS(state={"error": "previous"}, closing=closing, _loaded=loaded, _issue=issue)
    ph._set_session_exit_error(session, memory, clean)
    assert session.state["error"] == expected
    if memory and not closing:
        assert session._issue == {"code": "memory", "reason": memory}


def test_probe_events_keep_error_until_probe_success_and_track_render():
    messages = ["invalid", {"event": "error", "message": "Can't open this plugin: first"},
                {"event": "error", "message": "second"}, {"event": "rendered", "ok": False},
                {"event": "status", "dialog": True, "message": "dialog"},
                {"event": "probed", "load_s": 1.5, "is_instrument": True},
                {"event": "rendered", "ok": True}]
    proc = NS(stdout=io.StringIO("\n".join(m if isinstance(m, str) else json.dumps(m) for m in messages)))
    observed = {"result": None}
    ph._read_probe_events(proc, observed)
    assert observed == {"result": {"ok": True, "load_s": 1.5}, "instrument": True,
                        "rendered": True, "dialog": "dialog"}


@pytest.mark.parametrize("failure", [False, True])
def test_waves_check_restores_checking_even_on_failure(monkeypatch, failure):
    monkeypatch.setattr(ww, "_state", {"checking": False, "last": None})
    def check(roots, stored):
        assert ww.status()["checking"]
        assert (roots, stored) == (["shell"], "old")
        if failure:
            raise RuntimeError("listing failed")
        return "new", True
    monkeypatch.setattr(ww, "check", check)
    if failure:
        with pytest.raises(RuntimeError, match="listing failed"):
            ww._check_with_status(["shell"], "old")
    else:
        assert ww._check_with_status(["shell"], "old") == ("new", True)
    assert not ww.status()["checking"]


@pytest.mark.parametrize("enabled", [True, False])
def test_waves_roots_respect_setting_before_query(monkeypatch, enabled):
    monkeypatch.setattr(ww.db, "connect", lambda p: contextlib.nullcontext("conn"))
    reads = []
    monkeypatch.setattr(ww.db, "get_setting", lambda c, key, default: ("1" if enabled else "0")
                        if key == ww.plugin_watch.SETTING_KEY else "stored")
    monkeypatch.setattr(ww.db, "scan_roots_as_objects", lambda c: reads.append(c) or [
        NS(format="WAVES", host_path="shell"), NS(format="VST3", host_path="plugin")])
    assert ww._watch_roots() == ((["shell"], "stored") if enabled else ([], None))
    assert reads == (["conn"] if enabled else [])


@pytest.mark.parametrize("name,valid", [("Effects/A.nfo", True), ("Effects/A.NFO", True),
                                       ("Effects/A.fst", False), ("../outside.nfo", False)])
def test_detected_nfo_must_stay_inside_installed(tmp_path, name, valid):
    installed = tmp_path / "Installed"
    path = installed / name
    result = fr._detected_nfo({"nfo": str(path)}, installed.resolve())
    assert result == (path.resolve() if valid else None)


def test_detected_nfo_unresolvable_path_is_skipped(monkeypatch, tmp_path):
    def fail(self):
        raise OSError("unavailable")
    monkeypatch.setattr(fr.Path, "resolve", fail)
    assert fr._detected_nfo({"nfo": "broken"}, tmp_path) is None


def file_context(**changes):
    values = dict(rate=100, block=4, queue=NS(put=lambda *a: None), np=np,
                  emit_out=lambda *a: None, go_to=lambda *a: None, finish=lambda *a: None)
    values.update(changes)
    return hw._FileInputContext(**values)


def file_state(**changes):
    values = dict(epoch=3, along=None, base=1, written=0, ended=False, since=0)
    values.update(changes)
    return values


@pytest.mark.parametrize("dry", [True, False])
def test_loop_empty_at_start_ends_without_seeking(dry):
    calls = []
    context = file_context(queue=NS(put=lambda chunk, epoch: calls.append((chunk.end, epoch))),
                           finish=lambda bypass: calls.append(("finish", bypass)))
    settings = hw._FileInputSettings(None, None, dry, True, (1, 2))
    result = hw._loop_file_input(None, 1, settings, context, NS(seek=lambda at: pytest.fail("seek")), file_state())
    assert result == (None, 1, 0, True, True)
    assert calls == ([(True, 3)] if dry else [("finish", True)])


@pytest.mark.parametrize("at,size,keep,seek", [(1.98, 4, 2, False), (2, 4, 4, True), (1.5, 4, 4, False)])
def test_loop_trims_selection_and_seeks_both_decoders(at, size, keep, seek):
    calls = []
    state = file_state(along=NS(seek=lambda at: calls.append(("along", at))), written=12)
    settings = hw._FileInputSettings(None, None, False, False, (1, 2))
    data, base, written, ended, skip = hw._loop_file_input(np.ones((2, size)), at, settings,
        file_context(), NS(seek=lambda at: calls.append(("source", at))), state)
    assert data.shape == (2, keep)
    assert (base, written, ended, skip) == ((1, 0, False, True) if seek else (1, 12, False, False))
    assert calls == ([("source", 1), ("along", 1)] if seek else [])


@pytest.mark.parametrize("dry", [False, True])
def test_file_input_eof_drops_mix_before_transport_and_finishes(monkeypatch, dry):
    calls = []
    state = file_state(along=NS(close=lambda: calls.append("close")), written=50)
    context = file_context(queue=NS(put=lambda chunk, epoch: calls.append((chunk.end, epoch))),
                           finish=lambda bypass: calls.append(("finish", bypass)))
    monkeypatch.setattr(hw, "_file_render_transport", lambda player, rate, at: calls.append((rate, at)))
    settings = hw._FileInputSettings(None, None, dry, True, None)
    assert hw._read_file_render_input(None, state, settings, context, NS(read=lambda n: None), None) == (None, 1.5)
    assert state["along"] is None and state["ended"]
    assert calls == ["close", (100, 1.5), (True, 3) if dry else ("finish", True)]


@pytest.mark.parametrize("dry,skip,resume", [(True, False, None), (False, True, None), (False, False, 2)])
def test_render_input_keeps_dry_and_bypassed_output_timing(monkeypatch, dry, skip, resume):
    calls, chunks = [], []
    data = np.ones((2, 4), dtype=np.float32)
    queue = NS(target=10, put=lambda chunk, epoch: chunks.append((chunk, epoch)),
               note_render=lambda dt, n: calls.append(("render", dt, n)),
               grow=lambda n: calls.append(("grow", n)))
    ticks = iter([1.0, 1.2])
    monkeypatch.setattr(hw.time, "perf_counter", lambda: next(ticks))
    monkeypatch.setattr(hw, "_mix_file_input", lambda *a: data)
    monkeypatch.setattr(hw, "_process_file_input", lambda *a: (data * 2, skip, data * 3, 8))
    state = file_state(align=NS(feed=lambda *a: calls.append(("feed", a))), feed=7)
    context = file_context(queue=queue, emit_out=lambda *a: calls.append(("emit", a)) or resume,
                           go_to=lambda at: calls.append(("seek", at)))
    settings = hw._FileInputSettings(None, None, dry, True, (1, 3))
    hw._render_file_input(None, data, 1, state, settings, context)
    assert state["written"] == 4 and state["since"] == 1
    assert ("grow", 43) in calls
    if dry:
        chunk, epoch = chunks[0]
        assert epoch == 3 and chunk.bypass
        np.testing.assert_array_equal(chunk.sound, data)
    else:
        assert state["delay"] == 8
        assert any(c[0] == "feed" for c in calls)
        assert any(c[0] == "emit" for c in calls)
    assert (("seek", 2) in calls) == (resume is not None)


@pytest.mark.parametrize("value", ['broken', '{}', '[1]', '[""]', '["' + 'x' * 201 + '"]', json.dumps(['x'] * 65)])
def test_midi_inputs_reject_invalid_json_and_names(value):
    with pytest.raises(web.HTTPException) as caught:
        web._validate_setting_device("midi_inputs", value)
    assert caught.value.status_code == 400


@pytest.mark.parametrize("value,expected", [("", ""), ("*", "*"), ('["a","b"]', '["a", "b"]'), ('[]', '[]')])
def test_midi_inputs_normalize_lists_and_keep_sentinels(value, expected):
    assert web._validate_setting_device("midi_inputs", value) == expected


@pytest.mark.parametrize("previous,samples", [(False, []), (False, [1]), (True, [1])])
def test_analysis_frames_reset_cursor_only_for_new_reader(monkeypatch, previous, samples):
    reads, sent = [], []
    got = (8, 1, 2, 3, 30, 5, samples)
    reader = NS(read=lambda *a, **k: reads.append((a, k)) or got)
    async def send(data):
        sent.append(data)
    monkeypatch.setattr(web.analysis_tap, "pack_frame", lambda *a: b"frame")
    cursor = (reader if previous else None, 7, 20)
    result = asyncio.run(web._send_analysis_frames(NS(send_bytes=send), reader, cursor))
    assert result == (reader, 8, 30)
    assert reads == [(((7, 20, web.ANALYSIS_FRAMES) if previous else (None, 0, web.ANALYSIS_FRAMES)), {"newest": True})]
    assert sent == ([b"frame"] if samples else [])
    assert asyncio.run(web._send_analysis_frames(None, None, cursor)) is cursor


@pytest.mark.parametrize("field,value", [("q", "missing"), ("vendor", ["other"]), ("format", ["VST2"]),
    ("status", "broken"), ("vendor_source", "manual"), ("plugin_type", ["instrument"]), ("fl", "marked"), ("fl", "fl_cloud")])
def test_plugin_field_filters_reject_independently(field, value):
    row = dict(name="Fixture", vendor="Acme", format="VST3", status="ok", vendor_source="scan",
               plugin_type="effect", fl_detected=False, fl_cloud=False)
    filters = dict(q="", vendor=[], format=[], status="", vendor_source="", plugin_type=[], fl="")
    assert web._matches_plugin_fields(row, **filters)
    filters[field] = value
    assert not web._matches_plugin_fields(row, **filters)


@pytest.fixture
def controller(monkeypatch):
    for name in ("channels", "midi", "mixer", "plugins", "ui"):
        monkeypatch.setitem(sys.modules, name, NS())
    source = Path(__file__).resolve().parents[2] / "app/static/fl-controller/device_VEXT.py"
    spec = importlib.util.spec_from_file_location("sonar_fixture_controller", source)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("route", [[], ["a", "b"], ["a", "..", "b"], ["a", 3, "b"], ["a", "", "b"], ["a"] * 33])
def test_controller_invalid_route_refuses_before_path_lookup(controller, route):
    with pytest.raises(RuntimeError, match="Invalid preset route"):
        controller._validate_load_preset({"route": route})


@pytest.mark.parametrize("kind", ["Generators", "Effects"])
def test_controller_activation_timeout_restores_route(controller, monkeypatch, kind):
    calls, replies = [], []
    controller._reply = lambda *a, **k: replies.append((a[1], k))
    controller.time = NS(time=lambda: 100)
    routing = {"track": 2}
    controller.channels.getTargetFxTrack = lambda c: routing["track"]
    def set_route(channel, track):
        calls.append((channel, track))
        routing["track"] = track
    controller.channels.setTargetFxTrack = set_route
    controller.ui.enter = lambda: calls.append("enter")
    controller.plugins.isValid = lambda *a: False
    request = {"preset": {"kind": kind}, "expires": 99}
    list(controller._activate_load(request, {"track": 5, "channel": 0}))
    assert [r[0] for r in replies] == ["activating", "unknown"]
    assert calls == ([(0, 5), "enter", (0, 2)] if kind == "Effects" else ["enter"])


def test_generator_new_channel_short_circuits_plugin_lookup(controller):
    controller.channels.channelCount = lambda: 2
    controller.plugins.isValid = lambda *a: pytest.fail("new channel needs no old-plugin lookup")
    assert controller._generator_loaded({"channel": 0, "count": 1, "old_generator": "old"})


@pytest.mark.parametrize("valid,name,landed", [(False, "new", False), (True, "old", False), (True, "new", True)])
def test_generator_existing_channel_requires_replacement(controller, valid, name, landed):
    controller.channels.channelCount = lambda: 1
    controller.plugins.isValid = lambda *a: valid
    controller.plugins.getPluginName = lambda c: name
    assert controller._generator_loaded({"channel": 0, "count": 1, "old_generator": "old"}) == landed


@pytest.mark.parametrize("scenario", ["disabled", "busy", "stable", "retry", "changed", "unchanged", "exception"])
def test_waves_loop_saves_success_and_backs_off_failures(monkeypatch, scenario):
    delays, calls = [], []
    stopped = {"value": False}
    def wait(delay):
        delays.append(delay)
        if len(delays) == 2:
            stopped["value"] = True
    monkeypatch.setattr(ww, "_wake", NS(wait=wait, clear=lambda: None))
    monkeypatch.setattr(ww, "_stop", NS(is_set=lambda: stopped["value"]))
    monkeypatch.setattr(ww, "_state", {"checking": False, "last": None})
    monkeypatch.setattr(ww, "_watch_roots", lambda: ([] if scenario == "disabled" else ["shell"], "old"))
    monkeypatch.setattr(ww.scan_service, "scan_running", lambda: scenario == "busy")
    def check(roots, stored):
        calls.append("check")
        if scenario == "exception":
            raise RuntimeError("listing failed")
        if scenario in ("stable", "retry"):
            return None
        return "new", scenario == "changed"
    monkeypatch.setattr(ww, "check", check)
    monkeypatch.setattr(ww.waves, "signature", lambda roots: "new" if scenario == "retry" else "old")
    monkeypatch.setattr(ww.db, "connect", lambda path: contextlib.nullcontext("conn"))
    monkeypatch.setattr(ww.db, "set_setting", lambda *a: calls.append(a))
    monkeypatch.setattr(ww.plugin_watch, "scan_now", lambda: calls.append("scan"))
    monkeypatch.setattr(ww.log, "exception", lambda *a: calls.append("error"))
    ww._run()
    assert delays == [ww.FIRST_CHECK_S, ww.RETRY_S if scenario in ("retry", "exception") else ww.POLL_S]
    assert not ww.status()["checking"]
    assert ("check" in calls) == (scenario not in ("disabled", "busy"))
    assert ("scan" in calls) == (scenario == "changed")
    assert ("error" in calls) == (scenario == "exception")
    if scenario in ("changed", "unchanged"):
        assert ("conn", ww.SIGNATURE_KEY, "new") in calls
        assert ww.status()["last"] == {"changed": scenario == "changed"}


@pytest.mark.parametrize("dry", [False, True])
def test_render_loop_snapshots_settings_and_applies_pending_seek(monkeypatch, dry):
    calls = []
    player = NS(_gen=1, _lock=contextlib.nullcontext(), _paused=False, bypass=True, envelope=["gain"],
                loop=(1, 2), dry=dry, until=None, mix=None)
    queue = NS(closed=False, take_seek=lambda: (3, 1.25), wait_room=lambda timeout: True)
    monkeypatch.setattr(hw, "_wait_file_pause", lambda *a: False)
    state = file_state()
    data = np.ones((2, 4), dtype=np.float32)
    def read(player_arg, state_arg, settings, context, decoder, until):
        assert player_arg is player and state_arg is state
        assert settings.dry == dry and settings.envelope == ["gain"]
        assert context.queue is queue and context.block == 4
        calls.append("read")
        return data, 1.25
    def render(player_arg, data_arg, at, state_arg, settings, context):
        calls.append("render")
        assert data_arg is data and at == 1.25
        queue.closed = True
    monkeypatch.setattr(hw, "_read_file_render_input", read)
    monkeypatch.setattr(hw, "_render_file_input", render)
    hw._render_file_blocks(player, 1, queue, None, 100, 4, None, state,
                           lambda at: calls.append(("seek", at)), None, None, np)
    assert state["expect"] is None and state["epoch"] == 3
    assert calls == [("seek", 1.25), "read", "render"]


def test_read_file_selection_trims_without_losing_transport(monkeypatch):
    state = file_state()
    calls = []
    monkeypatch.setattr(hw, "_file_render_transport", lambda *a: calls.append(a))
    settings = hw._FileInputSettings(None, None, False, False, None)
    data, at = hw._read_file_render_input("player", state, settings, file_context(),
        NS(read=lambda n: np.ones((2, n))), (1, 1.02))
    assert at == 1 and data.shape == (2, 2)
    assert calls == [("player", 100, 1)]


def test_read_file_loop_applies_decoder_seek_state(monkeypatch):
    state = file_state(base=2, written=30)
    calls = []
    monkeypatch.setattr(hw, "_file_render_transport", lambda *a: None)
    settings = hw._FileInputSettings(None, None, False, False, (1, 2))
    decoder = NS(read=lambda n: None, seek=calls.append)
    assert hw._read_file_render_input(None, state, settings, file_context(), decoder, None) == (None, 2.3)
    assert (state["base"], state["written"], state["ended"]) == (1, 0, False)
    assert calls == [1]
