"""Catalog-only native formats cannot launch; FL Studio's VSTi still can."""
from types import SimpleNamespace

import pytest

from app import patcher_engine, plugin_host


@pytest.mark.parametrize("fmt", ["FL-NATIVE", "AAX"])
def test_catalog_only_format_is_unavailable_before_file_or_plugin_checks(monkeypatch, fmt):
    monkeypatch.setattr(plugin_host.os.path, "exists", lambda path: pytest.fail("inspected unhostable plugin"))
    issue = plugin_host.host_issue({"format": fmt, "host_path": "catalog-only"}, set())
    assert issue["code"] == "format" and issue["retry"] is False
    with pytest.raises(plugin_host.HostError):
        plugin_host.launch_target("catalog-only", fmt)


@pytest.mark.parametrize("fmt,path", [("VST2", "C:/VST/FL Studio VSTi.dll"),
                                     ("VST3", "C:/VST3/FL Studio.vst3")])
def test_official_fl_studio_vsti_uses_regular_vst_hosting(monkeypatch, fmt, path):
    binary, args = plugin_host.launch_target(path, fmt, "FL Studio VSTi")
    assert binary == path and args[:2] == ["--format", fmt]
    assert "--hint" in args and "FL Studio VSTi" in args


def test_patcher_never_starts_unavailable_saved_nodes(monkeypatch):
    engine = SimpleNamespace(proxies={}, loading={}, instances={}, errors={}, _crash_cooldown={})
    monkeypatch.setattr(plugin_host, "open_graph_instance", lambda *a, **kw: pytest.fail("launched unavailable plugin"))
    patcher_engine.Engine._start_instances(engine, {
        "native": {"status": "unavailable", "identity": {"path": "native", "format": "FL-NATIVE"}},
        "aax": {"status": "unavailable", "identity": {"path": "aax", "format": "AAX"}},
    })
    assert engine.loading == {} and engine.instances == {}
