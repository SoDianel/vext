"""app/hosting/rt_priority.py: level mapping, argument checks with ctypes mocked, failures swallowed,
and one real Windows round-trip (skipped elsewhere). Run with .venv-native."""
import ctypes
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.hosting import rt_priority as rp  # noqa: E402


class FakeK32:
    """Records kernel32 calls. Methods are real attributes so a missing one raises AttributeError."""

    def __init__(self, class_ok=True, thread_ok=True, power_ok=True, power_state=None):
        self.calls = []
        self.class_ok, self.thread_ok, self.power_ok = class_ok, thread_ok, power_ok
        self.power_state = power_state  # struct returned by GetProcessInformation, if any
        self.current_class = rp.NORMAL_PRIORITY_CLASS

    def GetCurrentProcess(self):
        return 4242

    def GetCurrentThread(self):
        return 4343

    def SetPriorityClass(self, handle, cls):
        self.calls.append(("SetPriorityClass", handle, cls))
        if cls == rp.PROCESS_MODE_BACKGROUND_END:
            return 0  # not in background mode: harmless failure, as on Windows
        if self.class_ok:
            self.current_class = cls
        return int(self.class_ok)

    def GetPriorityClass(self, handle):
        return self.current_class

    def SetThreadPriority(self, handle, prio):
        self.calls.append(("SetThreadPriority", handle, prio))
        return int(self.thread_ok)

    def SetProcessInformation(self, handle, info_class, addr, size):
        self.calls.append(("SetProcessInformation", handle, info_class, size))
        if self.power_ok:
            self.calls.append(("struct", ctypes.cast(addr, ctypes.POINTER(rp.PROCESS_POWER_THROTTLING_STATE)).contents.ControlMask,
                               ctypes.cast(addr, ctypes.POINTER(rp.PROCESS_POWER_THROTTLING_STATE)).contents.StateMask))
        return int(self.power_ok)

    def GetProcessInformation(self, handle, info_class, addr, size):
        if self.power_state is None:
            return 0
        ctypes.memmove(addr, ctypes.addressof(self.power_state), ctypes.sizeof(self.power_state))
        return 1


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(rp, "_is_windows", lambda: True)
    fake = FakeK32()
    monkeypatch.setattr(rp, "_k32", lambda: fake)
    return fake


def _class_args(fake):
    return [c[2] for c in fake.calls if c[0] == "SetPriorityClass" and c[2] != rp.PROCESS_MODE_BACKGROUND_END]


def test_normalize_levels_and_default():
    assert rp.PRIORITY_LEVELS == ("normal", "high", "highest")
    assert rp.normalize("normal") == "normal"
    assert rp.normalize(" Highest ") == "highest"
    assert rp.normalize("HIGH") == "high"
    assert rp.normalize("realtime") == "high"
    assert rp.normalize("") == "high"
    assert rp.normalize(None) == "high"
    assert rp.normalize(3) == "high"


def test_thread_priority_mapping():
    assert rp.thread_priority_for("normal") == 0
    assert rp.thread_priority_for("high") == 1
    assert rp.thread_priority_for("highest") == 15
    assert rp.thread_priority_for("bogus") == 1  # falls back to the default level, high


def test_process_levels_map_to_classes(windows):
    assert rp.apply_process_priority("normal")["class_set"] == "normal"
    assert _class_args(windows)[-1] == rp.NORMAL_PRIORITY_CLASS
    out = rp.apply_process_priority("high")
    assert out == {"ok": True, "level": "high", "class_set": "high", "notes": []}
    assert _class_args(windows)[-1] == rp.HIGH_PRIORITY_CLASS
    out = rp.apply_process_priority("highest")
    assert out["ok"] and out["level"] == "highest" and out["class_set"] == "high"
    assert _class_args(windows)[-1] == rp.HIGH_PRIORITY_CLASS


def test_realtime_class_is_never_passed(windows):
    for level in ("normal", "high", "highest", "realtime", None, 7):
        rp.apply_process_priority(level)
        rp.apply_thread_priority(level)
    assert rp.REALTIME_PRIORITY_CLASS not in _class_args(windows)
    assert all(c[2] != rp.REALTIME_PRIORITY_CLASS for c in windows.calls if c[0] == "SetPriorityClass")


def test_process_priority_failure_is_reported_not_raised(windows):
    windows.class_ok = False
    out = rp.apply_process_priority("highest")
    assert out["ok"] is False and out["class_set"] is None
    assert any("SetPriorityClass failed" in n for n in out["notes"])


def test_process_priority_exception_is_swallowed(monkeypatch):
    monkeypatch.setattr(rp, "_is_windows", lambda: True)

    def boom():
        raise OSError("no kernel32")
    monkeypatch.setattr(rp, "_k32", boom)
    out = rp.apply_process_priority("high")
    assert out["ok"] is False and "no kernel32" in out["notes"][0]


def test_non_windows_is_a_no_op(monkeypatch):
    monkeypatch.setattr(rp, "_is_windows", lambda: False)

    def must_not_load():
        raise AssertionError("kernel32 must not be touched off Windows")
    monkeypatch.setattr(rp, "_k32", must_not_load)
    monkeypatch.setattr(rp, "_avrt", must_not_load)
    assert rp.apply_process_priority("high")["ok"] is False
    assert rp.disable_power_throttling()["ok"] is False
    assert rp.apply_thread_priority("highest") is False
    assert rp.mmcss_begin() is None
    rp.mmcss_end(None)
    assert rp.describe()["windows"] is False


def test_power_throttling_sets_version_masks_and_size(windows):
    out = rp.disable_power_throttling()
    assert out["ok"] is True and out["notes"] == []
    call = [c for c in windows.calls if c[0] == "SetProcessInformation"][0]
    assert call[1] == 4242 and call[2] == 4  # ProcessPowerThrottling
    assert call[3] == ctypes.sizeof(rp.PROCESS_POWER_THROTTLING_STATE) == 12
    struct = [c for c in windows.calls if c[0] == "struct"][0]
    assert struct[1] == 0x1 | 0x4  # ControlMask: EXECUTION_SPEED | IGNORE_TIMER_RESOLUTION
    assert struct[2] == 0  # StateMask: throttling off


def test_power_throttling_missing_export_is_a_note(monkeypatch):
    monkeypatch.setattr(rp, "_is_windows", lambda: True)

    class OldWindows:
        def GetCurrentProcess(self):
            return 1
    monkeypatch.setattr(rp, "_k32", lambda: OldWindows())
    out = rp.disable_power_throttling()
    assert out["ok"] is False and "unavailable" in out["notes"][0]


def test_power_throttling_refused_by_old_build_is_a_note(windows):
    windows.power_ok = False
    out = rp.disable_power_throttling()
    assert out["ok"] is False and "1709" in out["notes"][0]


def test_thread_priority_values_and_failure(windows):
    assert rp.apply_thread_priority("normal") is True
    assert rp.apply_thread_priority("high") is True
    assert rp.apply_thread_priority("highest") is True
    prios = [c[2] for c in windows.calls if c[0] == "SetThreadPriority"]
    assert prios == [0, 1, 15]
    assert all(c[1] == 4343 for c in windows.calls if c[0] == "SetThreadPriority")
    windows.thread_ok = False
    assert rp.apply_thread_priority("highest") is False


def test_thread_priority_exception_is_swallowed(monkeypatch):
    monkeypatch.setattr(rp, "_is_windows", lambda: True)

    def boom():
        raise RuntimeError("broken")
    monkeypatch.setattr(rp, "_k32", boom)
    assert rp.apply_thread_priority("high") is False


class FakeAvrt:
    def __init__(self, handle=0x7000, join_ok=True):
        self.handle, self.join_ok = handle, join_ok
        self.calls = []

    def AvSetMmThreadCharacteristicsW(self, task, index_ref):
        self.calls.append(("join", task))
        return self.handle if self.join_ok else None

    def AvSetMmThreadPriority(self, handle, prio):
        self.calls.append(("prio", handle, prio))
        return 1

    def AvRevertMmThreadCharacteristics(self, handle):
        self.calls.append(("revert", handle))
        return 1


def test_mmcss_joins_pro_audio_at_high_and_reverts(monkeypatch):
    monkeypatch.setattr(rp, "_is_windows", lambda: True)
    avrt = FakeAvrt()
    monkeypatch.setattr(rp, "_avrt", lambda: avrt)
    handle = rp.mmcss_begin()
    assert handle == 0x7000
    assert avrt.calls == [("join", "Pro Audio"), ("prio", 0x7000, 2)]
    rp.mmcss_end(handle)
    assert avrt.calls[-1] == ("revert", 0x7000)


def test_mmcss_failures_return_none_and_end_none_is_silent(monkeypatch):
    monkeypatch.setattr(rp, "_is_windows", lambda: True)
    avrt = FakeAvrt(join_ok=False)
    monkeypatch.setattr(rp, "_avrt", lambda: avrt)
    assert rp.mmcss_begin("Pro Audio") is None
    rp.mmcss_end(None)
    assert avrt.calls == [("join", "Pro Audio")]

    def missing():
        raise AttributeError("no avrt")
    monkeypatch.setattr(rp, "_avrt", missing)
    assert rp.mmcss_begin() is None
    rp.mmcss_end(0x7000)  # must not raise


def test_describe_reports_state_and_never_raises(windows):
    windows.power_state = rp.PROCESS_POWER_THROTTLING_STATE(1, 0x5, 0x1)
    out = rp.describe()
    assert out["priority_class"] == "normal"
    assert out["power_throttling"] == {"version": 1, "execution_speed": "on",
                                       "ignore_timer_resolution": "off"}
    windows.power_state = None  # GetProcessInformation fails
    out = rp.describe()
    assert out["power_throttling"] is None and any("GetProcessInformation" in n for n in out["notes"])


def test_describe_survives_broken_kernel32(monkeypatch):
    monkeypatch.setattr(rp, "_is_windows", lambda: True)

    def boom():
        raise OSError("gone")
    monkeypatch.setattr(rp, "_k32", boom)
    monkeypatch.setattr(rp, "_ntdll", boom)
    out = rp.describe()
    assert out["priority_class"] is None and out["power_throttling"] is None
    assert out["timer_resolution_ms"] is None and len(out["notes"]) == 3


@pytest.mark.skipif(os.name != "nt", reason="real Windows priority calls")
def test_real_process_priority_round_trip():
    k = rp._k32()
    process = k.GetCurrentProcess()
    original = k.GetPriorityClass(process)
    try:
        out = rp.apply_process_priority("normal")
        assert out["ok"] is True and out["class_set"] == "normal"
        info = rp.describe()
        assert info["windows"] is True
        assert info["priority_class"] == "normal"
        assert info["timer_resolution_ms"] is None or info["timer_resolution_ms"]["current"] > 0
        # "highest" must still land on HIGH, never REALTIME.
        assert rp.apply_process_priority("highest")["class_set"] == "high"
        assert rp.describe()["priority_class"] == "high"
    finally:
        k.SetPriorityClass(process, original or rp.NORMAL_PRIORITY_CLASS)
        assert k.GetPriorityClass(process) == (original or rp.NORMAL_PRIORITY_CLASS)


# ---- settings plumbing for `audio_priority` (app/web.py, app/plugin_host.py) ----

def test_audio_priority_setting_defaults_choices_and_restart_keys():
    from app import web
    assert web._SETTINGS_DEFAULTS["audio_priority"] == "high"
    assert web._SETTING_CHOICES["audio_priority"] == ("normal", "high", "highest")
    assert "audio_priority" in web._AUDIO_KEYS  # a change restarts what plays, as the other audio keys do


def test_audio_settings_carry_priority(monkeypatch):
    from app import plugin_host, web

    class Conn:
        def __enter__(self):
            return object()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(web.db, "connect", lambda path: Conn())
    for stored, expected in (("highest", "highest"), ("normal", "normal"), ("bogus", "high"), ("", "high")):
        monkeypatch.setattr(web.db, "get_setting", lambda conn, key, default, s=stored: s if key == "audio_priority" else default)
        assert web._playback_settings()["priority"] == expected
    monkeypatch.setitem(plugin_host._providers, "audio", None)
    assert plugin_host._audio_settings()["priority"] == "high"
