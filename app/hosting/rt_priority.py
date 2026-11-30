"""Scheduling and power settings for the live audio path (docs/AUDIO_ENGINE_SPEC.md 4.5, WP-P).

Windows only (ctypes). Every public function is guarded by os.name == "nt" and never raises:
it returns False / None / a result dict whose "notes" say why something did not apply.

Levels (the `audio_priority` setting): "normal", "high" (default), "highest".
  process class:  normal -> NORMAL_PRIORITY_CLASS, high and highest -> HIGH_PRIORITY_CLASS.
                  REALTIME_PRIORITY_CLASS is never used (it starves the system and needs privileges).
  audio threads:  normal -> THREAD_PRIORITY_NORMAL, high -> THREAD_PRIORITY_ABOVE_NORMAL,
                  highest -> THREAD_PRIORITY_TIME_CRITICAL.

Call sites (host_worker, owned by the coordinator):
  worker start (process-level):  apply_process_priority(level); disable_power_throttling()
  each audio thread (thread-level): handle = mmcss_begin("Pro Audio"); apply_thread_priority(level);
                                    ... ; mmcss_end(handle)
"""

import ctypes
import os
from ctypes import wintypes

PRIORITY_LEVELS = ("normal", "high", "highest")
DEFAULT_LEVEL = "high"

# Process priority classes (winbase.h). REALTIME_PRIORITY_CLASS is deliberately not used anywhere.
NORMAL_PRIORITY_CLASS = 0x00000020
HIGH_PRIORITY_CLASS = 0x00000080
REALTIME_PRIORITY_CLASS = 0x00000100  # listed for tests only: must never be passed to SetPriorityClass
PROCESS_MODE_BACKGROUND_END = 0x00200000
_CLASS_NAMES = {
    NORMAL_PRIORITY_CLASS: "normal",
    0x00000040: "idle",
    0x00004000: "below_normal",
    HIGH_PRIORITY_CLASS: "high",
    0x00008000: "above_normal",
    REALTIME_PRIORITY_CLASS: "realtime",
}
_CLASS_FOR_LEVEL = {"normal": NORMAL_PRIORITY_CLASS, "high": HIGH_PRIORITY_CLASS, "highest": HIGH_PRIORITY_CLASS}

# Thread priorities (winbase.h).
THREAD_PRIORITY_NORMAL = 0
THREAD_PRIORITY_ABOVE_NORMAL = 1
THREAD_PRIORITY_TIME_CRITICAL = 15
_THREAD_FOR_LEVEL = {"normal": THREAD_PRIORITY_NORMAL, "high": THREAD_PRIORITY_ABOVE_NORMAL,
                     "highest": THREAD_PRIORITY_TIME_CRITICAL}

# Power throttling (processthreadsapi.h, Windows 10 1709+).
PROCESS_INFORMATION_POWER_THROTTLING = 4  # PROCESS_INFORMATION_CLASS: ProcessPowerThrottling
PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1
PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION = 0x4

AVRT_PRIORITY_HIGH = 2  # avrt.h AVRT_PRIORITY_HIGH, applied after joining the MMCSS class


class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.ULONG),
        ("ControlMask", wintypes.ULONG),
        ("StateMask", wintypes.ULONG),
    ]


def normalize(level) -> str:
    """A valid level, or DEFAULT_LEVEL ("high") for anything else."""
    if isinstance(level, str):
        value = level.strip().lower()
        if value in PRIORITY_LEVELS:
            return value
    return DEFAULT_LEVEL


def thread_priority_for(level) -> int:
    """THREAD_PRIORITY_* value for a level (normal 0, high 1, highest 15)."""
    return _THREAD_FOR_LEVEL[normalize(level)]


def _is_windows() -> bool:
    return os.name == "nt"


def _k32():
    """kernel32 with argtypes/restypes set, so 64-bit handles are not truncated."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetCurrentProcess.argtypes = []
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.GetCurrentThread.argtypes = []
    k.GetCurrentThread.restype = wintypes.HANDLE
    k.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.SetPriorityClass.restype = wintypes.BOOL
    k.GetPriorityClass.argtypes = [wintypes.HANDLE]
    k.GetPriorityClass.restype = wintypes.DWORD
    k.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
    k.SetThreadPriority.restype = wintypes.BOOL
    k.GetThreadPriority.argtypes = [wintypes.HANDLE]
    k.GetThreadPriority.restype = ctypes.c_int
    # LPVOID buffer: callers pass ctypes.addressof(struct) as an integer.
    k.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.SetProcessInformation.restype = wintypes.BOOL
    k.GetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.GetProcessInformation.restype = wintypes.BOOL
    return k


def _avrt():
    """avrt (MMCSS) with argtypes/restypes set, as host_worker._pro_audio_thread does."""
    a = ctypes.WinDLL("avrt", use_last_error=True)
    a.AvSetMmThreadCharacteristicsW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    a.AvSetMmThreadCharacteristicsW.restype = wintypes.HANDLE
    a.AvSetMmThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
    a.AvSetMmThreadPriority.restype = wintypes.BOOL
    a.AvRevertMmThreadCharacteristics.argtypes = [wintypes.HANDLE]
    a.AvRevertMmThreadCharacteristics.restype = wintypes.BOOL
    return a


def _ntdll():
    n = ctypes.WinDLL("ntdll")
    n.NtQueryTimerResolution.argtypes = [ctypes.POINTER(wintypes.ULONG)] * 3
    n.NtQueryTimerResolution.restype = ctypes.c_long  # NTSTATUS
    return n


def _last_error() -> int:
    return ctypes.get_last_error()


def apply_process_priority(level=None) -> dict:
    """Sets the worker process's priority class for `level`.
    Returns {ok, level, class_set, notes}; class_set is the class name applied, or None."""
    result = {"ok": False, "level": normalize(level), "class_set": None, "notes": []}
    try:
        if not _is_windows():
            result["notes"].append("not Windows: priority class unchanged")
            return result
        cls = _CLASS_FOR_LEVEL[result["level"]]
        k = _k32()
        process = k.GetCurrentProcess()
        # Leave background mode first if the process is in it; fails harmlessly when it is not.
        if k.SetPriorityClass(process, PROCESS_MODE_BACKGROUND_END):
            result["notes"].append("left background processing mode")
        if k.SetPriorityClass(process, cls):
            result["ok"] = True
            result["class_set"] = _CLASS_NAMES.get(cls)
        else:
            result["notes"].append(f"SetPriorityClass failed (error {_last_error()})")
    except Exception as exc:  # noqa: BLE001 - priority is best effort, never fatal
        result["notes"].append(f"apply_process_priority: {exc}")
    return result


def disable_power_throttling() -> dict:
    """Opts the worker out of EcoQoS (execution speed throttling) and of timer-resolution
    throttling (Windows 10 1709+). Returns {ok, notes}."""
    result = {"ok": False, "notes": []}
    try:
        if not _is_windows():
            result["notes"].append("not Windows: power throttling unchanged")
            return result
        k = _k32()
        state = PROCESS_POWER_THROTTLING_STATE()
        state.Version = PROCESS_POWER_THROTTLING_CURRENT_VERSION
        state.ControlMask = (PROCESS_POWER_THROTTLING_EXECUTION_SPEED
                             | PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION)
        state.StateMask = 0  # 0 under ControlMask = throttling off
        if k.SetProcessInformation(k.GetCurrentProcess(), PROCESS_INFORMATION_POWER_THROTTLING,
                                   ctypes.addressof(state), ctypes.sizeof(state)):
            result["ok"] = True
        else:
            result["notes"].append(f"SetProcessInformation(ProcessPowerThrottling) failed "
                                   f"(error {_last_error()}; Windows older than 10 1709?)")
    except (AttributeError, OSError) as exc:
        result["notes"].append(f"power throttling API unavailable: {exc}")
    except Exception as exc:  # noqa: BLE001
        result["notes"].append(f"disable_power_throttling: {exc}")
    return result


def apply_thread_priority(level=None) -> bool:
    """Sets the calling thread's priority for `level`. True on success."""
    try:
        if not _is_windows():
            return False
        k = _k32()
        return bool(k.SetThreadPriority(k.GetCurrentThread(), thread_priority_for(level)))
    except Exception:  # noqa: BLE001
        return False


def mmcss_begin(task: str = "Pro Audio"):
    """Joins the calling thread to an MMCSS class (default "Pro Audio") at AVRT_PRIORITY_HIGH.
    Returns the handle to pass to mmcss_end, or None."""
    try:
        if not _is_windows():
            return None
        avrt = _avrt()
        index = wintypes.DWORD(0)
        handle = avrt.AvSetMmThreadCharacteristicsW(str(task), ctypes.byref(index)) or None
        if handle:
            avrt.AvSetMmThreadPriority(handle, AVRT_PRIORITY_HIGH)  # failure keeps the class
        return handle
    except Exception:  # noqa: BLE001
        return None


def mmcss_end(handle) -> None:
    """Leaves the MMCSS class joined by mmcss_begin. Safe with None."""
    if not handle:
        return
    try:
        if _is_windows():
            _avrt().AvRevertMmThreadCharacteristics(handle)
    except Exception:  # noqa: BLE001
        pass


def describe() -> dict:
    """Telemetry snapshot: process priority class, power-throttling state, timer resolution.
    Never raises; unavailable fields are None and explained in "notes"."""
    out = {
        "windows": _is_windows(),
        "priority_class": None,
        "power_throttling": None,
        "timer_resolution_ms": None,
        "notes": [],
    }
    if not _is_windows():
        out["notes"].append("not Windows")
        return out
    try:
        k = _k32()
        cls = k.GetPriorityClass(k.GetCurrentProcess())
        out["priority_class"] = _CLASS_NAMES.get(cls, hex(cls)) if cls else None
    except Exception as exc:  # noqa: BLE001
        out["notes"].append(f"GetPriorityClass: {exc}")
    try:
        k = _k32()
        state = PROCESS_POWER_THROTTLING_STATE()
        if k.GetProcessInformation(k.GetCurrentProcess(), PROCESS_INFORMATION_POWER_THROTTLING,
                                   ctypes.addressof(state), ctypes.sizeof(state)):
            def mode(bit: int) -> str:
                if not state.ControlMask & bit:
                    return "default"  # the system decides
                return "on" if state.StateMask & bit else "off"  # on = throttled
            out["power_throttling"] = {
                "version": int(state.Version),
                "execution_speed": mode(PROCESS_POWER_THROTTLING_EXECUTION_SPEED),
                "ignore_timer_resolution": mode(PROCESS_POWER_THROTTLING_IGNORE_TIMER_RESOLUTION),
            }
        else:
            out["notes"].append(f"GetProcessInformation failed (error {_last_error()})")
    except (AttributeError, OSError) as exc:
        out["notes"].append(f"power throttling API unavailable: {exc}")
    except Exception as exc:  # noqa: BLE001
        out["notes"].append(f"power throttling query: {exc}")
    try:
        minimum, maximum, current = (wintypes.ULONG(0) for _ in range(3))
        status = _ntdll().NtQueryTimerResolution(ctypes.byref(minimum), ctypes.byref(maximum),
                                                 ctypes.byref(current))
        if status == 0:
            out["timer_resolution_ms"] = {  # NtQueryTimerResolution reports 100 ns units
                "current": round(current.value / 10000, 3),
                "minimum": round(minimum.value / 10000, 3),
                "maximum": round(maximum.value / 10000, 3),
            }
        else:
            out["notes"].append(f"NtQueryTimerResolution status 0x{status & 0xFFFFFFFF:08x}")
    except Exception as exc:  # noqa: BLE001
        out["notes"].append(f"timer resolution query: {exc}")
    return out
