"""Characterization of core app/web.py route handlers.

Pins current behavior of dashboard, list_plugins, analysis_stream, apply_plugin_research and
settings_update. Routes are copied into a bare
FastAPI app (the tools/tests/test_patcher_audio_routes.py pattern) so no token/host middleware runs.
"""
import json
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import analysis_tap, audio_setup, db, pictures, plugin_host, plugin_watch, review, scan_service, security, web


def route_client(*paths):
    app = FastAPI()
    for route in web.app.routes:
        if getattr(route, "path", "") in paths:
            app.router.routes.append(route)
    return TestClient(app, base_url="http://127.0.0.1")


def make_db(tmp_path, monkeypatch, plugins=(), loads=(), scans=()):
    path = str(tmp_path / "wave6.db")
    db.init_db(path)
    with db.connect(path) as conn:
        for p in plugins:
            row = {"normalized_name": p["name"].lower(), "scanned_at": "now", **p}
            cols = ",".join(row)
            conn.execute(f"INSERT INTO plugins({cols}) VALUES({','.join('?' for _ in row)})", tuple(row.values()))
        for host_path, loaded_at in loads:
            conn.execute("INSERT INTO plugin_loads(host_path, loaded_at) VALUES(?, ?)", (host_path, loaded_at))
        for finished in scans:
            conn.execute("INSERT INTO scans(started_at, finished_at) VALUES('s', ?)", (finished,))
    monkeypatch.setattr(web, "DB_PATH", path)
    monkeypatch.setattr(scan_service, "pro_tools_present", lambda conn: False)
    return path


def P(name, fmt="VST3", **kw):
    return {"name": name, "format": fmt, "host_path": kw.pop("host_path", f"C:/p/{name}.{fmt.lower()}"), **kw}


# ---------------------------------------------------------------- dashboard

def test_dashboard_usage_tallies_categories_and_health(tmp_path, monkeypatch):
    plugins = [
        P("Alpha", "VST3", vendor="Acme", plugin_type="effect", bitness=64, size_bytes=100, status="ok"),
        P("beta", "VST3", vendor="Acme", plugin_type="unknown", bitness=32, size_bytes=50, status="needs_review"),
        P("Gamma", "CLAP", vendor=None, vendor_note="two vendors", bitness=None, size_bytes=7, fl_detected=1),
        P("Delta", "VST2", vendor="Zed", plugin_type="instrument", bitness=64, size_bytes=None, fl_cloud=1),
    ]
    loads = [
        # Two path spellings of Alpha merge (casefold); old loads count only to the total.
        ("C:/p/Alpha.vst3", "2000-01-01 00:00:00"), ("c:/P/ALPHA.VST3", "2099-01-01 00:00:00"),
        ("C:/p/beta.vst3", "2099-01-02 00:00:00"), ("C:/p/beta.vst3", "2099-01-03 00:00:00"),
        ("C:/p/Gamma.clap", "2000-02-02 00:00:00"),
        ("C:/gone/Missing.vst3", "2099-01-01 00:00:00"),   # not in the catalog: ignored
    ]
    make_db(tmp_path, monkeypatch, plugins, loads, scans=["2026-01-01T00:00:00", "2026-02-02T00:00:00"])
    monkeypatch.setattr(web, "_fl_studio_info", lambda conn: {"fl_studio_installed": True})
    monkeypatch.setattr(web, "_superseded", lambda conn, rows: [1, 2])
    monkeypatch.setattr(web, "_hostable_rows", lambda rows, q: [r for r in rows if r["format"] != "CLAP"])
    monkeypatch.setattr(web, "_is_unorganized", lambda r, roots: r["name"] == "Delta")
    monkeypatch.setattr(review, "_is_member", lambda kind, r, cat_ids: kind == "vendor" and not r["vendor"])
    monkeypatch.setattr(plugin_host, "image_path", lambda p: str(tmp_path / ("yes.png" if "Alpha" in p else "no.png")))
    (tmp_path / "yes.png").write_bytes(b"x")
    monkeypatch.setattr(db, "category_tags_by_plugin", lambda conn: {
        1: [("Delay", "delay", "manual"), ("EQ", "eq", "curated")], 2: [("eq", "eq2", "x")], 4: [("Delay", "d", "m")]})

    got = route_client("/api/dashboard").get("/api/dashboard").json()

    assert got["total"] == 4
    assert got["total_size_bytes"] == 157
    assert got["last_scan_at"] == "2026-02-02T00:00:00"
    assert got["vendors_total"] == 2
    assert got["by_format"] == [{"format": "VST3", "count": 2, "size_bytes": 150},
                                {"format": "CLAP", "count": 1, "size_bytes": 7},
                                {"format": "VST2", "count": 1, "size_bytes": 0}]
    assert got["by_type"] == [{"type": "unknown", "count": 2}, {"type": "effect", "count": 1},
                              {"type": "instrument", "count": 1}]
    # Ties sort by lower-cased name, then insertion: "EQ" before "eq" is not guaranteed by key,
    # so only the stable result of the current code is pinned.
    assert got["by_category"] == [{"name": "Delay", "count": 2}, {"name": "EQ", "count": 1}, {"name": "eq", "count": 1}]
    assert got["by_vendor"] == [{"name": "Acme", "count": 2, "size_bytes": 150}, {"name": "Zed", "count": 1, "size_bytes": 0}]
    assert got["by_bitness"] == {"64": 2, "32": 1, "unknown": 1}
    assert got["health"] == {"flagged": 1, "missing_vendor": 1, "inferred_vendor": 0, "ambiguous_vendor": 1,
                             "missing_type": 0, "without_categories": 0, "missing_links": 0,
                             "dedup_candidates": 2, "unorganized": 1}
    assert got["queue"] == {"pending_actions": 0, "quarantined": 0, "quarantine_size_bytes": 0}
    assert got["fl"] == {"installed": True, "detected": 1, "fl_cloud": 1}
    assert got["playground"] == {"hostable": 3, "with_image": 1, "catalog": 4}
    assert got["out_of_scope"] == 0
    usage = got["usage"]
    assert usage["total"] == 5 and usage["week"] == 3
    assert usage["top"] == [
        {"name": "Alpha", "format": "VST3", "count": 2, "week": 1, "last_at": "2099-01-01 00:00:00"},
        {"name": "beta", "format": "VST3", "count": 2, "week": 2, "last_at": "2099-01-03 00:00:00"},
        {"name": "Gamma", "format": "CLAP", "count": 1, "week": 0, "last_at": "2000-02-02 00:00:00"},
    ]
    assert [r["name"] for r in usage["top_week"]] == ["beta", "Alpha"]


def test_dashboard_empty_catalog(tmp_path, monkeypatch):
    make_db(tmp_path, monkeypatch)
    monkeypatch.setattr(web, "_fl_studio_info", lambda conn: {"fl_studio_installed": False})
    got = route_client("/api/dashboard").get("/api/dashboard").json()
    assert got["total"] == 0 and got["last_scan_at"] is None
    assert got["by_format"] == [] and got["by_vendor"] == [] and got["by_category"] == []
    assert got["by_bitness"] == {"64": 0, "32": 0, "unknown": 0}
    assert got["usage"] == {"total": 0, "week": 0, "top": [], "top_week": []}


# ---------------------------------------------------------------- list_plugins

LIST_PLUGINS = [
    P("Alpha", "VST3", vendor="Acme", status="ok", vendor_source="moduleinfo", plugin_type="effect", fl_detected=1),
    P("Beta", "VST2", vendor="Other", status="needs_review", vendor_source="inferred", plugin_type="instrument"),
    P("Gamma acme", "CLAP", vendor=None, status="ok", plugin_type=None, fl_cloud=1),
    P("Delta", "VST3", vendor="Acme", status="ok", plugin_type="effect"),
]


@pytest.fixture
def plugins_client(tmp_path, monkeypatch):
    make_db(tmp_path, monkeypatch, LIST_PLUGINS)
    monkeypatch.setattr(pictures, "picture_index", lambda: {"C:/p/Alpha.vst3": 11, "C:/p/Delta.vst3": 22})
    monkeypatch.setattr(pictures, "picture_stamp", lambda path, pics: pics.get(path))
    monkeypatch.setattr(db, "category_tags_by_plugin", lambda conn: {1: [("Delay", "delay", "manual")],
                                                                      2: [("EQ", "eq", "curated")]})
    monkeypatch.setattr(db, "active_actions_by_plugin", lambda conn: {
        2: {"id": 9, "action": "quarantine", "applied": 0, "reason": "old"}})
    c = route_client("/api/plugins")
    return lambda **params: [d["name"] for d in c.get("/api/plugins", params=params).json()]


@pytest.mark.parametrize("params,names", [
    ({}, ["Alpha", "Beta", "Delta", "Gamma acme"]),
    ({"q": "  ACME "}, ["Alpha", "Delta", "Gamma acme"]),      # name or vendor, case-insensitive, stripped
    ({"vendor": ["Acme", "Other"]}, ["Alpha", "Beta", "Delta"]),
    ({"vendor": [""]}, ["Gamma acme"]),                         # None vendor matches ""
    ({"format": ["CLAP", "VST2"]}, ["Beta", "Gamma acme"]),
    ({"status": "needs_review"}, ["Beta"]),
    ({"vendor_source": "inferred"}, ["Beta"]),
    ({"vendor_source": "nope"}, []),
    ({"plugin_type": ["effect"]}, ["Alpha", "Delta"]),
    ({"plugin_type": [""]}, ["Gamma acme"]),
    ({"fl": "marked"}, ["Alpha"]),
    ({"fl": "unmarked"}, ["Beta", "Delta", "Gamma acme"]),
    ({"fl": "fl_cloud"}, ["Gamma acme"]),
    ({"fl": "other"}, ["Alpha", "Beta", "Delta", "Gamma acme"]),
    ({"tag": ["picture"]}, ["Alpha", "Delta"]),
    ({"tag": ["-picture"]}, ["Beta", "Gamma acme"]),
    ({"tag": ["picture", "-pending"]}, ["Alpha", "Delta"]),
    ({"tag": ["pending"]}, ["Beta"]),
    ({"tag": ["unknown-tag"]}, ["Alpha", "Beta", "Delta", "Gamma acme"]),   # unknown tags ignored
    ({"category": ["Delay"]}, ["Alpha"]),
    ({"category": [""]}, ["Delta", "Gamma acme"]),              # "(No category)" bucket
    ({"category": ["", "EQ"]}, ["Beta", "Delta", "Gamma acme"]),
    ({"vendor": ["Acme"], "fl": "unmarked", "tag": ["picture"]}, ["Delta"]),
])
def test_list_plugins_filters(plugins_client, params, names):
    assert plugins_client(**params) == names


def test_list_plugins_row_fields(tmp_path, monkeypatch, plugins_client):
    c = route_client("/api/plugins")
    rows = {d["name"]: d for d in c.get("/api/plugins").json()}
    assert rows["Alpha"]["categories"] == [{"name": "Delay", "slug": "delay", "source": "manual"}]
    assert rows["Alpha"]["image_stamp"] == 11 and rows["Alpha"]["has_image"] is True
    assert rows["Beta"]["image_stamp"] is None and rows["Beta"]["has_image"] is False
    assert rows["Beta"]["action_status"] == {"action_id": 9, "action": "quarantine", "applied": False, "reason": "old"}
    assert rows["Alpha"]["action_status"] is None
    assert all(r["size_shared_with"] == 1 for r in rows.values())


# ---------------------------------------------------------------- analysis_stream

class Reader:
    def __init__(self, data_lens):
        self.calls, self.data_lens = [], list(data_lens)

    def read(self, gen, end, frames, newest):
        self.calls.append((gen, end, frames, newest))
        n = self.data_lens.pop(0) if self.data_lens else 0
        return (f"g{len(self.calls)}", 0, 0, 0, 100 * len(self.calls), 0, [0.0] * n)


def test_analysis_stream_refuses_bad_token(monkeypatch):
    calls = []
    monkeypatch.setattr(security, "token_ok", lambda token: False)
    monkeypatch.setattr(analysis_tap, "client_added", lambda: calls.append("added"))
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect) as info:
        with route_client("/api/analysis/stream").websocket_connect("/api/analysis/stream?token=x"):
            pass
    assert info.value.code == 1008 and calls == []


def test_analysis_stream_cursor_frames_status_and_cleanup(monkeypatch):
    events = []
    a, b = Reader([3, 0, 2]), Reader([1])
    picks = [(a,), (a,), (b,), (None,), (a,)]
    monkeypatch.setattr(security, "token_ok", lambda token: token == "ok")
    monkeypatch.setattr(analysis_tap, "client_added", lambda: events.append("added"))
    monkeypatch.setattr(analysis_tap, "client_removed", lambda: events.append("removed"))
    monkeypatch.setattr(analysis_tap, "pick", lambda: picks.pop(0) if picks else (None,))
    statuses = iter(["s1", "s1", "s2", "s2", "s2"])
    monkeypatch.setattr(analysis_tap, "status", lambda picked: next(statuses, "s2"))
    monkeypatch.setattr(analysis_tap, "pack_frame", lambda *got: json.dumps([got[0], got[4], len(got[6])]).encode())
    monkeypatch.setattr(web, "ANALYSIS_POLL_S", 0)
    with route_client("/api/analysis/stream").websocket_connect("/api/analysis/stream?token=ok") as ws:
        assert json.loads(ws.receive_bytes()) == ["g1", 100, 3]           # a: fresh cursor
        assert ws.receive_json() == {"status": "s1"}
        # pick 2: a again, zero-length data -> no bytes; status unchanged and <1 s -> no json
        assert json.loads(ws.receive_bytes()) == ["g1", 100, 1]           # pick 3: b (new producer)
        assert ws.receive_json() == {"status": "s2"}
        # pick 4: None -> no read; pick 5: a again, but the cursor is b's, so a reads fresh.
        assert json.loads(ws.receive_bytes()) == ["g3", 300, 2]
    deadline = time.monotonic() + 5
    while "removed" not in events and time.monotonic() < deadline:
        time.sleep(.01)
    assert events == ["added", "removed"]
    # a: first read fresh, second continues from its own cursor, third after b resets to fresh.
    assert a.calls[:3] == [(None, 0, web.ANALYSIS_FRAMES, True), ("g1", 100, web.ANALYSIS_FRAMES, True),
                           (None, 0, web.ANALYSIS_FRAMES, True)]
    assert b.calls[0] == (None, 0, web.ANALYSIS_FRAMES, True)


# ---------------------------------------------------------------- apply_plugin_research

@pytest.fixture
def research(monkeypatch):
    calls = []
    state = {"plugin": {"id": 5}, "vendor_info": None, "update_error": None, "secondary_error": None}
    monkeypatch.setattr(db, "connect", lambda path: nullcontext("CONN"))
    monkeypatch.setattr(db, "get_plugin", lambda conn, pid: state["plugin"])

    def update(conn, pid, fields):
        calls.append(("update", pid, fields))
        if state["update_error"]:
            raise ValueError(state["update_error"])

    def secondary(conn, pid, names, source):
        calls.append(("secondary", pid, names, source))
        if state["secondary_error"]:
            raise ValueError(state["secondary_error"])

    monkeypatch.setattr(db, "update_plugin_manual", update)
    monkeypatch.setattr(db, "set_plugin_categories_manual", lambda conn, pid, c: calls.append(("categories", pid, c)))
    monkeypatch.setattr(db, "get_vendor_info", lambda conn, v: calls.append(("vendor_info", v)) or state["vendor_info"])
    monkeypatch.setattr(db, "upsert_vendor_reference", lambda conn, *a: calls.append(("upsert_vendor", *a)))
    monkeypatch.setattr(db, "set_secondary_vendors", secondary)
    monkeypatch.setattr(db, "sync_plugin_vendor_info", lambda conn: calls.append(("sync",)))
    monkeypatch.setattr(db, "delete_enrichment_suggestion", lambda conn, pid: calls.append(("delete_suggestion", pid)))
    c = route_client("/api/plugins/{plugin_id}/research/apply")
    return SimpleNamespace(calls=calls, state=state,
                           post=lambda body, pid=5: c.post(f"/api/plugins/{pid}/research/apply", json=body))


def test_research_apply_full_order_and_vendor_merge(research):
    research.state["vendor_info"] = {"url": "https://old", "status": "down", "status_note": "old note"}
    r = research.post({"vendor": "Acme", "plugin_type": "effect", "description_es": "hola",
                       "store_url": " https://shop ", "categories": ["eq"], "vendor_status_note": "new note",
                       "secondary_vendors": ["B"]})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert research.calls == [
        ("update", 5, {"vendor": "Acme", "plugin_type": "effect", "description_es": "hola", "store_url": "https://shop"}),
        ("categories", 5, ["eq"]),
        ("vendor_info", "Acme"),
        ("upsert_vendor", "Acme", "https://old", "down", "new note"),
        ("secondary", 5, ["B"], "research"),
        ("sync",), ("delete_suggestion", 5),
    ]


def test_research_apply_vendor_without_reference_fields_and_missing_info(research):
    assert research.post({"vendor": "Acme"}).status_code == 200
    assert ("vendor_info", "Acme") not in research.calls
    research.calls.clear()
    assert research.post({"vendor": "Acme", "vendor_url": "https://new", "vendor_status": "active"}).status_code == 200
    assert research.calls[1:3] == [("vendor_info", "Acme"), ("upsert_vendor", "Acme", "https://new", "active", None)]
    research.calls.clear()
    # No vendor name: reference fields are ignored; empty body touches only sync/delete.
    assert research.post({"vendor_url": "https://x"}).status_code == 200
    assert research.calls == [("sync",), ("delete_suggestion", 5)]


def test_research_apply_errors(research):
    r = research.post({"vendor_status": "bogus"})
    assert r.status_code == 400 and r.json()["detail"] == "vendor_status must be one of: active, deprecated, down"
    r = research.post({"store_url": "ftp://x"})
    assert r.status_code == 400 and r.json()["detail"] == "The store link must start with http:// or https://"
    research.state["update_error"] = "bad type"
    r = research.post({"plugin_type": "zzz", "categories": ["eq"]})
    assert r.status_code == 400 and r.json()["detail"] == "bad type"
    assert ("categories", 5, ["eq"]) not in research.calls
    research.state["update_error"] = None
    research.state["secondary_error"] = "too many"
    research.calls.clear()
    r = research.post({"secondary_vendors": []})
    assert r.status_code == 400 and r.json()["detail"] == "too many"
    assert research.calls == [("secondary", 5, [], "research")]
    research.state["plugin"] = None
    r = research.post({})
    assert r.status_code == 404 and r.json()["detail"] == web.NOT_FOUND_MESSAGE


# ---------------------------------------------------------------- settings_update

@pytest.fixture
def settings(tmp_path, monkeypatch):
    make_db(tmp_path, monkeypatch)
    calls = []

    class FakeThread:
        def __init__(self, target, daemon):
            self.target = target
            calls.append(("thread", target.__name__, daemon))

        def start(self):
            calls.append(("start", self.target.__name__))

    monkeypatch.setattr(web.threading, "Thread", FakeThread)
    monkeypatch.setattr(plugin_watch, "reload", lambda: calls.append(("watch_reload",)))
    monkeypatch.setattr(plugin_host, "forget_memory_failures", lambda: calls.append(("forget",)))
    monkeypatch.setattr(web.midi_watch, "poke", lambda: calls.append(("poke",)))
    monkeypatch.setattr(scan_service, "apply_aax_rule", lambda conn, present: calls.append(("aax", present)))
    monkeypatch.setattr(scan_service, "pro_tools_present", lambda conn: "PT")
    c = route_client("/api/settings/{key}")

    def put(key, value):
        return c.put(f"/api/settings/{key}", json={"value": value})

    def stored(key):
        with db.connect(web.DB_PATH) as conn:
            return db.get_setting(conn, key, None)

    return SimpleNamespace(put=put, calls=calls, stored=stored, tmp=tmp_path)


def detail(r):
    return r.status_code, r.json().get("detail")


def test_settings_basic_validation(settings):
    assert detail(settings.put("nope", "1")) == (404, "unknown setting")
    assert detail(settings.put("ai_concurrency", "   ")) == (400, "value can't be empty")
    assert detail(settings.put("visual_effects", "loud")) == (400, "visual_effects must be one of: auto, on, off")
    r = settings.put("visual_effects", " on ")
    assert r.status_code == 200 and r.json() == {"ok": True} and settings.stored("visual_effects") == "on"
    assert settings.calls == []


def test_settings_audio_output_device(settings, monkeypatch):
    monkeypatch.setattr(audio_setup, "device_known", lambda v: (_ for _ in ()).throw(OSError("boom")))
    assert detail(settings.put("audio_output_device", "Dev")) == (409, "Couldn't list the audio devices: boom")
    monkeypatch.setattr(audio_setup, "device_known", lambda v: False)
    assert detail(settings.put("audio_output_device", "Dev")) == (
        400, "That output device isn't connected. Pick one from the list.")
    monkeypatch.setattr(audio_setup, "device_known", lambda v: v == "Dev")
    assert settings.put("audio_output_device", "Dev").status_code == 200
    assert settings.calls == [("thread", "apply_audio_settings", True), ("start", "apply_audio_settings")]
    settings.calls.clear()
    # Empty value: no device lookup at all.
    monkeypatch.setattr(audio_setup, "device_known", lambda v: pytest.fail("looked up"))
    assert settings.put("audio_output_device", "").status_code == 200


@pytest.mark.parametrize("value,stored", [("", ""), ("*", "*"), ('["a", "b"]', '["a", "b"]'), ('[ ]', '[]')])
def test_settings_midi_inputs_valid(settings, value, stored):
    assert settings.put("midi_inputs", value).status_code == 200
    assert settings.stored("midi_inputs") == stored
    assert settings.calls == [("thread", "apply_midi_settings", True), ("start", "apply_midi_settings"), ("poke",)]


@pytest.mark.parametrize("value", ["nope", '{"a": 1}', '[1]', '[""]', json.dumps(["x" * 201]),
                                   json.dumps([str(i) for i in range(65)])])
def test_settings_midi_inputs_invalid(settings, value):
    assert detail(settings.put("midi_inputs", value)) == (
        400, 'midi_inputs must be "*", "" or a JSON list of MIDI input names')


def test_settings_folders(settings):
    assert detail(settings.put("pro_tools_root", str(settings.tmp))) == (
        400, "That folder has no ProTools.exe. Point it at the Pro Tools install folder.")
    (settings.tmp / "ProTools.exe").write_bytes(b"")
    assert settings.put("pro_tools_root", str(settings.tmp)).status_code == 200
    assert settings.calls == [("aax", "PT"), ("watch_reload",)]
    settings.calls.clear()
    assert settings.put("pro_tools_root", "").status_code == 200
    assert settings.calls == [("aax", "PT"), ("watch_reload",)]
    settings.calls.clear()
    assert detail(settings.put("fl_studio_root", str(settings.tmp / "missing"))) == (
        400, "That folder doesn't exist. Point it at the FL Studio install folder (the one containing Plugins\\).")
    assert settings.put("fl_studio_root", str(settings.tmp)).status_code == 200
    assert settings.calls == [("watch_reload",)]


def test_settings_quarantine_and_watch_keys(settings, monkeypatch):
    monkeypatch.setattr(db, "list_quarantined", lambda conn: [{"id": 1}])
    assert detail(settings.put("quarantine_dir", "D:/q"))[0] == 409
    assert settings.stored("quarantine_dir") is None
    monkeypatch.setattr(db, "list_quarantined", lambda conn: [])
    assert settings.put("quarantine_dir", "D:/q").status_code == 200
    for key in ("watch_plugin_folders", "fl_plugin_db_root"):
        settings.calls.clear()
        assert settings.put(key, "0" if key == "watch_plugin_folders" else "E:/fl").status_code == 200
        assert settings.calls == [("watch_reload",)]


def test_settings_memory_limit_compares_with_previous(settings):
    limits = sorted(int(g) for g in plugin_host.MEMORY_LIMITS_GB)
    default = int(plugin_host.DEFAULT_MEMORY_LIMIT_GB)
    higher = [g for g in limits if g > default]
    lower = [g for g in limits if g < default]
    if higher:
        assert settings.put("plugin_memory_limit_gb", str(higher[0])).status_code == 200
        assert settings.calls == [("forget",)]
        settings.calls.clear()
        assert settings.put("plugin_memory_limit_gb", str(higher[0])).status_code == 200
        assert settings.calls == []   # same value: not higher
    if lower:
        assert settings.put("plugin_memory_limit_gb", str(lower[0])).status_code == 200
        assert ("forget",) not in settings.calls
