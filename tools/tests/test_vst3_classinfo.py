"""VST3 factory class info (app/vst3_classinfo.py): parsing, cache, timeout, scanner precedence, watcher
signature, and (when the Thenatan plugins are installed) the real files and an isolated scan.

Run:  .venv-native\\Scripts\\python.exe -m pytest tools/tests/test_vst3_classinfo.py -q
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("VEXT_ROOT", tempfile.mkdtemp(prefix="vext-classinfo-tests-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest

from app import db, plugin_watch, scan_service, scanner, vst3_classinfo
from app.config import ScanRoot

VST3_DIR = Path(r"C:\Program Files\Common Files\VST3")
REAL = {"8008": ("Thenatan", ["Fx"]), "Amazynth": ("Thenatan", ["Instrument"]),
        "Aura": ("Thenatan", ["Instrument", "Sampler"])}


def pe_file(path: Path, extra: bytes = b"") -> Path:
    path.write_bytes(b"MZ" + b"\0" * 62 + extra)
    return path


def classes_event(title="Fake Synth", subs="Instrument|Synth", vendor="Fake Co", n=1, factory_vendor=""):
    audio = [{"category": "Audio Module Class", "title": title if i == 0 else f"{title} {i}", "subs": subs,
              "vendor": vendor} for i in range(n)]
    ctrl = {"category": "Component Controller Class", "title": "ctl", "subs": "", "vendor": ""}
    return json.dumps({"event": "class_info", "factory_vendor": factory_vendor, "classes": [ctrl, *audio]}) + "\n"


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(vst3_classinfo, "CACHE_FILE", tmp_path / "cache" / "classinfo.json")
    monkeypatch.setattr(vst3_classinfo, "_cache", None)
    return tmp_path


@pytest.fixture
def fake_worker(cache, monkeypatch):
    """A worker whose output is set by the test; counts its runs."""
    state = {"output": classes_event(), "runs": 0}

    def run(host_path):
        state["runs"] += 1
        return vst3_classinfo._parse_output(state["output"])

    monkeypatch.setattr(vst3_classinfo, "_run_worker", run)
    return state


# ---------- parsing ----------

def test_parse_takes_the_first_audio_class_and_splits_subcategories(cache):
    info, error = vst3_classinfo._parse_output("noise\n" + classes_event("Aura", "Instrument|Sampler", "Thenatan"))
    assert error == ""
    assert info == {"name": "Aura", "vendor": "Thenatan", "categories": ["Instrument", "Sampler"],
                    "source": "vst3_factory", "audio_classes": 1}


def test_generic_title_is_ignored_and_factory_vendor_fills_in(cache):
    info, _ = vst3_classinfo._parse_output(classes_event("VST3 Plugin", "Fx", "", factory_vendor="Acme"))
    assert info["name"] is None and info["vendor"] == "Acme"


@pytest.mark.parametrize("output", ["", "garbage\n", json.dumps({"event": "error", "message": "nope"}) + "\n"])
def test_no_class_info_is_none(output):
    assert vst3_classinfo._parse_output(output)[0] is None


# ---------- cache ----------

def test_cache_hit_miss_and_cached_failure(fake_worker, cache):
    plugin = pe_file(cache / "A.vst3")
    assert vst3_classinfo.read(str(plugin))["name"] == "Fake Synth"
    vst3_classinfo.read(str(plugin))
    assert fake_worker["runs"] == 1                       # hit
    assert vst3_classinfo.is_cached(str(plugin))
    # survives a restart (the cache file)
    vst3_classinfo._cache = None
    vst3_classinfo.read(str(plugin))
    assert fake_worker["runs"] == 1
    # size change: miss
    plugin.write_bytes(plugin.read_bytes() + b"x")
    assert not vst3_classinfo.is_cached(str(plugin))
    fake_worker["output"] = "crash\n"
    assert vst3_classinfo.read(str(plugin)) is None
    assert fake_worker["runs"] == 2
    assert vst3_classinfo.read(str(plugin)) is None
    assert fake_worker["runs"] == 2                       # the failure is cached too


def test_cache_misses_on_mtime_and_on_ctime_only_change(fake_worker, cache, monkeypatch):
    plugin = pe_file(cache / "B.vst3")
    vst3_classinfo.read(str(plugin))
    real = os.stat(plugin)
    base = (real.st_size, real.st_mtime_ns, real.st_ctime_ns)
    for changed in [(base[0], base[1] + 1, base[2]), (base[0], base[1], base[2] + 1)]:
        monkeypatch.setattr(vst3_classinfo, "stat_signature", lambda st, sig=changed: sig)
        before = fake_worker["runs"]
        vst3_classinfo.read(str(plugin))
        assert fake_worker["runs"] == before + 1


def test_non_pe_file_is_not_run_or_cached(fake_worker, cache):
    junk = cache / "junk.vst3"
    junk.write_bytes(b"not a plugin")
    assert vst3_classinfo.read(str(junk)) is None
    assert fake_worker["runs"] == 0 and vst3_classinfo.is_cached(str(junk))


def test_read_many_runs_every_path_and_reports_progress(fake_worker, cache):
    paths = [str(pe_file(cache / f"P{i}.vst3")) for i in range(6)]
    seen = []
    result = vst3_classinfo.read_many(paths, workers=3, progress=lambda d, t: seen.append((d, t)))
    assert set(result) == set(paths) and all(v["name"] == "Fake Synth" for v in result.values())
    assert sorted(seen)[-1] == (6, 6) and fake_worker["runs"] == 6


# ---------- timeout ----------

def test_timeout_kills_only_the_child(cache, monkeypatch):
    from app import plugin_host
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdout=subprocess.PIPE)
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    killed = []
    real_kill = child.kill
    child.kill = lambda: (killed.append(child.pid), real_kill())[1]
    monkeypatch.setattr(plugin_host, "worker_command", lambda path, args: ["x"])
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: child)
    monkeypatch.setattr(vst3_classinfo, "TIMEOUT_S", 0.5)
    try:
        info, error = vst3_classinfo._run_worker("whatever.vst3")
        assert info is None and "timed out" in error
        assert killed == [child.pid] and child.poll() is not None
        assert bystander.poll() is None
    finally:
        bystander.kill()
        child.kill()


# ---------- scanner precedence ----------

ROOT = ScanRoot("", "", "VST3", "effect", (".vst3",), True)


def scan_one(entry: Path, info, monkeypatch):
    monkeypatch.setattr(vst3_classinfo, "read", lambda path, flush=True: info)
    root = ScanRoot(str(entry.parent), str(entry.parent), "VST3", "effect", (".vst3",), True)
    return scanner._process_entry(entry, root)


PE = {"product_name": "Maize Sampler Player", "company": "Maizesoft", "bitness": 64,
      "product_version": "2.10.1", "file_version": "2.10.1"}


@pytest.mark.parametrize("subs,expected", [(["Fx"], "effect"), (["Instrument"], "synth"),
                                           (["Instrument", "Sampler"], "synth")])
def test_factory_beats_pe_version_info_and_derives_the_type(tmp_path, monkeypatch, subs, expected):
    plugin = pe_file(tmp_path / "Amazynth.vst3")
    monkeypatch.setattr(scanner.metadata, "parse_pe_version_info", lambda p: dict(PE))
    info = {"name": "Amazynth", "vendor": "Thenatan", "categories": subs, "source": "vst3_factory",
            "audio_classes": 1}
    rec = scan_one(plugin, info, monkeypatch)
    assert (rec["name"], rec["vendor"], rec["plugin_type"]) == ("Amazynth", "Thenatan", expected)
    assert (rec["name_source"], rec["vendor_source"], rec["plugin_type_basis"]) == ("vst3_factory",) * 3
    assert rec["categories"] == ", ".join(subs) and rec["category_slugs"]


def test_pe_is_the_last_fallback(tmp_path, monkeypatch):
    plugin = pe_file(tmp_path / "Old.vst3")
    monkeypatch.setattr(scanner.metadata, "parse_pe_version_info", lambda p: dict(PE))
    rec = scan_one(plugin, None, monkeypatch)
    assert (rec["name"], rec["vendor"], rec["vendor_source"]) == ("Maize Sampler Player", "Maizesoft", "binary")
    assert rec["name_source"] == "scan" and rec["plugin_type_basis"] == "root_default"


def bundle(tmp_path: Path, moduleinfo: dict | None) -> Path:
    folder = tmp_path / "Mod.vst3"
    binary = folder / "Contents" / "x86_64-win" / "Mod.vst3"
    binary.parent.mkdir(parents=True)
    pe_file(binary)
    if moduleinfo is not None:
        (folder / "Contents" / "Resources").mkdir()
        (folder / "Contents" / "Resources" / "moduleinfo.json").write_text(json.dumps(moduleinfo))
    return folder


def test_moduleinfo_with_categories_comes_first_and_loads_nothing(tmp_path, monkeypatch):
    folder = bundle(tmp_path, {"Name": "From Module", "Factory Info": {"Vendor": "Module Co"},
                               "Classes": [{"Category": "Audio Module Class", "Sub Categories": ["Fx", "EQ"]}]})
    monkeypatch.setattr(scanner.metadata, "parse_pe_version_info", lambda p: dict(PE))
    called = []

    def read(path, flush=True):
        called.append(path)
        return {"name": "Other", "vendor": "Other", "categories": ["Instrument"], "audio_classes": 1}

    monkeypatch.setattr(vst3_classinfo, "read", read)
    root = ScanRoot(str(tmp_path), str(tmp_path), "VST3", "synth", (".vst3",), True)
    rec = scanner._process_entry(folder, root)
    assert not called
    assert (rec["name"], rec["vendor"], rec["plugin_type_basis"], rec["name_source"]) == \
        ("From Module", "Module Co", "moduleinfo", "scan")


def test_moduleinfo_without_categories_takes_categories_from_the_factory(tmp_path, monkeypatch):
    folder = bundle(tmp_path, {"Name": "From Module", "Factory Info": {"Vendor": "Module Co"}, "Classes": []})
    monkeypatch.setattr(scanner.metadata, "parse_pe_version_info", lambda p: dict(PE))
    info = {"name": "Factory Name", "vendor": "Factory Co", "categories": ["Instrument"], "audio_classes": 1}
    rec = scan_one(folder, info, monkeypatch)
    assert (rec["name"], rec["vendor"], rec["vendor_source"]) == ("From Module", "Module Co", "moduleinfo")
    assert (rec["plugin_type"], rec["plugin_type_basis"]) == ("synth", "vst3_factory")


def test_multi_plugin_factory_keeps_the_file_identity(tmp_path, monkeypatch):
    plugin = pe_file(tmp_path / "Shell.vst3")
    monkeypatch.setattr(scanner.metadata, "parse_pe_version_info", lambda p: dict(PE))
    info = {"name": "First", "vendor": "Shell Co", "categories": ["Instrument"], "audio_classes": 3}
    rec = scan_one(plugin, info, monkeypatch)
    assert rec["name"] == "Maize Sampler Player" and rec["vendor"] == "Shell Co" and not rec["categories"]


def test_other_formats_never_ask_the_factory(tmp_path, monkeypatch):
    dll = pe_file(tmp_path / "Old.dll")
    monkeypatch.setattr(scanner.metadata, "parse_pe_version_info", lambda p: dict(PE))
    monkeypatch.setattr(scanner.metadata, "lacks_vst2_entry", lambda p: False)
    monkeypatch.setattr(vst3_classinfo, "read", lambda *a, **k: pytest.fail("asked"))
    root = ScanRoot(str(tmp_path), str(tmp_path), "VST2", "effect", (".dll",), True)
    # An engine product name is not the plugin's: other formats fall back to the file name.
    assert scanner._process_entry(dll, root)["name"] == "Old"


def test_user_and_fl_sources_are_not_overwritten_by_a_rescan(tmp_path, monkeypatch):
    path = str(tmp_path / "db.sqlite")
    db.init_db(path)
    plugin = pe_file(tmp_path / "Amazynth.vst3")
    monkeypatch.setattr(scanner.metadata, "parse_pe_version_info", lambda p: dict(PE))
    info = {"name": "Amazynth", "vendor": "Thenatan", "categories": ["Instrument"], "audio_classes": 1}
    rec = scan_one(plugin, info, monkeypatch)
    with db.connect(path) as conn:
        pid = db.upsert_plugin(conn, dict(rec))
        row = conn.execute("SELECT name_source, vendor_source, plugin_type_basis FROM plugins").fetchone()
        assert tuple(row) == ("vst3_factory",) * 3
        conn.execute("UPDATE plugins SET name='Mine', name_source='manual', vendor='Me', vendor_source='manual', "
                     "plugin_type='effect', plugin_type_source='manual', plugin_type_basis='manual' WHERE id=?", (pid,))
        db.upsert_plugin(conn, dict(rec))
        row = conn.execute("SELECT name, name_source, vendor, vendor_source, plugin_type, plugin_type_basis "
                           "FROM plugins").fetchone()
        assert tuple(row) == ("Mine", "manual", "Me", "manual", "effect", "manual")


# ---------- watcher ----------

def test_watcher_stamp_changes_on_a_ctime_only_change(tmp_path, monkeypatch):
    plugin = pe_file(tmp_path / "Aura.vst3")
    first = plugin_watch._stamp(plugin)
    st = os.stat(plugin)
    assert first == (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    monkeypatch.setattr(plugin_watch, "stat_signature",
                        lambda st: (st.st_size, st.st_mtime_ns, st.st_ctime_ns + 5))   # only the creation time moved
    second = plugin_watch._stamp(plugin)
    assert second != first and second[:2] == first[:2]
    old, new = {"f": {"p": first}}, {"f": {"p": second}}
    assert plugin_watch.needs_scan(old, new, {"p"}, set(), set())
    assert not plugin_watch.needs_scan(old, new, {"p"}, set(), set(), check_updates=False)


# ---------- the real plugins ----------

real_files = pytest.mark.skipif(not all((VST3_DIR / f"{n}.vst3").is_file() for n in REAL),
                                reason="the Thenatan plugins aren't installed")


@real_files
@pytest.mark.parametrize("name", sorted(REAL))
def test_real_factory_read(cache, name):
    info = vst3_classinfo.read(str(VST3_DIR / f"{name}.vst3"))
    assert (info["name"], info["vendor"], info["categories"]) == (name, *REAL[name])


@real_files
def test_isolated_scan_names_the_thenatan_plugins_correctly(cache, monkeypatch):
    folder = cache / "VST3"
    folder.mkdir()
    for name in REAL:
        shutil.copy2(VST3_DIR / f"{name}.vst3", folder / f"{name}.vst3")
    path = str(cache / "scan.sqlite")
    monkeypatch.setattr(scan_service, "DB_PATH", path)
    monkeypatch.setattr(scan_service, "DATABASE_MD_PATH", cache / "DATABASE.md")
    db.init_db(path)
    monkeypatch.setattr(db, "seed_scan_roots", lambda conn: None)
    with db.connect(path) as conn:
        conn.execute("DELETE FROM scan_roots")
        db.add_scan_root(conn, str(folder), "VST3", "unknown", (".vst3",), True)
    logs = []
    scan_service.run_scan(log=logs.append)
    assert any(line.startswith("Reading plugin info (3/3)") for line in logs)
    with db.connect(path) as conn:
        rows = {r["name"]: r for r in db.all_plugins(conn) if r["host_path"].startswith(str(folder))}
    assert set(rows) == set(REAL)
    for name, (vendor, subs) in REAL.items():
        row = rows[name]
        assert row["vendor"] == vendor and row["plugin_type"] != "unknown"
        assert row["plugin_type"] == ("synth" if "Instrument" in subs else "effect")
        assert row["vendor_source"] == row["plugin_type_basis"] == row["name_source"] == "vst3_factory"
