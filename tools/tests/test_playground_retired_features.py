"""Retired Playground controls must not leave callable feature routes behind."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def test_tempo_and_page_clock_routes_are_removed():
    from app import web

    paths = {route.path for route in web.app.routes}
    assert "/api/playground/tempo" not in paths
    assert "/api/playground/transport" not in paths
    assert "/api/plugins/{plugin_id}/host/audition" not in paths
    assert "/api/playground/patcher/transport" in paths


def test_fl_index_routes_keep_indexing_without_native_pack_cache(monkeypatch):
    from app import fl_index, web

    status = {"state": "current", "plugins": 4, "groups": 2}
    calls = []
    monkeypatch.setattr(fl_index, "status", lambda: status)
    monkeypatch.setattr(fl_index, "start", lambda **kw: calls.append(kw) or status)
    assert web.fl_index_status() == status
    assert web.fl_index_start() == status
    assert calls == [{"force": True, "database": web.DB_PATH}]
