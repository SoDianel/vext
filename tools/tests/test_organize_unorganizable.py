"""Actions > Organize: "Mark Unorganizable" moves a loose plugin out of the Organize list into the
Unorganizable list (GET /api/fl-cloud), and "Unmark" brings it back. Exercises the backend endpoints the
frontend buttons call (POST /api/plugins/{id}/fl-cloud, GET /api/unorganized, GET /api/fl-cloud).

Everything runs in a temporary catalog. Routes are copied into a bare FastAPI app (the
tools/tests/test_aax_cleanup.py pattern), so no token/host middleware runs and the real VEXT data is
never touched.

Run:  .venv-native\\Scripts\\python.exe -m pytest tools/tests/test_organize_unorganizable.py -q
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.setdefault("VEXT_ROOT", tempfile.mkdtemp(prefix="vext-organize-test-"))  # before app.config is imported

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import db, scan_service, web
from app.config import ScanRoot

COMMON_VST3 = "C:\\Common Files\\VST3"


def route_client(*paths):
    app = FastAPI()
    for route in web.app.routes:
        if getattr(route, "path", "") in paths:
            app.router.routes.append(route)
    return TestClient(app, base_url="http://127.0.0.1")


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    path = str(tmp_path / "organize.db")
    db.init_db(path)
    monkeypatch.setattr(web, "DB_PATH", path)
    monkeypatch.setattr(scan_service, "DB_PATH", path)
    monkeypatch.setattr(scan_service, "pro_tools_present", lambda conn: False)
    # A VST3 scan root that looks one level into vendor folders: a plugin sitting directly in it is "loose".
    root = ScanRoot(container_path=COMMON_VST3, host_path=COMMON_VST3, format="VST3",
                    default_type="effect", extensions=(".vst3",), recurse_vendor_dirs=True)
    monkeypatch.setattr(db, "scan_roots_as_objects", lambda conn: [root])

    def add(name, vendor, host_path):
        row = {"name": name, "vendor": vendor, "format": "VST3", "host_path": host_path,
               "normalized_name": name.lower(), "scanned_at": "now", "status": "ok"}
        with db.connect(path) as conn:
            conn.execute(f"INSERT INTO plugins({','.join(row)}) VALUES({','.join('?' for _ in row)})",
                         tuple(row.values()))
            conn.commit()
            return conn.execute("SELECT id FROM plugins WHERE name=?", (name,)).fetchone()[0]

    return path, add


def loose(name="Loose Synth", vendor="Acme"):
    return {"name": name, "vendor": vendor, "host_path": f"{COMMON_VST3}\\{name}.vst3"}


def names(rows):
    return sorted(r["name"] for r in rows)


def mark(client, pid, enabled=True):
    return client.post(f"/api/plugins/{pid}/fl-cloud", json={"enabled": enabled})


def test_a_loose_vendor_plugin_is_listed_in_organize_before_marking(catalog):
    _, add = catalog
    add(**loose())
    rows = route_client("/api/unorganized").get("/api/unorganized").json()
    assert names(rows) == ["Loose Synth"]
    assert rows[0]["action_status"] is None


def test_marking_moves_it_out_of_organize_and_into_the_unorganizable_list(catalog):
    _, add = catalog
    pid = add(**loose())
    client = route_client("/api/plugins/{plugin_id}/fl-cloud", "/api/unorganized", "/api/fl-cloud")
    assert mark(client, pid).json() == {"ok": True}
    assert client.get("/api/unorganized").json() == []
    pinned = client.get("/api/fl-cloud").json()
    assert names(pinned) == ["Loose Synth"]
    assert pinned[0]["vendor"] == "Acme"
    assert pinned[0]["fl_cloud"]


def test_unmarking_brings_it_back_to_organize(catalog):
    _, add = catalog
    pid = add(**loose())
    client = route_client("/api/plugins/{plugin_id}/fl-cloud", "/api/unorganized", "/api/fl-cloud")
    mark(client, pid)
    assert mark(client, pid, enabled=False).json() == {"ok": True}
    assert client.get("/api/fl-cloud").json() == []
    assert names(client.get("/api/unorganized").json()) == ["Loose Synth"]


def test_marking_is_refused_with_409_while_the_plugin_has_a_pending_action(catalog):
    path, add = catalog
    pid = add(**loose())
    with db.connect(path) as conn:
        db.create_action(conn, pid, "reorganize", "Move into a vendor subfolder")
        conn.commit()
    client = route_client("/api/plugins/{plugin_id}/fl-cloud", "/api/unorganized", "/api/fl-cloud")
    res = mark(client, pid)
    assert res.status_code == 409
    assert "pending" in res.json()["detail"]
    # Still in Organize, with its proposal status, and not pinned.
    rows = client.get("/api/unorganized").json()
    assert names(rows) == ["Loose Synth"]
    assert rows[0]["action_status"]["action"] == "reorganize"
    assert client.get("/api/fl-cloud").json() == []


def test_marking_an_unknown_plugin_is_404(catalog):
    client = route_client("/api/plugins/{plugin_id}/fl-cloud")
    assert mark(client, 999999).status_code == 404


def test_organize_multiselect_toolbars_are_in_the_served_markup():
    # The multi-select hooks that app.js wires up (no backend change, so this reads the shipped page).
    with open(os.path.join(ROOT, "app", "static", "index.html"), encoding="utf-8") as f:
        html = f.read()
    for hook in ('data-org-bar="main"', 'data-org-bar="pinned"', 'data-org-run="propose"',
                 'data-org-run="mark"', 'data-org-run="unmark"', 'data-org-all', 'data-org-clear', 'data-org-count'):
        assert hook in html, hook
    # The toolbars sit inside the Organize group, above the list they act on.
    group = html.index('data-group="organize"')
    assert group < html.index('data-org-bar="main"') < html.index('id="organize-list"')
    assert html.index('id="organize-pinned"') < html.index('data-org-bar="pinned"') < html.index('id="organize-pinned-list"')
