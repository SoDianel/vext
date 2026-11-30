"""Actions > Cleanup > AAX plugins: the "I don't use Pro Tools" switch (Configuration > DAWs > Pro Tools,
setting suggest_quarantine_aax) lists every AAX plugin so all of them can be proposed for quarantine.

Everything runs in a temporary catalog. Routes are copied into a bare FastAPI app (the
tools/tests/test_wave6_core_web.py pattern), so no token/host middleware runs and the real VEXT data is
never touched (the module under test is pointed at a temp database).

Run:  .venv-native\\Scripts\\python.exe -m pytest tools/tests/test_aax_cleanup.py -q
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.setdefault("VEXT_ROOT", tempfile.mkdtemp(prefix="vext-aax-test-"))  # before app.config is imported

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db, scan_service, web


def route_client(*paths):
    app = FastAPI()
    for route in web.app.routes:
        if getattr(route, "path", "") in paths:
            app.router.routes.append(route)
    return TestClient(app, base_url="http://127.0.0.1")


def P(name, fmt="VST3", **kw):
    return {"name": name, "format": fmt, "host_path": kw.pop("host_path", f"C:/p/{name}.{fmt.lower()}"), **kw}


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    path = str(tmp_path / "aax.db")
    db.init_db(path)
    monkeypatch.setattr(web, "DB_PATH", path)
    monkeypatch.setattr(scan_service, "DB_PATH", path)
    # Pro Tools is NOT installed here: the library hides AAX, the cleanup list must not depend on that.
    monkeypatch.setattr(scan_service, "pro_tools_present", lambda conn: False)

    def add(*plugins):
        with db.connect(path) as conn:
            for p in plugins:
                row = {"normalized_name": p["name"].lower(), "scanned_at": "now", "status": "ok", **p}
                conn.execute(f"INSERT INTO plugins({','.join(row)}) VALUES({','.join('?' for _ in row)})",
                             tuple(row.values()))
            conn.commit()

    def setting(value):
        with db.connect(path) as conn:
            db.set_setting(conn, "suggest_quarantine_aax", value)
            conn.commit()

    return path, add, setting


def ids(rows):
    return sorted(r["name"] for r in rows)


def test_the_setting_is_off_by_default_and_only_accepts_0_or_1():
    assert web._SETTINGS_DEFAULTS["suggest_quarantine_aax"] == "0"
    assert web._SETTING_CHOICES["suggest_quarantine_aax"] == ("0", "1")


def test_nothing_is_listed_while_the_switch_is_off(catalog):
    _, add, _ = catalog
    add(P("Channel Strip", "AAX"), P("Equalizer"))
    c = route_client("/api/aax-cleanup")
    assert c.get("/api/aax-cleanup").json() == []


def test_every_aax_plugin_is_listed_once_it_is_on_even_though_the_library_hides_aax(catalog):
    _, add, setting = catalog
    add(P("Channel Strip", "AAX"), P("Down Mixer", "AAX"), P("Equalizer"), P("Equalizer", "CLAP"))
    setting("1")
    rows = route_client("/api/aax-cleanup").get("/api/aax-cleanup").json()
    assert ids(rows) == ["Channel Strip", "Down Mixer"]
    assert all(r["format"] == "AAX" and r["action_status"] is None for r in rows)
    assert all("Pro Tools" in r["reason"] for r in rows)


def test_an_unorganizable_fl_cloud_plugin_is_never_listed(catalog):
    _, add, setting = catalog
    add(P("Pinned", "AAX", fl_cloud=1), P("Loose", "AAX"))
    setting("1")
    assert ids(route_client("/api/aax-cleanup").get("/api/aax-cleanup").json()) == ["Loose"]


def test_a_plugin_with_a_pending_proposal_is_listed_with_its_status(catalog):
    path, add, setting = catalog
    add(P("Channel Strip", "AAX"), P("Down Mixer", "AAX"))
    setting("1")
    with db.connect(path) as conn:
        pid = conn.execute("SELECT id FROM plugins WHERE name='Down Mixer'").fetchone()[0]
        db.create_action(conn, pid, "quarantine", web.AAX_CLEANUP_REASON)
        conn.commit()
    by_name = {r["name"]: r for r in route_client("/api/aax-cleanup").get("/api/aax-cleanup").json()}
    assert by_name["Channel Strip"]["action_status"] is None
    assert by_name["Down Mixer"]["action_status"]["applied"] is False
    assert by_name["Down Mixer"]["action_status"]["action"] == "quarantine"


def test_what_is_already_in_quarantine_is_not_listed_again(catalog):
    path, add, setting = catalog
    add(P("Channel Strip", "AAX"), P("Down Mixer", "AAX"))
    setting("1")
    with db.connect(path) as conn:
        pid = conn.execute("SELECT id FROM plugins WHERE name='Down Mixer'").fetchone()[0]
        action = db.create_action(conn, pid, "quarantine", web.AAX_CLEANUP_REASON)
        db.mark_action_applied(conn, action, new_host_path=None)   # moved to quarantine
        conn.commit()
    assert ids(route_client("/api/aax-cleanup").get("/api/aax-cleanup").json()) == ["Channel Strip"]


def test_the_cleanup_count_in_stats_follows_the_list(catalog):
    _, add, setting = catalog
    add(P("Channel Strip", "AAX"), P("Down Mixer", "AAX"))
    client = route_client("/api/stats")
    assert client.get("/api/stats").json()["aax_cleanup"] == 0
    setting("1")
    assert client.get("/api/stats").json()["aax_cleanup"] == 2


def test_the_switch_is_saved_through_the_settings_endpoint(catalog):
    client = route_client("/api/settings/{key}")
    assert client.put("/api/settings/suggest_quarantine_aax", json={"value": "1"}).status_code == 200
    assert client.put("/api/settings/suggest_quarantine_aax", json={"value": "yes"}).status_code == 400
    path, _, _ = catalog
    with db.connect(path) as conn:
        assert db.get_setting(conn, "suggest_quarantine_aax", "0") == "1"
