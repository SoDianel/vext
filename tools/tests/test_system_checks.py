"""Focused tests for app/hosting/deps.py, app/runtime_check.py, app/sysmem.py,
app/folder_access.py, and app/hosting/native_dialogs.py."""
from contextlib import nullcontext
import ctypes
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import folder_access, runtime_check, sysmem
from app.hosting import deps, native_dialogs


# ---------------------------------------------------------------------------
# app/hosting/deps.py
# ---------------------------------------------------------------------------

def test_deps_vst3_bundle_and_search_dirs(tmp_path):
    # Plain file
    f = tmp_path / "VendorA" / "Plain.vst3"
    f.parent.mkdir()
    f.write_bytes(b"dll")
    assert deps.vst3_binary(str(f)) == str(f)
    assert deps.vst3_binary(str(tmp_path / "missing")) is None

    # Bundle with own name & multiple arches
    bundle = tmp_path / "VST3" / "Acme" / "Pro.vst3"
    x64 = bundle / "Contents" / "x86_64-win"
    x86 = bundle / "Contents" / "x86-win"
    x64.mkdir(parents=True)
    x86.mkdir(parents=True)
    own = x64 / "Pro.vst3"
    own.write_bytes(b"pe")
    assert deps.vst3_binary(str(bundle)) == str(own)
    assert deps.bundle_arches(str(bundle)) == ["x86-win", "x86_64-win"]
    assert deps.bundle_arches(str(tmp_path / "none")) == []

    # search_dirs includes binary folder, bundle, vendor folder; skips shared VST3 root
    dirs = deps.search_dirs(str(own))
    assert str(x64) in dirs and str(bundle) in dirs and str(bundle.parent) in dirs
    assert not any(Path(d).name.lower() == "vst3" for d in dirs)

    # Bundle fallback: single differently-named .vst3 works; two is ambiguous -> None
    own.unlink()
    alt = x64 / "Alt.vst3"
    alt.write_bytes(b"pe")
    assert deps.vst3_binary(str(bundle)) == str(alt)
    (x64 / "Other.vst3").write_bytes(b"pe")
    assert deps.vst3_binary(str(bundle)) is None


def test_deps_architecture_wrong_arch_and_missing_dlls(tmp_path, monkeypatch):
    # Real interpreter PE check
    assert deps.architecture(sys.executable) in ("x64", "x86", "arm64")
    bad = tmp_path / "not_pe.dll"
    bad.write_bytes(b"not a pe")
    assert deps.architecture(str(bad)) is None

    # wrong_arch branches
    monkeypatch.setattr(deps, "architecture", lambda p: deps.PROCESS_ARCH)
    assert deps.wrong_arch("x") is None
    monkeypatch.setattr(deps, "architecture", lambda p: "x86")
    if deps.PROCESS_ARCH == "x64":
        assert "32-bit plugin" in deps.wrong_arch("x")
    monkeypatch.setattr(deps, "architecture", lambda p: "arm64")
    assert "arm64" in deps.wrong_arch("x")
    monkeypatch.setattr(deps, "architecture", lambda p: None)
    assert deps.wrong_arch("x") is None

    # _resolve & missing_dlls recursive traversal + delayed toggle
    plug_dir = tmp_path / "plug"
    plug_dir.mkdir()
    main_dll = plug_dir / "main.vst3"
    helper_dll = plug_dir / "helper.dll"
    main_dll.write_bytes(b"x")
    helper_dll.write_bytes(b"y")

    import_map = {
        str(main_dll): (["api-ms-win-crt-heap.dll", "helper.dll", "MISSING_TOP.dll"], ["DELAY_OPT.dll"]),
        str(helper_dll): (["MISSING_CHILD.dll"], []),
    }
    monkeypatch.setattr(deps, "imports", lambda p: import_map[p])
    monkeypatch.setattr(deps, "_known_dlls", lambda: frozenset({"kernel32.dll"}))
    assert deps._resolve("kernel32.dll", []) == str(Path(deps._SYSTEM) / "kernel32.dll")
    assert deps._resolve("api-ms-win-core.dll", []) == "apiset"

    m_static = deps.missing_dlls(str(main_dll))
    assert m_static == ["MISSING_CHILD.dll", "MISSING_TOP.dll"]
    m_delayed = deps.missing_dlls(str(main_dll), include_delayed=True)
    assert "DELAY_OPT.dll" in m_delayed


# ---------------------------------------------------------------------------
# app/runtime_check.py
# ---------------------------------------------------------------------------

def test_runtime_check_status_and_repair(tmp_path, monkeypatch):
    # file_version on nonexistent returns None; _fmt formats tuples
    assert runtime_check.file_version(str(tmp_path / "missing.dll")) is None
    assert runtime_check._fmt((14, 40, 1, 2)) == "14.40.1.2"
    assert runtime_check._fmt(None) == ""

    # status: healthy, too old, unregistered, missing DLL, damaged DLL
    monkeypatch.setattr(runtime_check, "redist_dir", lambda: None)
    monkeypatch.setattr(runtime_check, "_loaded", lambda n: (rf"C:\Windows\System32\{n}", None))
    monkeypatch.setattr(runtime_check, "file_version", lambda p: (14, 42, 0, 0))
    monkeypatch.setattr(runtime_check, "_reg", lambda k: {"Installed": 1, "Version": "v14.42"})
    ok = runtime_check.status()
    assert ok["ok"] is True and ok["version"] == "14.42.0.0"

    monkeypatch.setattr(runtime_check, "file_version", lambda p: (14, 38, 0, 0))
    old = runtime_check.status()
    assert old["ok"] is False and "too old" in old["problem"]

    monkeypatch.setattr(runtime_check, "file_version", lambda p: (14, 42, 0, 0))
    monkeypatch.setattr(runtime_check, "_reg", lambda k: {})
    unreg = runtime_check.status()
    assert unreg["ok"] is False and "isn't registered" in unreg["problem"]

    monkeypatch.setattr(runtime_check, "_loaded", lambda n: (None, "not found"))
    missing = runtime_check.status()
    assert missing["ok"] is False and "missing" in missing["problem"]

    monkeypatch.setattr(runtime_check, "_loaded", lambda n: (rf"C:\Windows\System32\{n}", None))
    monkeypatch.setattr(runtime_check, "file_version", lambda p: None)
    damaged = runtime_check.status()
    assert damaged["ok"] is False and "damaged" in damaged["problem"]

    # repair branches: missing redist, UAC cancel 1223, error exit, ok 0, restart 3010, subprocess error
    assert runtime_check.repair()["ok"] is False

    redist = tmp_path / "redist"
    redist.mkdir()
    (redist / "install-runtimes.ps1").write_text("", encoding="utf-8")
    (redist / "vc_redist.x64.exe").write_bytes(b"")
    monkeypatch.setattr(runtime_check, "redist_dir", lambda: redist)

    for code, expect_ok, snippet in [
        (1223, False, "permission"),
        (1603, False, "exit 1603"),
        (0, True, "Restart VEXT"),
        (3010, True, "and Windows"),
    ]:
        monkeypatch.setattr(runtime_check.subprocess, "run", lambda *a, _c=code, **kw: SimpleNamespace(returncode=_c))
        r = runtime_check.repair()
        assert r["ok"] is expect_ok and snippet in r["message"]

    monkeypatch.setattr(runtime_check.subprocess, "run", Mock(side_effect=OSError("no ps")))
    assert "Couldn't run" in runtime_check.repair()["message"]


# ---------------------------------------------------------------------------
# app/sysmem.py
# ---------------------------------------------------------------------------

def test_sysmem_tree_grouping_and_cache(monkeypatch):
    # Live smoke on current process + invalid PID
    assert sysmem._created(0x7FFFFFFF) is None
    assert sysmem._private_bytes(0x7FFFFFFF) == 0
    assert sysmem._private_bytes(sysmem.os.getpid()) > 0

    # Synthetic process tree: 1 (explorer) -> 10 (VEXT.exe) -> 11 (webview), 20 (sidecar) -> 30 (me) -> 40 (worker)
    procs = {
        1: (0, "explorer.exe"),
        10: (1, "VEXT.exe"),
        11: (10, "msedgewebview2.exe"),
        20: (10, "vext-backend.exe"),
        30: (20, "python.exe"),
        40: (30, "python.exe"),
    }
    born = {1: 10, 10: 20, 11: 25, 20: 30, 30: 40, 40: 50}
    mem = {10: 100, 11: 200, 20: 50, 30: 150, 40: 300}
    monkeypatch.setattr(sysmem, "_processes", lambda: procs)
    monkeypatch.setattr(sysmem, "_created", lambda pid: born.get(pid))
    monkeypatch.setattr(sysmem, "_private_bytes", lambda pid: mem.get(pid, 0))
    monkeypatch.setattr(sysmem.os, "getpid", lambda: 30)

    # Topmost vext*.exe ancestor is 10
    assert sysmem._root(procs, 30) == 10
    # Recycled PID guard: if parent born AFTER child, stop walking up
    born[10] = 999
    assert sysmem._root(procs, 30) == 20
    born[10] = 20

    res = sysmem._measure()
    parts = {p["key"]: p for p in res["parts"]}
    assert res["root_pid"] == 10 and res["total"] == 800
    assert parts["app"]["bytes"] == 300 and parts["app"]["processes"] == 2
    assert parts["backend"]["bytes"] == 200 and parts["backend"]["processes"] == 2
    assert parts["plugins"]["bytes"] == 300 and parts["plugins"]["processes"] == 1

    # Cache hit & expiry
    now = [100.0]
    calls = [0]
    monkeypatch.setattr(sysmem.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(sysmem, "_measure", lambda: calls.__setitem__(0, calls[0] + 1) or {"n": calls[0]})
    sysmem._cache["value"] = None
    assert sysmem.usage() == {"n": 1}
    now[0] = 100.5
    assert sysmem.usage() == {"n": 1}
    now[0] = 102.0
    assert sysmem.usage() == {"n": 2}


# ---------------------------------------------------------------------------
# app/folder_access.py
# ---------------------------------------------------------------------------

def test_folder_access_roots_denied_and_grant(tmp_path, monkeypatch):
    outer = tmp_path / "Program Files"
    inner = outer / "Common Files" / "VST3"
    plugin = inner / "Acme" / "EQ.vst3"
    plugin.parent.mkdir(parents=True)
    plugin.write_bytes(b"x")

    monkeypatch.setattr(folder_access, "_roots", lambda: [outer, inner])
    assert folder_access.access_root(str(plugin)) == str(inner)
    assert folder_access.access_root(str(tmp_path / "Other" / "x.dll")) == str(tmp_path / "Other")

    # _denied / raise_if_denied
    folder_access.raise_if_denied(ValueError("not permission"), str(plugin))
    err = OSError("denied")
    err.winerror = 5
    wrapped = RuntimeError("outer")
    wrapped.__cause__ = err
    with pytest.raises(folder_access.NeedsAccess) as exc:
        folder_access.raise_if_denied(wrapped, str(plugin))
    assert exc.value.folder == str(inner)

    assert folder_access.writable(str(inner)) is True
    assert folder_access.writable(str(tmp_path / "no-such-dir")) is False

    # _user_sid
    monkeypatch.setattr(folder_access.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout='"PC\\User","S-1-5-21-123"\n'))
    assert folder_access._user_sid() == "S-1-5-21-123"
    monkeypatch.setattr(folder_access.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="bad"))
    with pytest.raises(OSError):
        folder_access._user_sid()

    # grant validation & outcomes
    with pytest.raises(ValueError, match="Not a folder"):
        folder_access.grant(str(plugin))
    outside = tmp_path / "Outside"
    outside.mkdir()
    with pytest.raises(ValueError, match="only asks for access"):
        folder_access.grant(str(outside))

    monkeypatch.setattr(folder_access, "_user_sid", lambda: "S-1-5-21-123")
    monkeypatch.setattr(folder_access.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=1223))
    assert folder_access.grant(str(inner))["ok"] is False

    monkeypatch.setattr(folder_access.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    monkeypatch.setattr(folder_access, "writable", lambda p: False)
    assert folder_access.grant(str(inner))["ok"] is False

    monkeypatch.setattr(folder_access, "writable", lambda p: True)
    assert folder_access.grant(str(inner))["ok"] is True

    monkeypatch.setattr(folder_access.subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired("ps", 1)))
    assert folder_access.grant(str(inner))["ok"] is False


# ---------------------------------------------------------------------------
# app/hosting/native_dialogs.py
# ---------------------------------------------------------------------------

def test_native_dialogs_error_text_and_owned_dialogs(monkeypatch):
    assert native_dialogs.error_text({"title": "Error", "text": ["Boom"]}) == "Error Boom"
    assert native_dialogs.error_text({"title": "Worker.exe", "text": ["Runtime error 216"]}) is not None
    assert native_dialogs.error_text({"title": "Worker.exe", "text": ["Missing shader file"]}) is not None
    assert native_dialogs.error_text({"title": "Worker.exe", "text": ["Access violation at address 0x0"]}) is not None
    assert native_dialogs.error_text({"title": "Settings", "text": ["All good"]}) is None
    assert len(native_dialogs.error_text({"title": "Application Error", "text": ["x" * 900]})) == 700

    # Mock user32 enumeration: 1 other PID, 1 invisible, 1 ordinary editor, 1 matching #32770 dialog
    windows = [
        (10, 999, True, "#32770", "Other"),
        (11, 42, False, "#32770", "Hidden"),
        (12, 42, True, "JUCEWindow", "Plugin UI"),
        (13, 42, True, "#32770", "Plugin Error"),
    ]
    children = {13: [(101, "Access violation at address 0040"), (102, ""), (103, "OK")]}
    by_hwnd = {w[0]: w for w in windows}
    child_text = {h: t for lst in children.values() for h, t in lst}

    class FakeUser:
        def EnumWindows(self, cb, lparam):
            for w in windows:
                if not cb(w[0], lparam):
                    break

        def GetWindowThreadProcessId(self, hwnd, ptr):
            ptr._obj.value = by_hwnd[hwnd][1]

        def IsWindowVisible(self, hwnd):
            return by_hwnd[hwnd][2]

        def GetClassNameW(self, hwnd, buf, n):
            buf.value = by_hwnd[hwnd][3]

        def GetWindowTextW(self, hwnd, buf, n):
            buf.value = by_hwnd[hwnd][4]

        def EnumChildWindows(self, hwnd, cb, lparam):
            for ch, _ in children.get(hwnd, []):
                if not cb(ch, lparam):
                    break

        def SendMessageTimeoutW(self, hwnd, msg, wparam, lparam, flags, timeout, res):
            text = child_text.get(hwnd, "")
            if not text:
                return 1
            ctypes.memmove(lparam, ctypes.create_unicode_buffer(text), (len(text) + 1) * 2)
            return 1

    monkeypatch.setattr(native_dialogs, "user", FakeUser())
    found = native_dialogs.owned_dialogs(42)
    assert len(found) == 1
    assert found[0]["hwnd"] == 13
    assert found[0]["class"] == "#32770"
    assert found[0]["text"] == ["Access violation at address 0040", "OK"]
