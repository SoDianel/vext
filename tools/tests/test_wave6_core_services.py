"""Core service behavior retained through removal of native hosting and BPM features.

scan_service._run_scan, patcher_service.transport, metadata_sections.plan and
playground_audio._decode. Everything runs
synchronously against fakes: no plugin, audio device, FFmpeg or real scan root is touched.
"""
import struct
import sys
import threading
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import HTTPException

from app import (browser_audio, db, fl_database, full_scan, metadata_archive, metadata_sections, patcher_service,
                 playground_audio as pa, plugin_locations, report, scan_service, scanner, web)


class CheckedLock:
    def __init__(self):
        self._lock, self.held = threading.RLock(), 0

    def __enter__(self):
        self._lock.acquire()
        self.held += 1
        return self

    def __exit__(self, *exc):
        self.held -= 1
        self._lock.release()


# ---------------------------------------------------------------- scan_service._run_scan

@pytest.fixture
def scan(tmp_path, monkeypatch):
    calls, logs = [], []
    roots = [SimpleNamespace(format="VST3", host_path="C:/VST3"), SimpleNamespace(format="CLAP", host_path="C:/CLAP")]
    records = {
        "C:/VST3": [{"host_path": "C:/VST3/A.vst3", "status": "ok", "fixed": True},
                    {"host_path": "C:/VST3/Ignored.vst3", "status": "ok"},
                    {"host_path": "C:/VST3/B.vst3", "status": "corrupted"}],
        "C:/CLAP": [{"host_path": "C:/CLAP/C.clap", "status": "needs_review", "fixed": True}],
    }
    state = {"full": [], "known": {"c:/known/k.dll"}}
    monkeypatch.setattr(scan_service, "DB_PATH", str(tmp_path / "scan.db"))
    monkeypatch.setattr(scan_service, "DATABASE_MD_PATH", str(tmp_path / "DATABASE.md"))
    monkeypatch.setattr(report, "write_database_md", lambda rows, cat_map, path: calls.append(("report", len(rows))))
    monkeypatch.setattr(fl_database, "build_index", lambda root: {"by_path": {}})
    monkeypatch.setattr(db, "scan_roots_as_objects", lambda conn: roots)
    monkeypatch.setattr(db, "list_scan_roots", lambda conn, enabled_only: [{"source": "builtin"}, {"source": "custom"}])
    monkeypatch.setattr(db, "ignored_plugin_host_paths", lambda conn: {"c:/vst3/ignored.vst3"})
    monkeypatch.setattr(db, "fl_cloud_host_paths", lambda conn: {"fl-cloud"})
    monkeypatch.setattr(scan_service, "pro_tools_present", lambda conn: "PT")
    monkeypatch.setattr(plugin_locations, "seed", lambda conn: None)
    monkeypatch.setattr(plugin_locations, "reconcile",
                        lambda conn, recs: calls.append(("reconcile", [r["host_path"] for r in recs])) or 0)
    monkeypatch.setattr(plugin_locations, "recover_pictures", lambda conn: calls.append(("recover",)))
    monkeypatch.setattr(scan_service, "_list_waves_shells", lambda roots, log: None)
    # VST3 factory reads (host workers) are covered by tools/tests/test_vst3_classinfo.py.
    monkeypatch.setattr(scan_service, "_read_class_info", lambda log: None)
    monkeypatch.setattr(scanner, "scan_root", lambda root: records[root.host_path])

    def store(conn, rec, fl_index, fl_cloud_paths):
        calls.append(("store", rec["host_path"], fl_cloud_paths))
        return 1, rec.get("fixed", False)

    monkeypatch.setattr(scan_service, "_store_record", store)
    monkeypatch.setattr(scan_service, "apply_aax_rule", lambda conn, present: calls.append(("aax", present)))
    monkeypatch.setattr(db, "quarantined_host_paths", lambda conn: {"C:/Q/q.vst3"})
    monkeypatch.setattr(metadata_archive, "archive_missing_plugins",
                        lambda conn, keep: calls.append(("archive", sorted(keep))) or 0)
    monkeypatch.setattr(db, "remove_stale_plugins", lambda conn, keep: calls.append(("remove", sorted(keep))) or 0)
    monkeypatch.setattr(metadata_archive, "restore_plugins", lambda conn: 0)
    monkeypatch.setattr(scan_service, "analyze", lambda conn, ids, refresh, roots, log: {
        "enrich": {"filled": 3, "ambiguous": 4}, "heuristic_tagged": 5})
    monkeypatch.setattr(db, "prune_now_cataloged_out_of_scope", lambda conn: 0)
    monkeypatch.setattr(db, "known_plugin_host_paths", lambda conn: state["known"])
    monkeypatch.setattr(db, "list_ignored_scan_folders", lambda conn: [{"host_path": "C:/Ignored"}])

    def full(known_roots, ignored_folders):
        calls.append(("full_scan", sorted(known_roots), sorted(ignored_folders)))
        return iter(state["full"])

    monkeypatch.setattr(full_scan, "scan_full_c", full)
    monkeypatch.setattr(db, "upsert_out_of_scope", lambda conn, *a: calls.append(("oos", *a)))
    for name in ("restore_vendors", "archive_unused_vendors", "restore_categories", "archive_unused_categories"):
        monkeypatch.setattr(metadata_archive, name, lambda conn: None)
    monkeypatch.setattr(db, "prune_unused_reference", lambda conn: None)
    monkeypatch.setattr(scan_service, "suggest_obsolete", lambda conn: False)
    return SimpleNamespace(calls=calls, logs=logs, state=state, run=lambda full=False: scan_service._run_scan(logs.append, full))


def test_run_scan_store_loop_counts_logs_and_keep_sets(scan):
    summary = scan.run()
    assert [c for c in scan.calls if c[0] == "store"] == [
        ("store", "C:/VST3/A.vst3", {"fl-cloud"}), ("store", "C:/VST3/B.vst3", {"fl-cloud"}),
        ("store", "C:/CLAP/C.clap", {"fl-cloud"})]
    assert ("reconcile", ["C:/VST3/A.vst3", "C:/VST3/B.vst3", "C:/CLAP/C.clap"]) in scan.calls
    keep = ["C:/CLAP/C.clap", "C:/Q/q.vst3", "C:/VST3/A.vst3", "C:/VST3/B.vst3"]
    assert ("archive", keep) in scan.calls and ("remove", keep) in scan.calls
    order = [c[0] for c in scan.calls if c[0] in ("store", "aax", "recover", "archive", "remove", "full_scan", "report")]
    assert order == ["store", "store", "store", "aax", "recover", "archive", "remove", "report"]
    assert ("aax", "PT") in scan.calls
    assert summary["found"] == 3 and summary["flagged"] == 2 and summary["new"] == 0 and summary["removed"] == 0
    assert summary["per_root"] == [{"format": "VST3", "path": "C:/VST3", "count": 3},
                                   {"format": "CLAP", "path": "C:/CLAP", "count": 1}]
    assert summary["vendor_filled_research"] == 3 and summary["vendor_ambiguous"] == 4
    assert summary["category_heuristic_tagged"] == 5 and summary["vendor_filled_installer"] == 0
    logs = scan.logs
    i = logs.index("[VST3] C:/VST3: 3 plugin(s)")
    assert logs[i + 1] == "[CLAP] C:/CLAP: 1 plugin(s)"
    assert logs[i + 2] == "FL Studio cross-reference: corrected 2 plugin name(s) our own metadata got wrong"
    assert logs[i + 3] == "Skipped 1 plugin(s) the owner marked ignored (Configuration tab's \"Ignored plugins\")"
    assert "Owner-added/edited scan paths (see the Configuration tab): 1" in logs
    assert "FL Studio plugin database not mounted/found — skipping name cross-reference" in logs
    assert not any("Full C:" in line for line in logs)


def test_run_scan_without_fixes_or_ignored_logs_nothing_extra(scan, monkeypatch):
    monkeypatch.setattr(db, "ignored_plugin_host_paths", lambda conn: set())
    monkeypatch.setattr(scanner, "scan_root", lambda root: [{"host_path": root.host_path + "/x", "status": "ok"}])
    summary = scan.run()
    assert summary["found"] == 2 and summary["flagged"] == 0
    assert not any(line.startswith(("FL Studio cross-reference", "Skipped ")) for line in scan.logs)


def test_run_scan_full_c_block(scan):
    scan.state["full"] = [
        {"host_path": "C:/Known/K.dll", "name": "K", "format_guess": "VST2", "size_bytes": 1},
        {"host_path": "D:/Other/O.dll", "name": "O", "format_guess": "VST2", "size_bytes": 2},
        {"host_path": "E:/X.vst3", "name": "X", "format_guess": "VST3", "size_bytes": None},
    ]
    scan.run(full=True)
    assert ("full_scan", ["c:/clap", "c:/vst3"], ["c:/ignored"]) in scan.calls
    assert [c for c in scan.calls if c[0] == "oos"] == [("oos", "D:/Other/O.dll", "O", "VST2", 2),
                                                        ("oos", "E:/X.vst3", "X", "VST3", None)]
    start = next(i for i, line in enumerate(scan.logs) if line.startswith("\nFull C:\\ scan requested"))
    assert scan.logs[start + 1] == "Full C:\\ scan: found 2 plugin-like file(s) outside the known scan directories"
    order = [c[0] for c in scan.calls if c[0] in ("remove", "full_scan", "oos", "report")]
    assert order == ["remove", "full_scan", "oos", "oos", "report"]


# ---------------------------------------------------------------- patcher_service.transport

@pytest.fixture
def transport(monkeypatch):
    lock, calls = CheckedLock(), []

    def call(name, fail=None):
        def record(*args, **kwargs):
            assert lock.held, f"{name} ran outside the patcher lock"
            calls.append((name, args))
            if fail:
                raise fail
        return record

    player = SimpleNamespace(set_mix=call("set_mix"))
    engine = SimpleNamespace(player=player, settings={}, stop=call("stop"), _start_monitor=lambda: None,
                             broadcast_transport=lambda: None)
    monkeypatch.setattr(patcher_service, "_lock", lock)
    monkeypatch.setattr(patcher_service, "active_engine", lambda: engine)
    monkeypatch.setattr(patcher_service, "_snapshot", lambda: {"held": lock.held})
    monkeypatch.setattr(browser_audio._router, "notify", call("notify"))

    class Thread:
        def __init__(self, target, daemon):
            assert lock.held and target is engine._start_monitor and daemon is True
            calls.append(("thread", ()))

        def start(self):
            calls.append(("thread_start", ()))

    monkeypatch.setattr(patcher_service.threading, "Thread", Thread)
    return SimpleNamespace(engine=engine, calls=calls, call=call)


def test_transport_stop_order_with_and_without_monitor(transport):
    assert patcher_service.transport({"action": "stop"}) == {"held": 1}
    assert [c[0] for c in transport.calls] == ["stop", "notify"]
    transport.calls.clear()
    transport.engine.settings = {"monitor": 1}
    patcher_service.transport({"action": "stop", "source": "browser"})
    assert [c[0] for c in transport.calls] == ["stop", "thread", "thread_start", "notify"]


def test_transport_stop_failure_notifies_browser_only(transport):
    transport.engine.stop = transport.call("stop", RuntimeError("device gone"))
    with pytest.raises(HTTPException) as exc:
        patcher_service.transport({"action": "stop", "source": "browser"})
    assert exc.value.status_code == 409 and exc.value.detail == "device gone"
    assert [c[0] for c in transport.calls] == ["stop", "notify"]
    transport.calls.clear()
    with pytest.raises(HTTPException):
        patcher_service.transport({"action": "stop", "source": "audio"})
    assert [c[0] for c in transport.calls] == ["stop"]


@pytest.mark.parametrize("body,gains", [
    ({}, (1, 1)), ({"mute_source": True}, (0, 1)), ({"mute_recording": 1}, (1, 0)),
    ({"mute_source": "yes", "mute_recording": True}, (0, 0)), ({"mute_source": 0, "mute_recording": ""}, (1, 1)),
])
def test_transport_mix_gains_are_ints(transport, body, gains):
    patcher_service.transport({"action": "mix", **body})
    assert transport.calls == [("set_mix", gains)]
    assert all(type(g) is int for g in transport.calls[0][1])


# ---------------------------------------------------------------- metadata_sections.plan

@pytest.fixture
def plan_env(monkeypatch):
    calls = []
    rows = {1: {"id": 1, "name": "One", "host_path": "C:/1"}, 2: {"id": 2, "name": "Two", "host_path": "C:/Q"},
            3: {"id": 3, "name": "Three", "host_path": "C:/3"}}
    ctx = SimpleNamespace(by_id=rows, quarantined={"C:/Q"})
    monkeypatch.setattr(metadata_sections, "context",
                        lambda conn, section, want: calls.append(("context", section, want)) or ctx)
    monkeypatch.setattr(metadata_sections, "_running_local_items", lambda: calls.append(("busy",)) or {3})
    monkeypatch.setattr(metadata_sections, "capture_queued_ids", lambda: calls.append(("queued",)) or [1])
    monkeypatch.setattr(metadata_sections, "_plan_ai",
                        lambda conn, out, options: calls.append(("ai", out.verb, options)))

    def recapture(out, c, r, include_manual):
        calls.append(("recapture", r["id"], include_manual))
        out.eligible.append(r["id"])

    monkeypatch.setattr(metadata_sections, "_plan_recapture", recapture)
    monkeypatch.setattr(metadata_sections, "_shared_layout_count",
                        lambda eligible, rs: calls.append(("layouts", list(eligible))) or 7)
    return calls


def test_plan_validation_errors(plan_env):
    with pytest.raises(ValueError, match="Unknown section: nope"):
        metadata_sections.plan("CONN", "nope", "rescan", [1])
    with pytest.raises(ValueError, match="recapture isn't available in the vendor section"):
        metadata_sections.plan("CONN", "vendor", "recapture", [1])
    assert plan_env == []


@pytest.mark.parametrize("verb", ["reinvestigate", "investigate"])
def test_plan_ai_verbs_delegate_before_context(plan_env, verb):
    out = metadata_sections.plan("CONN", "vendor", verb, [9, 1], None)
    assert plan_env == [("ai", verb, {})]
    assert out.requested == [9, 1] and out.eligible == [] and out.skipped == []


def skipped(out):
    return [(s["id"], s["name"], s["reason"], s["detail"]) for s in out.skipped]


def test_plan_rescan_busy_quarantine_gone_and_order(plan_env):
    out = metadata_sections.plan("CONN", "vendor", "rescan", [3, 2, 99, 1, 1])
    assert plan_env == [("context", "vendor", set()), ("busy",)]
    assert out.eligible == [1, 1]
    assert skipped(out) == [(3, "Three", metadata_sections.SKIP_BUSY, None),
                            (2, "Two", metadata_sections.SKIP_QUARANTINE, None),
                            (99, None, metadata_sections.SKIP_GONE, None)]
    assert out.names == {3: "Three", 2: "Two", 1: "One"} and out.layout_shared == 0


def test_plan_reanalyze_ignores_quarantine(plan_env):
    out = metadata_sections.plan("CONN", "type", "reanalyze", [2, 3])
    assert out.eligible == [2] and skipped(out) == [(3, "Three", metadata_sections.SKIP_BUSY, None)]


def test_plan_recapture_queued_delegation_and_layouts(plan_env):
    out = metadata_sections.plan("CONN", "pictures", "recapture", [1, 2, 3], {"include_manual": 1})
    assert plan_env == [("context", "pictures", set()), ("queued",), ("recapture", 2, True), ("recapture", 3, True),
                        ("layouts", [2, 3])]
    assert skipped(out) == [(1, "One", metadata_sections.SKIP_BUSY, None)]
    assert out.layout_shared == 7
    plan_env.clear()
    out = metadata_sections.plan("CONN", "pictures", "recapture", [3], {"share_layouts": False})
    assert plan_env == [("context", "pictures", set()), ("queued",), ("recapture", 3, False)]
    assert out.layout_shared == 0


# ---------------------------------------------------------------- playground_audio._decode

class FakeOut:
    def __init__(self, samples, channels):
        self.samples, self.channels = samples, channels

    def to_ndarray(self):
        return np.arange(self.samples * self.channels, dtype=np.float32).reshape(1, -1)


def fake_av(monkeypatch, *, frames=((0.5, 3), (1.5, 2)), flush=1, open_error=None, audio=True, sample_rate=44100,
            stream_rate=None, channels=2, layout_channels=None, duration=2_000_000, stream_duration=None,
            stream_time_base=None, codec=("Long codec", "c"), fmt=("Long fmt", "f"), bit_rate=0, hook=None):
    seen = SimpleNamespace(resamplers=[], closed=0, progress=[])
    ctx = SimpleNamespace(sample_rate=sample_rate, channels=channels,
                          layout=SimpleNamespace(nb_channels=layout_channels) if layout_channels is not None else None,
                          codec=SimpleNamespace(long_name=codec[0], name=codec[1]) if codec else None)
    stream = SimpleNamespace(codec_context=ctx, rate=stream_rate, duration=stream_duration, time_base=stream_time_base)

    class Resampler:
        def __init__(self, format, layout, rate):
            seen.resamplers.append((format, layout, rate))
            self.channels = 1 if layout == "mono" else 2

        def resample(self, frame):
            seen.progress.append(pa._state["progress"])
            if frame is None:
                return [FakeOut(flush, self.channels)] if flush else []
            if hook:
                hook(frame)
            return [FakeOut(frame.samples, self.channels)]

    class Container:
        streams = SimpleNamespace(audio=[stream] if audio else [])
        format = SimpleNamespace(long_name=fmt[0], name=fmt[1])

        def __init__(self):
            self.duration, self.bit_rate = duration, bit_rate

        def decode(self, s):
            assert s is stream
            for t, n in frames:
                yield SimpleNamespace(time=t, samples=n)

        def close(self):
            seen.closed += 1

    def open_(path):
        if open_error:
            raise open_error
        return Container()

    monkeypatch.setitem(sys.modules, "av", SimpleNamespace(open=open_, AudioResampler=Resampler, time_base=1_000_000))
    return seen


@pytest.fixture
def decode(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(pa, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(pa, "_state", {"status": "decoding", "error": "", "progress": 0.0, "token": None,
                                       "info": None, "version": 4})
    monkeypatch.setattr(pa, "_job", {"token": "tok", "cancel": None})
    monkeypatch.setattr(pa, "_source", None)
    monkeypatch.setattr(pa, "_save_state", lambda: calls.append(("save", pa._state["status"])))
    monkeypatch.setattr(pa, "_cleanup", lambda keep, reset=False: calls.append(("cleanup", keep)))

    class Track:
        def __init__(self, path, layout):
            self.path, self.layout = path, layout

        def build(self):
            calls.append(("build", self.layout["frames"], self.layout["channels"], self.layout["rate"]))

        def info(self):
            return {"frames": self.layout["frames"]}

    monkeypatch.setattr(pa, "_Track", Track)
    src = tmp_path / "in.mp3"
    src.write_bytes(b"12345")

    def run(cancel=None):
        pa._decode("tok", str(src), cancel or threading.Event())

    return SimpleNamespace(calls=calls, run=run, src=src, final=lambda: pa._source_path("tok"))


def test_decode_success_writes_wav_progress_info_and_publishes(decode, monkeypatch):
    seen = fake_av(monkeypatch)
    decode.run()
    final = decode.final()
    assert final.exists() and not final.with_suffix(".part").exists()
    data = final.read_bytes()
    channels, rate = struct.unpack_from("<HI", data, 22)
    assert (channels, rate) == (2, 44100)
    assert (len(data) - 4 * 2 * 6) > 0 and seen.resamplers == [("flt", "stereo", 44100)]
    assert seen.progress == [0.0, 0.25, 0.75]      # progress is written after each frame, capped at .97
    assert seen.closed == 1
    st = pa._state
    assert st["status"] == "ready" and st["progress"] == 1.0 and st["token"] == "tok" and st["version"] == 5
    info = dict(st["info"])
    assert info.pop("decode_s") >= 0
    assert info == {"format": "Long fmt", "codec": "Long codec", "source_rate": 44100, "source_channels": 2,
                    "bit_rate": None, "size": 5, "frames": 6}
    assert isinstance(pa._source, pa._Track)
    assert decode.calls == [("build", 6, 2, 44100), ("save", "ready"), ("cleanup", {final.name})]


def test_decode_fallbacks_for_rate_channels_duration_names(decode, monkeypatch):
    seen = fake_av(monkeypatch, sample_rate=0, stream_rate=22050, channels=0, layout_channels=1, duration=0,
                   stream_duration=8, stream_time_base=0.25, codec=None, fmt=(None, "wav"), bit_rate=128000,
                   frames=((1.0, 4), (None, 4), (3.0, 4)), flush=0)
    decode.run()
    assert seen.resamplers == [("flt", "mono", 22050)]
    assert seen.progress == [0.0, 0.5, 0.5, 0.97]   # duration 2.0 from the stream; None time skipped
    info = pa._state["info"]
    assert (info["format"], info["codec"], info["source_channels"], info["bit_rate"]) == ("wav", "", 1, 128000)
    assert info["frames"] == 12


def test_decode_without_duration_never_reports_progress(decode, monkeypatch):
    seen = fake_av(monkeypatch, duration=0, channels=0)
    decode.run()
    assert seen.progress == [0.0, 0.0, 0.0] and pa._state["status"] == "ready"
    assert pa._state["info"]["source_channels"] == 2


@pytest.mark.parametrize("kwargs,message,closed", [
    ({"open_error": OSError("nope")}, "FFmpeg can't read this file (nope)", 0),
    ({"audio": False}, "This file has no audio.", 1),
    ({"sample_rate": 0, "stream_rate": None}, "FFmpeg couldn't tell this file's sample rate.", 1),
    ({"frames": (), "flush": 0}, "FFmpeg found no audio samples in this file.", 1),
])
def test_decode_errors_set_state_and_remove_part(decode, monkeypatch, kwargs, message, closed):
    seen = fake_av(monkeypatch, **kwargs)
    decode.run()
    assert pa._state["status"] == "error" and pa._state["error"] == message and pa._state["progress"] == 0.0
    assert seen.closed == closed
    assert not decode.final().exists() and not decode.final().with_suffix(".part").exists()
    assert decode.calls == [] and pa._source is None


def test_decode_too_long(decode, monkeypatch):
    fake_av(monkeypatch)
    monkeypatch.setattr(pa, "MAX_DATA_BYTES", 20)
    decode.run()
    assert pa._state["error"] == "This file is too long for the Audio tab (more than 4 GB once decoded)."


def test_decode_cancelled_removes_files_and_leaves_state(decode, monkeypatch):
    cancel = threading.Event()
    fake_av(monkeypatch, hook=lambda frame: cancel.set())
    decode.run(cancel)
    # Cancellation is checked before resampling each frame; the frame that sets it
    # still writes its samples and progress before the next iteration notices it.
    assert pa._state["status"] == "decoding" and pa._state["progress"] == 0.25
    assert not decode.final().exists() and not decode.final().with_suffix(".part").exists()


def test_decode_superseded_token_is_cancelled_without_error(decode, monkeypatch):
    fake_av(monkeypatch, hook=lambda frame: pa._job.update(token="other"))
    decode.run()
    # Progress is not written for another token; the finished file is discarded at publish.
    assert pa._state["status"] == "decoding" and pa._state["progress"] == 0.0
    assert not decode.final().exists() and decode.calls == [("build", 6, 2, 44100)]


def test_decode_error_for_old_token_leaves_state(decode, monkeypatch):
    def hook(frame):
        pa._job.update(token="other")
        raise RuntimeError("")
    fake_av(monkeypatch, hook=hook)
    decode.run()
    assert pa._state["status"] == "decoding" and pa._state["error"] == ""
    pa._job.update(token="tok")
    fake_av(monkeypatch, hook=lambda frame: (_ for _ in ()).throw(RuntimeError()))
    decode.run()
    assert pa._state["error"] == "RuntimeError"     # empty message: the class name


