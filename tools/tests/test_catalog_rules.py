"""Catalog-rules version (scanner.CATALOG_RULES_VERSION): the one-time startup refresh in
scan_service.refresh_catalog_if_needed, the engine product-name guard for PE names, and (opt-in,
VEXT_E2E_REAL_DB=1, ~3 min) an isolated end-to-end on a copy of the real catalog.

Run:  .venv-native\\Scripts\\python.exe -m pytest tools/tests/test_catalog_rules.py -q
"""
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
WORK = tempfile.mkdtemp(prefix="vext-rules-test-")
os.environ["VEXT_ROOT"] = WORK  # set before app.config is imported

import pytest

from app import db, dedup, metadata, scan_service, scanner
from app.config import DB_PATH, PROJECT_ROOT, ScanRoot

assert Path(PROJECT_ROOT).resolve() == Path(WORK).resolve()


def _setting():
    with db.connect(DB_PATH) as c:
        return db.get_setting(c, scanner.CATALOG_RULES_SETTING)


def _set(value):
    with db.connect(DB_PATH) as c:
        if value is None:
            c.execute("DELETE FROM settings WHERE key=?", (scanner.CATALOG_RULES_SETTING,))
        else:
            db.set_setting(c, scanner.CATALOG_RULES_SETTING, value)


def _add_plugin(n=1):
    with db.connect(DB_PATH) as c:
        for i in range(n):
            c.execute("INSERT INTO plugins (name, normalized_name, format, host_path, scanned_at) VALUES (?,?,?,?,?)",
                      (f"P{i}", f"p{i}", "VST3", f"C:\\x\\P{i}.vst3", "2026-01-01"))


@pytest.fixture(autouse=True)
def _fresh():
    db.init_db(DB_PATH)
    with db.connect(DB_PATH) as c:
        c.execute("DELETE FROM plugins")
    _set(None)
    yield


def test_upgrade_runs_one_refresh_then_not_again(monkeypatch):
    calls, logs = [], []
    monkeypatch.setattr(scan_service, "run_scan",
                        lambda log=print, include_full_scan=False: calls.append(1) or {"found": 1})
    _add_plugin()
    assert scan_service.refresh_catalog_if_needed(log=logs.append) == {"found": 1}
    assert len(calls) == 1 and _setting() == str(scanner.CATALOG_RULES_VERSION)
    assert any("Updating the plugin catalog to the new detection rules" in m for m in logs)
    assert scan_service.refresh_catalog_if_needed(log=logs.append) is None   # next start: nothing
    assert len(calls) == 1


def test_older_version_refreshes(monkeypatch):
    calls = []
    monkeypatch.setattr(scan_service, "run_scan",
                        lambda log=print, include_full_scan=False: calls.append(1) or {})
    _add_plugin()
    _set("1")
    scan_service.refresh_catalog_if_needed()
    assert calls and _setting() == str(scanner.CATALOG_RULES_VERSION)


def test_failed_refresh_stores_nothing_and_retries(monkeypatch):
    def boom(log=print, include_full_scan=False):
        raise RuntimeError("crash")
    monkeypatch.setattr(scan_service, "run_scan", boom)
    _add_plugin()
    with pytest.raises(RuntimeError):
        scan_service.refresh_catalog_if_needed()
    assert _setting() is None
    calls = []
    monkeypatch.setattr(scan_service, "run_scan",
                        lambda log=print, include_full_scan=False: calls.append(1) or {})
    scan_service.refresh_catalog_if_needed()
    assert calls and _setting() == str(scanner.CATALOG_RULES_VERSION)


def test_empty_catalog_just_stores_version(monkeypatch):
    monkeypatch.setattr(scan_service, "run_scan", lambda *a, **k: pytest.fail("no scan on a new install"))
    assert scan_service.refresh_catalog_if_needed() is None
    assert _setting() == str(scanner.CATALOG_RULES_VERSION)


def test_refresh_runs_under_the_scan_lock(monkeypatch):
    seen = []
    monkeypatch.setattr(scan_service, "_run_scan",
                        lambda log, full: seen.append(scan_service.scan_running()) or {})
    _add_plugin()
    scan_service.refresh_catalog_if_needed()
    assert seen == [True]


@pytest.mark.parametrize("product", ["Maize Sampler Player", "maize sampler player "])
def test_engine_product_name_never_names_a_vst2(tmp_path, monkeypatch, product):
    f = tmp_path / "SQ8ROM.dll"
    f.write_bytes(b"MZ")
    monkeypatch.setattr(metadata, "parse_pe_version_info",
                        lambda p: {"product_name": product, "company": "Maizesoft", "bitness": 32})
    monkeypatch.setattr(scanner, "_factory_info", lambda e, r: None)
    root = ScanRoot(str(tmp_path), str(tmp_path), "VST2", "unknown", (".dll",))
    assert scanner._process_flat_file(f, root)["name"] == "SQ8ROM"


def test_engine_guard_is_data_driven_and_only_for_pe_names(monkeypatch):
    assert "Maize Sampler Player" in scanner.ENGINE_PRODUCT_NAMES
    assert scanner._pe_name({"product_name": "Real Synth"}, "stem") == "Real Synth"
    v3 = ScanRoot("x", "x", "VST3", "unknown", (".vst3",))
    assert scanner._pe_name({"product_name": "Maize Sampler Player"}, "stem", v3) == "Maize Sampler Player"
    assert scanner._pe_name({"product_name": "NUW"}, "stem") == "stem"
    monkeypatch.setattr(scanner, "ENGINE_PRODUCT_NAMES", {"Shared Engine"})
    assert scanner._pe_name({"product_name": "Shared Engine"}, "stem") == "stem"
    # a VST3 factory name is not run through the guard
    fields = {"name": "x", "categories": []}
    scanner._apply_factory_info(fields, {"name": "Maize Sampler Player", "audio_classes": 1}, authoritative=True)
    assert fields["name"] == "Maize Sampler Player"


def test_same_name_other_vendor_and_format_do_not_group():
    rows = [
        {"id": 1, "name": "Same Name", "vendor": "Thenatan", "format": "VST3",
         "host_path": "C:\\a\\Amazynth.vst3", "link_group": None},
        {"id": 2, "name": "Same Name", "vendor": "Steinberg Media Technologies", "format": "VST2",
         "host_path": "C:\\x86\\SQ8ROM.dll", "link_group": None},
    ]
    groups = dedup.unify_groups(rows)
    assert groups[1] != groups[2]


REAL = Path(os.environ.get("APPDATA", "")) / "com.vext.app"


@pytest.mark.skipif(os.environ.get("VEXT_E2E_REAL_DB") != "1" or not (REAL / "data" / "plugins.db").exists(),
                    reason="opt-in end-to-end on a copy of the real catalog")
def test_e2e_startup_refresh_on_real_catalog_copy():
    # sqlite backup API: a consistent read-only snapshot of the live DB, written only to the temp root
    src = sqlite3.connect(f"file:{(REAL / 'data' / 'plugins.db').as_posix()}?mode=ro", uri=True)
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    dst = sqlite3.connect(DB_PATH)
    src.backup(dst)
    src.close()
    dst.close()
    cache = Path(WORK) / "cache" / "hosting"
    cache.mkdir(parents=True, exist_ok=True)
    shutil.copy(REAL / "cache" / "hosting" / "vst3-classinfo.json", cache / "vst3-classinfo.json")
    _set("1")
    with db.connect(DB_PATH) as c:
        manual = c.execute("SELECT id,name,vendor FROM plugins WHERE name_source IN ('manual','user')").fetchall()
    summary = scan_service.refresh_catalog_if_needed()
    assert summary is not None and _setting() == str(scanner.CATALOG_RULES_VERSION)
    with db.connect(DB_PATH) as c:
        c.row_factory = sqlite3.Row
        # rows the owner edited (name_source manual/user) keep their values by design
        maize = c.execute("SELECT name,vendor FROM plugins WHERE lower(host_path) LIKE ? "
                          "AND COALESCE(name_source,'') NOT IN ('manual','user')",
                          ("%\\vst3\\maizesoft\\%",)).fetchall()
        sq8 = c.execute("SELECT name FROM plugins WHERE lower(host_path) LIKE '%sq8rom.dll'").fetchall()
        for i, n, v in manual:
            now = c.execute("SELECT name,vendor FROM plugins WHERE id=?", (i,)).fetchone()
            assert now["name"] == n and now["vendor"] == v   # manual edits untouched
    assert len(maize) >= 4 and all(r["name"] != "Maize Sampler Player" for r in maize)
    assert len({r["name"] for r in maize}) == len(maize) and all(r["vendor"] == "Thenatan" for r in maize)
    assert sq8 and all(r["name"] == "SQ8ROM" for r in sq8)
    assert scan_service.refresh_catalog_if_needed() is None
