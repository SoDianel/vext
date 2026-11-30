"""Editor input and rendering probe for VEXT's own VST3 host.

Loads ONE plugin with app/hosting/vst3.py, opens its editor the way
Vst3EditorMixin.show_editor does (win_editor.EditorWindow, hidden=True by
default), and checks, on the plugin's own thread, whether the plugin's UI:
  * reacts to mouse messages (posted and sent, to the plugin's child window and
    to the editor window) and to keyboard messages (with and without a focus
    attempt), counted as performEdit calls and rendered output;
  * presents anything: PrintWindow and BitBlt frames sampled at 10 Hz for 3 s,
    before the interaction and after the mouse gestures, hashed and checked for
    non-black pixels;
  * uses the GPU path: loaded graphics modules, GPU adapters, WARP.

The desktop shell is not involved. Nothing is injected (no SendInput), no
window is shown on screen or activated (show is ShowWindow SW_SHOWNOACTIVATE).

Usage:
  python probe_editor.py "<plugin.vst3>" [--window hidden|offscreen]
      one plugin, one window state; prints one line "PROBE_JSON {...}"
  python probe_editor.py --all
      driver: every default plugin in both window states, one subprocess per
      run (120 s timeout, killed as a tree on timeout), writes
      tools/editor_probe/out/<timestamp>.json and prints a markdown table.

Window states:
  hidden     EditorWindow(hidden=True): off-screen and DWM-cloaked (what the app does).
  offscreen  hidden=False, moved to x=-32000 with WS_EX_TOOLWINDOW, not cloaked.

Deviations from the app, on purpose: EditorWindow.show is replaced by a
version that uses SW_SHOWNOACTIVATE (the app uses SW_SHOW, which activates);
ComponentHandler._perform_edit is wrapped to count performEdit calls; the
process is made per-monitor DPI aware like app/host_worker._prepare.
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import functools
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from ctypes import wintypes
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
OUT_DIR = HERE / "out"
MARKER = "PROBE_JSON "
VST3_DIR = Path(r"C:\Program Files\Common Files\VST3")
CHILD_TIMEOUT_S = 120
DRIVER_JOIN_S = 20.0
RATE = 48000
BLOCK = 512
GRID = 6
WHITE_KEYS = "ASDFGHJKL"
BLACK_KEYS = "WETYU"
KEY_ORDER = WHITE_KEYS + BLACK_KEYS
KEY_SETTLE_S = 0.04
GESTURE_SETTLE_S = 0.02
RENDER_BLOCKS_DOWN = 8
RENDER_BLOCKS_UP = 2
SOUND_THRESHOLD = 1e-5
RENDER_SECONDS = 3.0
RENDER_HZ = 10.0
OFFSCREEN = -32000
WINDOW_STATES = ("hidden", "offscreen")
SEND_TIMEOUT_MS = 1000

DEFAULT_PLUGINS = [
    VST3_DIR / "Cymatics Fan.vst3" / "Contents" / "x86_64-win" / "Cymatics Fan.vst3",
    VST3_DIR / "Cymatics Nova FX.vst3" / "Contents" / "x86_64-win" / "Cymatics Nova FX.vst3",
    VST3_DIR / "Cymatics Syntax.vst3" / "Contents" / "x86_64-win" / "Cymatics Syntax.vst3",
    VST3_DIR / "Cymatics Flame.vst3" / "Contents" / "x86_64-win" / "Cymatics Flame.vst3",
    VST3_DIR / "Cymatics Hotline.vst3" / "Contents" / "x86_64-win" / "Cymatics Hotline.vst3",
    VST3_DIR / "Cymatics Mythos.vst3" / "Contents" / "x86_64-win" / "Cymatics Mythos.vst3",
    VST3_DIR / "Blue Cat Audio" / "BC Free Amp VST3.vst3",  # non-JUCE control
]

# ---------------------------------------------------------------- Win32 constants
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0200, 0x0201, 0x0202
WM_KEYDOWN, WM_KEYUP, WM_CHAR = 0x0100, 0x0101, 0x0102
WM_ACTIVATE, WM_SETFOCUS = 0x0006, 0x0007
WA_ACTIVE = 1
MK_LBUTTON = 0x0001
SMTO_NORMAL = 0x0000
SW_SHOWNOACTIVATE = 4
SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE = 0x0001, 0x0004, 0x0010
GWL_STYLE, GWL_EXSTYLE, GWLP_WNDPROC = -16, -20, -4
TAPPED = {WM_MOUSEMOVE: "WM_MOUSEMOVE", WM_LBUTTONDOWN: "WM_LBUTTONDOWN", WM_LBUTTONUP: "WM_LBUTTONUP",
          WM_KEYDOWN: "WM_KEYDOWN", WM_KEYUP: "WM_KEYUP", WM_CHAR: "WM_CHAR", WM_SETFOCUS: "WM_SETFOCUS",
          WM_ACTIVATE: "WM_ACTIVATE"}
WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = 0x00000080, 0x00040000
GW_CHILD, GW_HWNDNEXT = 5, 2
PW_RENDERFULLCONTENT = 0x00000002
SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0
DWMWA_CLOAKED = 14
MONITOR_DEFAULTTONEAREST = 2
ENUM_CURRENT_SETTINGS = -1
TH32CS_SNAPTHREAD = 0x00000004
MAPVK_VK_TO_VSC = 0
DXGI_ERROR_NOT_FOUND = 0x887A0002
IID_IDXGIFACTORY1 = "{770aae78-f26f-4dba-a829-253c83d1b387}"

WS_FLAGS = [
    (0x80000000, "WS_POPUP"), (0x40000000, "WS_CHILD"), (0x10000000, "WS_VISIBLE"),
    (0x08000000, "WS_DISABLED"), (0x04000000, "WS_CLIPSIBLINGS"), (0x02000000, "WS_CLIPCHILDREN"),
    (0x00040000, "WS_THICKFRAME"),
]
WS_EX_FLAGS = [
    (0x00000020, "WS_EX_TRANSPARENT"), (0x00000080, "WS_EX_TOOLWINDOW"), (0x00000008, "WS_EX_TOPMOST"),
    (0x00080000, "WS_EX_LAYERED"), (0x08000000, "WS_EX_NOACTIVATE"),
    (0x00200000, "WS_EX_NOREDIRECTIONBITMAP"), (0x00040000, "WS_EX_APPWINDOW"),
]
GRAPHICS_MODULES = ["d3d11.dll", "dxgi.dll", "d2d1.dll", "dcomp.dll", "d3d12.dll", "d3d10warp.dll", "d3d10.dll"]

ERRORS: list[str] = []
STATE = {"window": "hidden"}
host: dict = {}  # app modules, imported by load_host() after VEXT_ROOT is set


def guarded(default=None):
    """Logs a failing helper into ERRORS and returns `default`, so one failed call never stops the run."""
    def wrap(fn):
        @functools.wraps(fn)
        def inner(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - recorded, not raised
                if len(ERRORS) < 200:
                    ERRORS.append(f"{fn.__name__}: {type(exc).__name__}: {exc}")
                return default
        return inner
    return wrap


# ---------------------------------------------------------------- ctypes bindings
def _bind(lib, name, argtypes, restype):
    fn = getattr(lib, name)
    fn.argtypes = argtypes
    fn.restype = restype
    return fn


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hwndActive", wintypes.HWND),
                ("hwndFocus", wintypes.HWND), ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
                ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND), ("rcCaret", wintypes.RECT)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]


class DEVMODEW(ctypes.Structure):
    _fields_ = [("dmDeviceName", wintypes.WCHAR * 32), ("dmSpecVersion", wintypes.WORD),
                ("dmDriverVersion", wintypes.WORD), ("dmSize", wintypes.WORD), ("dmDriverExtra", wintypes.WORD),
                ("dmFields", wintypes.DWORD), ("dmUnion", ctypes.c_ubyte * 16), ("dmColor", ctypes.c_short),
                ("dmDuplex", ctypes.c_short), ("dmYResolution", ctypes.c_short), ("dmTTOption", ctypes.c_short),
                ("dmCollate", ctypes.c_short), ("dmFormName", wintypes.WCHAR * 32), ("dmLogPixels", wintypes.WORD),
                ("dmBitsPerPel", wintypes.DWORD), ("dmPelsWidth", wintypes.DWORD),
                ("dmPelsHeight", wintypes.DWORD), ("dmDisplayFlags", wintypes.DWORD),
                ("dmDisplayFrequency", wintypes.DWORD), ("dmTail", ctypes.c_ubyte * 32)]


class DXGI_ADAPTER_DESC1(ctypes.Structure):
    _fields_ = [("Description", wintypes.WCHAR * 128), ("VendorId", wintypes.UINT), ("DeviceId", wintypes.UINT),
                ("SubSysId", wintypes.UINT), ("Revision", wintypes.UINT), ("DedicatedVideoMemory", ctypes.c_size_t),
                ("DedicatedSystemMemory", ctypes.c_size_t), ("SharedSystemMemory", ctypes.c_size_t),
                ("AdapterLuid", ctypes.c_ulonglong), ("Flags", wintypes.UINT)]


class THREADENTRY32(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ThreadID", wintypes.DWORD),
                ("th32OwnerProcessID", wintypes.DWORD), ("tpBasePri", wintypes.LONG),
                ("tpDeltaPri", wintypes.LONG), ("dwFlags", wintypes.DWORD)]


user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")
dxgi = ctypes.WinDLL("dxgi")
HWND, HANDLE, VP = wintypes.HWND, wintypes.HANDLE, ctypes.c_void_p
EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, HWND, wintypes.LPARAM)

GetClassNameW = _bind(user32, "GetClassNameW", [HWND, VP, ctypes.c_int], ctypes.c_int)
GetWindowRect = _bind(user32, "GetWindowRect", [HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL)
GetClientRect = _bind(user32, "GetClientRect", [HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL)
IsWindowVisible = _bind(user32, "IsWindowVisible", [HWND], wintypes.BOOL)
IsWindowEnabled = _bind(user32, "IsWindowEnabled", [HWND], wintypes.BOOL)
IsIconic = _bind(user32, "IsIconic", [HWND], wintypes.BOOL)
IsZoomed = _bind(user32, "IsZoomed", [HWND], wintypes.BOOL)
GetWindowLongW = _bind(user32, "GetWindowLongW", [HWND, ctypes.c_int], wintypes.LONG)
SetWindowLongW = _bind(user32, "SetWindowLongW", [HWND, ctypes.c_int, wintypes.LONG], wintypes.LONG)
GetWindow = _bind(user32, "GetWindow", [HWND, ctypes.c_uint], HWND)
GetWindowThreadProcessId = _bind(user32, "GetWindowThreadProcessId",
                                 [HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD)
GetForegroundWindow = _bind(user32, "GetForegroundWindow", [], HWND)
GetActiveWindow = _bind(user32, "GetActiveWindow", [], HWND)
GetFocus = _bind(user32, "GetFocus", [], HWND)
SetFocus = _bind(user32, "SetFocus", [HWND], HWND)
GetGUIThreadInfo = _bind(user32, "GetGUIThreadInfo", [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)], wintypes.BOOL)
GetWindowRgn = _bind(user32, "GetWindowRgn", [HWND, HANDLE], ctypes.c_int)
PostMessageW = _bind(user32, "PostMessageW", [HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM], wintypes.BOOL)
SendMessageTimeoutW = _bind(user32, "SendMessageTimeoutW",
                            [HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM, wintypes.UINT, wintypes.UINT,
                             ctypes.POINTER(ctypes.c_size_t)], ctypes.c_ssize_t)
ShowWindow = _bind(user32, "ShowWindow", [HWND, ctypes.c_int], wintypes.BOOL)
SetWindowPos = _bind(user32, "SetWindowPos", [HWND, HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                              wintypes.UINT], wintypes.BOOL)
ClientToScreen = _bind(user32, "ClientToScreen", [HWND, ctypes.POINTER(wintypes.POINT)], wintypes.BOOL)
ScreenToClient = _bind(user32, "ScreenToClient", [HWND, ctypes.POINTER(wintypes.POINT)], wintypes.BOOL)
MapVirtualKeyW = _bind(user32, "MapVirtualKeyW", [wintypes.UINT, wintypes.UINT], wintypes.UINT)
EnumWindows = _bind(user32, "EnumWindows", [EnumWindowsProc, wintypes.LPARAM], wintypes.BOOL)
PrintWindow = _bind(user32, "PrintWindow", [HWND, HANDLE, wintypes.UINT], wintypes.BOOL)
GetDC = _bind(user32, "GetDC", [HWND], HANDLE)
ReleaseDC = _bind(user32, "ReleaseDC", [HWND, HANDLE], ctypes.c_int)
MonitorFromWindow = _bind(user32, "MonitorFromWindow", [HWND, wintypes.DWORD], HANDLE)
GetMonitorInfoW = _bind(user32, "GetMonitorInfoW", [HANDLE, ctypes.POINTER(MONITORINFOEXW)], wintypes.BOOL)
EnumDisplaySettingsW = _bind(user32, "EnumDisplaySettingsW",
                             [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(DEVMODEW)], wintypes.BOOL)
DwmGetWindowAttribute = _bind(dwmapi, "DwmGetWindowAttribute", [HWND, wintypes.DWORD, VP, wintypes.DWORD],
                              ctypes.c_long)
CreateCompatibleDC = _bind(gdi32, "CreateCompatibleDC", [HANDLE], HANDLE)
CreateCompatibleBitmap = _bind(gdi32, "CreateCompatibleBitmap", [HANDLE, ctypes.c_int, ctypes.c_int], HANDLE)
SelectObject = _bind(gdi32, "SelectObject", [HANDLE, HANDLE], HANDLE)
GetDIBits = _bind(gdi32, "GetDIBits", [HANDLE, HANDLE, wintypes.UINT, wintypes.UINT, VP,
                                       ctypes.POINTER(BITMAPINFOHEADER), wintypes.UINT], ctypes.c_int)
BitBlt = _bind(gdi32, "BitBlt", [HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, HANDLE,
                                 ctypes.c_int, ctypes.c_int, wintypes.DWORD], wintypes.BOOL)
CreateRectRgn = _bind(gdi32, "CreateRectRgn", [ctypes.c_int] * 4, HANDLE)
GetRgnBox = _bind(gdi32, "GetRgnBox", [HANDLE, ctypes.POINTER(wintypes.RECT)], ctypes.c_int)
DeleteObject = _bind(gdi32, "DeleteObject", [HANDLE], wintypes.BOOL)
DeleteDC = _bind(gdi32, "DeleteDC", [HANDLE], wintypes.BOOL)
GetCurrentThreadId = _bind(kernel32, "GetCurrentThreadId", [], wintypes.DWORD)
SetWindowLongPtrW = _bind(user32, "SetWindowLongPtrW", [HWND, ctypes.c_int, VP], VP)
GetWindowLongPtrW = _bind(user32, "GetWindowLongPtrW", [HWND, ctypes.c_int], VP)
CallWindowProcW = _bind(user32, "CallWindowProcW", [VP, HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM],
                        ctypes.c_ssize_t)
GetCurrentProcess = _bind(kernel32, "GetCurrentProcess", [], HANDLE)
CreateToolhelp32Snapshot = _bind(kernel32, "CreateToolhelp32Snapshot", [wintypes.DWORD, wintypes.DWORD], HANDLE)
Thread32First = _bind(kernel32, "Thread32First", [HANDLE, ctypes.POINTER(THREADENTRY32)], wintypes.BOOL)
Thread32Next = _bind(kernel32, "Thread32Next", [HANDLE, ctypes.POINTER(THREADENTRY32)], wintypes.BOOL)
CloseHandle = _bind(kernel32, "CloseHandle", [HANDLE], wintypes.BOOL)
EnumProcessModules = _bind(psapi, "EnumProcessModules", [HANDLE, VP, wintypes.DWORD,
                                                         ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL)
GetModuleBaseNameW = _bind(psapi, "GetModuleBaseNameW", [HANDLE, VP, VP, wintypes.DWORD], wintypes.DWORD)
CreateDXGIFactory1 = _bind(dxgi, "CreateDXGIFactory1", [VP, ctypes.POINTER(VP)], ctypes.c_long)


# ---------------------------------------------------------------- pure helpers (unit tested)
def decode_flags(value, table) -> list[str]:
    """Names of the single-bit flags of `table` set in `value` (32-bit), in table order."""
    if value is None:
        return []
    value &= 0xFFFFFFFF
    return [name for bit, name in table if value & bit]


def pack_xy(x: int, y: int) -> int:
    """The lParam of a mouse message: low word x, high word y (client coordinates, negatives wrapped)."""
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def key_lparam(scan: int, key_up: bool, extended: bool = False) -> int:
    """The lParam of WM_KEYDOWN / WM_KEYUP: repeat 1, scan code in bits 16-23, previous-state and
    transition bits set for a key release."""
    value = 1 | ((int(scan) & 0xFF) << 16)
    if extended:
        value |= 1 << 24
    if key_up:
        value |= (1 << 30) | (1 << 31)
    return value


def grid_points(width: int, height: int, cols: int, rows: int) -> list[tuple[int, int]]:
    """Cell centres of a cols x rows grid over a width x height client area."""
    pts = []
    for r in range(rows):
        for c in range(cols):
            x = int(width * (c + 0.5) / cols)
            y = int(height * (r + 0.5) / rows)
            pts.append((max(0, min(max(width - 1, 0), x)), max(0, min(max(height - 1, 0), y))))
    return pts


def line_points(p0: tuple[int, int], p1: tuple[int, int], steps: int) -> list[tuple[int, int]]:
    """steps + 1 points from p0 to p1, endpoints included."""
    (x0, y0), (x1, y1) = p0, p1
    return [(round(x0 + (x1 - x0) * i / steps), round(y0 + (y1 - y0) * i / steps)) for i in range(steps + 1)]


def drag_lines(width: int, height: int, steps: int = 8) -> list[tuple[str, str, list[tuple[int, int]]]]:
    """Four horizontal and four vertical drags across the client area: (label, kind, points)."""
    lines = []
    for f in (0.2, 0.4, 0.6, 0.8):
        y = int(height * f)
        lines.append((f"drag horizontal y={f}", "drag",
                      line_points((int(width * 0.1), y), (int(width * 0.9), y), steps)))
    for f in (0.2, 0.4, 0.6, 0.8):
        x = int(width * f)
        lines.append((f"drag vertical x={f}", "drag",
                      line_points((x, int(height * 0.1)), (x, int(height * 0.9)), steps)))
    return lines


def pick_peer(candidates: list[dict]) -> int | None:
    """Index of the deepest visible candidate with a non-zero area (ties: larger area). Each candidate:
    {"depth": int, "area": int, "visible": bool}. None when nothing qualifies."""
    best = None
    for i, c in enumerate(candidates):
        if not c.get("visible") or c.get("area", 0) <= 0:
            continue
        key = (c.get("depth", 0), c.get("area", 0))
        if best is None or key > best[0]:
            best = (key, i)
    return None if best is None else best[1]


def click_messages(x: int, y: int) -> list[tuple[int, int, int]]:
    lp = pack_xy(x, y)
    return [(WM_MOUSEMOVE, 0, lp), (WM_LBUTTONDOWN, MK_LBUTTON, lp), (WM_LBUTTONUP, 0, lp)]


def drag_messages(points: list[tuple[int, int]]) -> list[tuple[int, int, int]]:
    """Button down at the first point, MK_LBUTTON moves through the rest, button up at the last."""
    first = pack_xy(*points[0])
    msgs = [(WM_MOUSEMOVE, 0, first), (WM_LBUTTONDOWN, MK_LBUTTON, first)]
    msgs += [(WM_MOUSEMOVE, MK_LBUTTON, pack_xy(*p)) for p in points[1:]]
    msgs.append((WM_LBUTTONUP, 0, pack_xy(*points[-1])))
    return msgs


def key_messages(ch: str, scan: int) -> tuple[list[tuple[int, int, int]], list[tuple[int, int, int]]]:
    """(press, release) messages for a letter key: WM_KEYDOWN + WM_CHAR, then WM_KEYUP. The virtual-key
    code of a letter is its upper-case ASCII code."""
    vk = ord(ch.upper())
    press = [(WM_KEYDOWN, vk, key_lparam(scan, key_up=False)),
             (WM_CHAR, ord(ch.lower()), key_lparam(scan, key_up=False))]
    release = [(WM_KEYUP, vk, key_lparam(scan, key_up=True))]
    return press, release


def classify_render(digests: list[str], shares: list[float], ok_flags: list[bool]) -> str:
    """'static' when every captured frame is identical, 'animating' when frames differ, and 'unknown'
    when no capture worked or every capture is black (a black capture cannot tell rendering apart)."""
    if not any(ok_flags):
        return "unknown (capture failed)"
    if not shares or max(shares) == 0.0:
        return "unknown (black capture)"
    return "static" if len(set(digests)) == 1 else "animating"


def frame_stats(raw: bytes, width: int, height: int) -> tuple[str, float]:
    """(short SHA-1 of the 32-bit BGRA frame, share of pixels that are not black)."""
    import numpy as np

    digest = hashlib.sha1(raw).hexdigest()[:12]
    if width <= 0 or height <= 0 or len(raw) < width * height * 4:
        return digest, 0.0
    arr = np.frombuffer(raw, dtype=np.uint8, count=width * height * 4).reshape(height, width, 4)
    share = float(np.any(arr[..., :3] != 0, axis=2).mean())
    return digest, share


def edit_summary(edits: list[tuple[int, float]]) -> dict:
    return {"performEdit": len(edits), "param_ids": sorted({pid for pid, _ in edits})}


# ---------------------------------------------------------------- window and system queries
def window_class(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    GetClassNameW(hwnd, buf, 256)
    return buf.value


@guarded(default=None)
def window_rect(hwnd) -> list[int] | None:
    rect = wintypes.RECT()
    if not GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return [rect.left, rect.top, rect.right, rect.bottom]


@guarded(default=(0, 0))
def client_size(hwnd) -> tuple[int, int]:
    rect = wintypes.RECT()
    GetClientRect(hwnd, ctypes.byref(rect))
    return rect.right - rect.left, rect.bottom - rect.top


@guarded(default=None)
def region_box(hwnd):
    rgn = CreateRectRgn(0, 0, 0, 0)
    try:
        if GetWindowRgn(hwnd, rgn) == 0:  # ERROR: the window has no region
            return None
        rect = wintypes.RECT()
        GetRgnBox(rgn, ctypes.byref(rect))
        return [rect.left, rect.top, rect.right, rect.bottom]
    finally:
        DeleteObject(rgn)


@guarded(default=None)
def cloaked_value(hwnd):
    value = ctypes.c_uint(0)
    hr = DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value))
    return int(value.value) if hr == 0 else f"hr={hr & 0xFFFFFFFF:#x}"


@guarded(default=None)
def monitor_info(hwnd) -> dict | None:
    mon = MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    info = MONITORINFOEXW()
    info.cbSize = ctypes.sizeof(MONITORINFOEXW)
    if not GetMonitorInfoW(mon, ctypes.byref(info)):
        return None
    mode = DEVMODEW()
    mode.dmSize = ctypes.sizeof(DEVMODEW)
    refresh = mode.dmDisplayFrequency if EnumDisplaySettingsW(info.szDevice, ENUM_CURRENT_SETTINGS,
                                                              ctypes.byref(mode)) else None
    return {"device": info.szDevice, "primary": bool(info.dwFlags & 1), "rect": [
        info.rcMonitor.left, info.rcMonitor.top, info.rcMonitor.right, info.rcMonitor.bottom],
        "refresh_hz": int(mode.dmDisplayFrequency) if refresh is not None else None,
        "pixels": [int(mode.dmPelsWidth), int(mode.dmPelsHeight)]}


@guarded(default=None)
def thread_of(hwnd) -> int | None:
    return int(GetWindowThreadProcessId(hwnd, None)) or None


@guarded(default=None)
def describe_min(hwnd) -> dict | None:
    if not hwnd:
        return None
    return {"hwnd": int(hwnd), "class": window_class(hwnd), "thread_id": thread_of(hwnd)}


@guarded(default=None)
def describe_node(hwnd, depth: int) -> dict:
    rect = window_rect(hwnd) or [0, 0, 0, 0]
    style = GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
    ex_style = GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
    return {
        "hwnd": int(hwnd), "depth": depth, "class": window_class(hwnd), "rect": rect,
        "size": [rect[2] - rect[0], rect[3] - rect[1]],
        "style": decode_flags(style, WS_FLAGS), "exstyle": decode_flags(ex_style, WS_EX_FLAGS),
        "enabled": bool(IsWindowEnabled(hwnd)), "visible": bool(IsWindowVisible(hwnd)),
        "thread_id": thread_of(hwnd), "region": region_box(hwnd), "children": [],
    }


def child_windows(hwnd) -> list[int]:
    found, child = [], GetWindow(hwnd, GW_CHILD)
    while child and len(found) < 256:
        found.append(int(child))
        child = GetWindow(child, GW_HWNDNEXT)
    return found


def dump_tree(hwnd, depth: int = 0, max_depth: int = 10) -> dict:
    node = describe_node(hwnd, depth) or {"hwnd": int(hwnd), "depth": depth, "error": True, "children": []}
    if depth < max_depth:
        node["children"] = [dump_tree(c, depth + 1, max_depth) for c in child_windows(hwnd)]
    return node


def flatten_tree(node: dict) -> list[dict]:
    """Every descendant of `node` (the root excluded), depth first."""
    out = []
    for child in node.get("children", []):
        out.append(child)
        out.extend(flatten_tree(child))
    return out


def choose_peer(tree: dict) -> int | None:
    nodes = flatten_tree(tree)
    cands = [{"depth": n["depth"], "area": n["size"][0] * n["size"][1] if n.get("size") else 0,
              "visible": bool(n.get("visible"))} for n in nodes]
    idx = pick_peer(cands)
    return nodes[idx]["hwnd"] if idx is not None else None


@guarded(default=[])
def top_level_windows() -> list[int]:
    """Top-level windows of this process (EnumWindows)."""
    pid = os.getpid()
    found: list[int] = []

    def visit(hwnd, _lparam):
        owner = wintypes.DWORD()
        GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            found.append(int(hwnd))
        return True

    callback = EnumWindowsProc(visit)
    EnumWindows(callback, 0)
    return found


@guarded(default=None)
def focus_state(thread_id) -> dict:
    info = GUITHREADINFO()
    info.cbSize = ctypes.sizeof(GUITHREADINFO)
    gui_ok = bool(GetGUIThreadInfo(thread_id, ctypes.byref(info)))
    fg = GetForegroundWindow()
    return {
        "foreground": describe_min(fg), "foreground_pid": _pid_of(fg),
        "GetActiveWindow": describe_min(GetActiveWindow()), "GetFocus": describe_min(GetFocus()),
        "gui_thread": {"ok": gui_ok, "active": describe_min(info.hwndActive),
                       "focus": describe_min(info.hwndFocus), "capture": describe_min(info.hwndCapture)},
    }


@guarded(default=None)
def _pid_of(hwnd):
    if not hwnd:
        return None
    pid = wintypes.DWORD()
    GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


@guarded(default=set())
def thread_ids_of_process() -> set:
    snap = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    ids: set = set()
    try:
        entry = THREADENTRY32()
        entry.dwSize = ctypes.sizeof(THREADENTRY32)
        ok = Thread32First(snap, ctypes.byref(entry))
        pid = os.getpid()
        while ok:
            if entry.th32OwnerProcessID == pid:
                ids.add(int(entry.th32ThreadID))
            ok = Thread32Next(snap, ctypes.byref(entry))
    finally:
        CloseHandle(snap)
    return ids


@guarded(default={"all_count": None, "graphics": []})
def loaded_graphics_modules() -> dict:
    """Names of the modules this process has loaded now. Call before gpu_adapters(), which loads dxgi."""
    handles = (VP * 1024)()
    needed = wintypes.DWORD(0)
    proc = GetCurrentProcess()
    if not EnumProcessModules(proc, handles, ctypes.sizeof(handles), ctypes.byref(needed)):
        raise OSError(f"EnumProcessModules failed ({ctypes.get_last_error()})")
    count = min(needed.value // ctypes.sizeof(VP), 1024)
    names = []
    for i in range(count):
        buf = ctypes.create_unicode_buffer(260)
        GetModuleBaseNameW(proc, handles[i], buf, 260)
        names.append(buf.value.lower())
    return {"all_count": count, "graphics": [m for m in GRAPHICS_MODULES if m in names],
            "warp_loaded": "d3d10warp.dll" in names}


def _com_method(obj: int, index: int, restype, *argtypes):
    """A COM method of `obj` (vtable slot `index`), called with `obj` as the first argument."""
    vtable = ctypes.cast(obj, ctypes.POINTER(VP))[0]
    fn_addr = ctypes.cast(vtable, ctypes.POINTER(VP))[index]
    return ctypes.WINFUNCTYPE(restype, VP, *argtypes)(fn_addr)


@guarded(default=["(enumeration failed)"])
def gpu_adapters() -> list[str]:
    """DXGI adapters in enumeration order (index 0 is the default adapter D3D11 uses)."""
    factory = VP()
    iid = ctypes.create_string_buffer(uuid.UUID(IID_IDXGIFACTORY1).bytes_le, 16)
    hr = CreateDXGIFactory1(iid, ctypes.byref(factory))
    if hr != 0:
        return [f"CreateDXGIFactory1 hr={hr & 0xFFFFFFFF:#x}"]
    names = []
    try:
        for i in range(32):
            adapter = VP()
            hr = _com_method(factory.value, 12, ctypes.c_long, ctypes.c_uint, ctypes.POINTER(VP))(
                factory.value, i, ctypes.byref(adapter))  # IDXGIFactory1::EnumAdapters1
            if (hr & 0xFFFFFFFF) == DXGI_ERROR_NOT_FOUND or hr != 0:
                break
            desc = DXGI_ADAPTER_DESC1()
            _com_method(adapter.value, 10, ctypes.c_long, ctypes.POINTER(DXGI_ADAPTER_DESC1))(
                adapter.value, ctypes.byref(desc))  # IDXGIAdapter1::GetDesc1
            names.append(desc.Description)
            _com_method(adapter.value, 2, ctypes.c_ulong)(adapter.value)  # Release
    finally:
        _com_method(factory.value, 2, ctypes.c_ulong)(factory.value)
    return names


# ---------------------------------------------------------------- window state (main thread)
def window_state(hwnd) -> dict | None:
    if not hwnd:
        return None
    return {
        "hwnd": int(hwnd), "class": window_class(hwnd), "rect": window_rect(hwnd),
        "visible": bool(IsWindowVisible(hwnd)), "iconic": bool(IsIconic(hwnd)), "zoomed": bool(IsZoomed(hwnd)),
        "cloaked": cloaked_value(hwnd), "region": region_box(hwnd), "monitor": monitor_info(hwnd),
        "thread_id": thread_of(hwnd),
    }


def attached_state(probe) -> dict:
    """Runs on the plugin's thread after the editor is attached: window, focus, modules, GPU, threads."""
    top = probe.top
    modules = loaded_graphics_modules()  # before gpu_adapters() loads dxgi into this process
    window = probe.plugin._window
    before = getattr(window, "_threads_before_show", set())
    now = thread_ids_of_process()
    return {
        "top": window_state(top), "tree": dump_tree(top), "focus": focus_state(probe.main.thread_id),
        "modules": modules, "gpu_adapters": gpu_adapters(),
        "threads": {"before_show": len(before), "after_attach": len(now),
                    "created_after_show": len(now - before)},
        "view_client": list(client_size(top)),
        "resizable": bool(GetWindowLongW(top, GWL_STYLE) & 0x00040000),
    }


# ---------------------------------------------------------------- edit recording
class EditLog:
    """Every performEdit the plugin's UI made, in order, from any thread."""

    def __init__(self):
        self._items: list[tuple[int, float]] = []
        self._lock = threading.Lock()

    def add(self, param_id: int, value: float) -> None:
        with self._lock:
            self._items.append((param_id, value))

    def mark(self) -> int:
        with self._lock:
            return len(self._items)

    def since(self, mark: int) -> list[tuple[int, float]]:
        with self._lock:
            return list(self._items[mark:])


def install_edit_recorder(log: EditLog) -> None:
    """Wraps ComponentHandler._perform_edit (bound when each handler is built), before any plugin loads."""
    handler_cls = host["vst3_objects"].ComponentHandler
    original = handler_cls._perform_edit

    def recorded(self, this, param_id, value):
        log.add(int(param_id), float(value))
        return original(self, this, param_id, value)

    handler_cls._perform_edit = recorded


def install_show_override() -> None:
    """EditorWindow.show without activation (SW_SHOWNOACTIVATE); in the offscreen state the window is also moved
    to x=-32000 as a tool window, so it is never on a visible monitor and never cloaked."""
    win_editor = host["win_editor"]

    def show(self):
        self._threads_before_show = thread_ids_of_process()
        if STATE["window"] == "offscreen":
            SetWindowPos(self.hwnd, None, OFFSCREEN, OFFSCREEN, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
            ex = GetWindowLongW(self.hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
            SetWindowLongW(self.hwnd, GWL_EXSTYLE, (ex | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW)
        ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)

    win_editor.EditorWindow.show = show


# ---------------------------------------------------------------- input delivery
def convert_point(src, dst, x: int, y: int) -> tuple[int, int]:
    """Client point of `src` -> client point of `dst`, through screen coordinates."""
    if src == dst:
        return x, y
    pt = wintypes.POINT(x, y)
    ClientToScreen(src, ctypes.byref(pt))
    ScreenToClient(dst, ctypes.byref(pt))
    return pt.x, pt.y


def deliver(hwnd, messages, mode: str) -> int:
    """Posts (PostMessage) or sends (SendMessageTimeout) each (msg, wparam, lparam). Returns failures."""
    failed = 0
    for msg, wparam, lparam in messages:
        try:
            if mode == "post":
                ok = bool(PostMessageW(hwnd, msg, wparam, lparam))
            else:
                result = ctypes.c_size_t(0)
                ctypes.set_last_error(0)
                ret = SendMessageTimeoutW(hwnd, msg, wparam, lparam, SMTO_NORMAL, SEND_TIMEOUT_MS,
                                          ctypes.byref(result))
                ok = bool(ret) or ctypes.get_last_error() == 0
        except Exception:  # noqa: BLE001 - a bad call is one failed delivery
            ok = False
        failed += 0 if ok else 1
    return failed


def render_blocks(probe, blocks: int) -> float:
    """Runs `blocks` silent 512-sample blocks through the plugin; returns the peak of the output."""
    import numpy as np

    silence = np.zeros((2, BLOCK), dtype=np.float32)
    peak = 0.0
    for _ in range(blocks):
        out = probe.plugin(silence, RATE)
        if out.size:
            peak = max(peak, float(np.max(np.abs(out))))
    return peak


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


def count_diff(before: dict, after: dict) -> dict:
    """Per-name difference of two counters (only the names that grew)."""
    return {k: after.get(k, 0) - before.get(k, 0) for k in after if after.get(k, 0) != before.get(k, 0)}


class MessageTap:
    """Transparent window-procedure subclass: counts the input messages a window receives (on the thread that
    owns it), then forwards every message unchanged to the original procedure. It shows whether a posted or sent
    message reached the window at all, independent of what the plugin then does with it."""

    def __init__(self, hwnd):
        self.hwnd = hwnd
        self.counts: dict[str, int] = {}
        self.original = GetWindowLongPtrW(hwnd, GWLP_WNDPROC)
        self._proc = WNDPROC(self._call)  # kept alive here
        self.installed = False

    def install(self) -> bool:
        if not self.original:
            return False
        SetWindowLongPtrW(self.hwnd, GWLP_WNDPROC, ctypes.cast(self._proc, VP).value)
        self.installed = True
        return True

    def remove(self) -> None:
        if self.installed:
            SetWindowLongPtrW(self.hwnd, GWLP_WNDPROC, self.original)
            self.installed = False

    def _call(self, hwnd, msg, wparam, lparam):
        name = TAPPED.get(msg)
        if name:
            self.counts[name] = self.counts.get(name, 0) + 1
        return CallWindowProcW(self.original, hwnd, msg, wparam, lparam)


class Probe:
    """State shared by the driver thread and the plugin's main thread."""

    def __init__(self, plugin, main, log: EditLog, baseline: set):
        self.plugin, self.main, self.log, self.baseline = plugin, main, log, baseline
        self.close_event = threading.Event()
        self.top: int | None = None
        self.peer: int | None = None
        self.result: dict = {}
        self.taps: dict[str, MessageTap] = {}

    def tap_counts(self, name: str) -> dict:
        tap = self.taps.get(name)
        return dict(tap.counts) if tap else {}

    def on_main(self, fn):
        return self.main.call(fn, timeout=15)

    def take_edits(self):
        return self.plugin._handler.take_edits()


def run_gestures(probe: Probe, target, mode: str, gestures, tap_name: str) -> dict:
    performed, ids, with_edits, failed = 0, set(), [], 0
    tap_before = probe.tap_counts(tap_name)
    for label, msgs in gestures:
        mark = probe.log.mark()
        failed += deliver(target, msgs, mode)
        time.sleep(GESTURE_SETTLE_S)
        try:
            probe.take_edits()
        except Exception as exc:  # noqa: BLE001
            ERRORS.append(f"take_edits: {exc}")
        edits = probe.log.since(mark)
        if edits:
            performed += len(edits)
            gesture_ids = sorted({pid for pid, _ in edits})
            ids.update(gesture_ids)
            with_edits.append({"gesture": label, "param_ids": gesture_ids})
    return {"gestures": len(gestures), "performEdit": performed, "param_ids": sorted(ids),
            "gestures_with_edits": with_edits[:40], "failed_deliveries": failed,
            "delivered_to_window_proc": count_diff(tap_before, probe.tap_counts(tap_name))}


def mouse_gestures(width: int, height: int) -> list[tuple[str, str, list[tuple[int, int]]]]:
    clicks = [(f"click {i}", "click", [p]) for i, p in enumerate(grid_points(width, height, GRID, GRID))]
    return clicks + drag_lines(width, height)


def messages_for(kind: str, points) -> list[tuple[int, int, int]]:
    return click_messages(*points[0]) if kind == "click" else drag_messages(points)


def run_mouse(probe: Probe) -> dict:
    peer, top = probe.peer, probe.top
    width, height = client_size(peer)
    base = mouse_gestures(width, height)
    results: dict = {}
    for mode in ("post", "send"):
        results[mode] = {}
        for name, target in (("child", peer), ("top", top)):
            gestures = []
            for label, kind, points in base:
                conv = [convert_point(peer, target, x, y) for x, y in points]
                gestures.append((label, messages_for(kind, conv)))
            results[mode][name] = run_gestures(probe, target, mode, gestures, name)
    return results


def run_keys(probe: Probe, target, instrument: bool, tap_name: str, mode: str = "post") -> dict:
    if not target:
        return {"error": "no target window"}
    mark = probe.log.mark()
    tap_before = probe.tap_counts(tap_name)
    probe.plugin.take_midi_out()
    per_key, peak, failed = {}, 0.0, 0
    for ch in KEY_ORDER:
        scan = MapVirtualKeyW(ord(ch.upper()), MAPVK_VK_TO_VSC)
        press, release = key_messages(ch, scan)
        failed += deliver(target, press, mode)
        time.sleep(KEY_SETTLE_S)
        key_peak = render_blocks(probe, RENDER_BLOCKS_DOWN) if instrument else 0.0
        failed += deliver(target, release, mode)
        time.sleep(KEY_SETTLE_S)
        if instrument:
            key_peak = max(key_peak, render_blocks(probe, RENDER_BLOCKS_UP))
        per_key[ch] = key_peak
        peak = max(peak, key_peak)
    midi = probe.plugin.take_midi_out()
    edits = probe.log.since(mark)
    return {"mode": mode, "target": describe_min(target), "instrument_rendered": instrument, "keys": len(KEY_ORDER),
            "peak": peak, "per_key_peak": per_key, "midi_out_events": len(midi),
            "keys_make_sound": bool(instrument and peak > SOUND_THRESHOLD), **edit_summary(edits),
            "delivered_to_window_proc": count_diff(tap_before, probe.tap_counts(tap_name)),
            "failed_post_calls": failed}


def focus_attempts(probe: Probe) -> dict:
    """Posts WM_SETFOCUS and WM_ACTIVATE(WA_ACTIVE) to the editor and the child, then SetFocus(child) on the
    plugin's thread (last, because the posted activation makes DefWindowProc move focus to the editor).
    Records what GetFocus reports before and after each step."""
    child, top = probe.peer, probe.top
    before = probe.on_main(lambda: describe_min(GetFocus()))
    deliver(top, [(WM_SETFOCUS, 0, 0), (WM_ACTIVATE, WA_ACTIVE, 0)], "post")
    deliver(child, [(WM_SETFOCUS, 0, 0), (WM_ACTIVATE, WA_ACTIVE, 0)], "post")
    time.sleep(0.1)
    after_posts = probe.on_main(lambda: describe_min(GetFocus()))

    def set_focus():
        ctypes.set_last_error(0)
        previous = SetFocus(child)
        return {"previous_focus": previous, "last_error": ctypes.get_last_error()}

    outcome = probe.on_main(set_focus)
    time.sleep(0.05)
    outcome.update(posted=["WM_SETFOCUS", "WM_ACTIVATE(WA_ACTIVE)"], focus_before=before,
                   focus_after_posts=after_posts,
                   focus_after_setfocus=probe.on_main(lambda: describe_min(GetFocus())),
                   focus_state_after=probe.on_main(lambda: focus_state(probe.main.thread_id)))
    return outcome


# ---------------------------------------------------------------- render sampling
class FrameGrabber:
    """Captures one window's client area with PrintWindow(PW_RENDERFULLCONTENT) and with BitBlt from its DC."""

    def __init__(self, hwnd):
        self.hwnd = hwnd
        self.width, self.height = client_size(hwnd)
        self.src = GetDC(hwnd)
        self.mem = CreateCompatibleDC(self.src)
        self.bmp = CreateCompatibleBitmap(self.src, max(1, self.width), max(1, self.height))
        self.old = None

    def _select(self) -> None:
        self.old = SelectObject(self.mem, self.bmp)

    def _deselect(self) -> None:
        SelectObject(self.mem, self.old)

    def _read(self) -> bytes:
        self._deselect()
        size = self.width * self.height * 4
        buf = ctypes.create_string_buffer(max(size, 4))
        info = BITMAPINFOHEADER()
        info.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        info.biWidth, info.biHeight = self.width, -self.height  # top-down
        info.biPlanes, info.biBitCount = 1, 32
        GetDIBits(self.src, self.bmp, 0, self.height, buf, ctypes.byref(info), DIB_RGB_COLORS)
        self._select()
        return bytes(buf.raw[:size])

    def grab(self, method: str) -> tuple[bool, bytes]:
        self._select()
        if method == "printwindow":
            ok = bool(PrintWindow(self.hwnd, self.mem, PW_RENDERFULLCONTENT))
        else:
            ok = bool(BitBlt(self.mem, 0, 0, self.width, self.height, self.src, 0, 0, SRCCOPY))
        return ok, self._read()

    def close(self) -> None:
        self._deselect() if self.old is not None else None
        ReleaseDC(self.hwnd, self.src)
        DeleteObject(self.bmp)
        DeleteDC(self.mem)


def sample_renders(probe: Probe) -> dict:
    """3 s at 10 Hz on the driver thread (the plugin's thread keeps pumping), per target and method."""
    targets = {"editor": probe.top, "peer": probe.peer}
    grabbers = {name: FrameGrabber(hwnd) for name, hwnd in targets.items() if hwnd}
    series = {(name, m): {"digests": [], "shares": [], "ok": []} for name in grabbers
              for m in ("printwindow", "bitblt")}
    try:
        end = time.monotonic() + RENDER_SECONDS
        period = 1.0 / RENDER_HZ
        while time.monotonic() < end:
            tick = time.monotonic()
            for name, grabber in grabbers.items():
                for method in ("printwindow", "bitblt"):
                    ok, raw = grabber.grab(method)
                    digest, share = frame_stats(raw, grabber.width, grabber.height)
                    s = series[(name, method)]
                    s["digests"].append(digest)
                    s["shares"].append(share)
                    s["ok"].append(ok)
            time.sleep(max(0.0, period - (time.monotonic() - tick)))
    finally:
        for grabber in grabbers.values():
            grabber.close()
    return {f"{name}/{method}": {
        "frames": len(s["digests"]), "distinct_frames": len(set(s["digests"])),
        "print_ok": sum(s["ok"]), "nonblack_share_max": round(max(s["shares"] or [0.0]), 4),
        "nonblack_share_mean": round(sum(s["shares"]) / max(1, len(s["shares"])), 4),
        "classification": classify_render(s["digests"], s["shares"], s["ok"]),
    } for (name, method), s in series.items()}


def render_summary(render: dict) -> str:
    """Short text for the table: classification of the peer's PrintWindow capture."""
    if not render:
        return "-"
    return render.get("peer/printwindow", {}).get("classification", "-")


# ---------------------------------------------------------------- session
def wait_for_editor(probe: Probe, timeout: float = 15.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end and not probe.close_event.is_set():
        if probe.plugin.editor_hwnd:
            return True
        time.sleep(0.02)
    return bool(probe.plugin.editor_hwnd)


def drive(probe: Probe) -> None:
    """The driver thread: every step in order. Mouse and keyboard run on the plugin's thread through on_main or
    through posting; the render sampling runs here while the main thread pumps."""
    if not wait_for_editor(probe):
        probe.result["error"] = "the editor window never appeared"
        return
    time.sleep(0.3)
    probe.top = probe.plugin.editor_hwnd
    attached = probe.on_main(lambda: attached_state(probe))
    probe.result["attached"] = {k: v for k, v in attached.items() if k != "tree"}
    probe.result["window_tree"] = attached["tree"]
    probe.peer = choose_peer(attached["tree"])
    probe.result["peer"] = describe_min(probe.peer)
    probe.result["taps_installed"] = probe.on_main(lambda: install_taps(probe))
    probe.result["peer_state"] = probe.on_main(lambda: window_state(probe.peer))
    probe.result["renders_before"] = sample_renders(probe)
    instrument = bool(probe.plugin.is_instrument)
    probe.result["keys"] = {}
    probe.result["keys"]["without_focus"] = run_keys(probe, probe.peer, instrument, "child")
    probe.result["focus_attempts"] = focus_attempts(probe)
    focused = probe.on_main(lambda: GetFocus())
    probe.result["keys"]["with_focus"] = run_keys(probe, focused or probe.peer, instrument,
                                                  "child" if (focused or probe.peer) == probe.peer else "top")
    probe.result["keys"]["sent_no_focus"] = run_keys(probe, probe.peer, instrument, "child", mode="send")
    probe.result["mouse"] = run_mouse(probe)
    probe.result["renders_after"] = sample_renders(probe)
    probe.result["final"] = probe.on_main(lambda: final_state(probe))
    probe.on_main(lambda: remove_taps(probe))


def install_taps(probe: Probe) -> dict:
    """Taps on the plugin's child and on the editor window (main thread)."""
    out = {}
    for name, hwnd in (("child", probe.peer), ("top", probe.top)):
        if not hwnd:
            continue
        tap = MessageTap(hwnd)
        probe.taps[name] = tap
        out[name] = tap.install()
    return out


def remove_taps(probe: Probe) -> None:
    for tap in probe.taps.values():
        tap.remove()


def final_state(probe: Probe) -> dict:
    tree = dump_tree(probe.top)
    now = thread_ids_of_process()
    new_windows = [{**(describe_min(w) or {}), "rect": window_rect(w), "visible": bool(IsWindowVisible(w))}
                   for w in top_level_windows() if w not in probe.baseline and w != probe.top]
    return {"top": window_state(probe.top), "peer": window_state(probe.peer),
            "tree_nodes": len(flatten_tree(tree)) + 1, "focus": focus_state(probe.main.thread_id),
            "threads_now": len(now), "top_level_windows_new": new_windows}


def _drive_safely(probe: Probe) -> None:
    try:
        drive(probe)
    except Exception as exc:  # noqa: BLE001
        ERRORS.append(f"drive: {type(exc).__name__}: {exc}")
    finally:
        probe.close_event.set()


def run_editor_session(probe: Probe) -> None:
    driver = threading.Thread(target=_drive_safely, args=(probe,), name="probe-driver", daemon=True)
    driver.start()
    try:
        probe.plugin.show_editor(probe.close_event)  # the plugin's thread runs the message loop here
    except Exception as exc:  # noqa: BLE001
        ERRORS.append(f"show_editor: {type(exc).__name__}: {exc}")
    finally:
        probe.close_event.set()
        driver.join(timeout=DRIVER_JOIN_S)


def load_host() -> None:
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from app.hosting import vst3_objects, win_editor
    from app.hosting.vst3 import Vst3Plugin

    host.update(vst3_objects=vst3_objects, win_editor=win_editor, Vst3Plugin=Vst3Plugin)


def probe_plugin(path: str, window_state_name: str) -> dict:
    STATE["window"] = window_state_name
    ERRORS.clear()
    result: dict = {"plugin": Path(path).stem, "path": str(path), "window_state": window_state_name}
    log = EditLog()
    install_edit_recorder(log)
    install_show_override()
    baseline = set(top_level_windows())
    t0 = time.perf_counter()
    main = host["win_editor"].MainThread()
    try:
        plugin = host["Vst3Plugin"](str(path), main, RATE, BLOCK)
    except Exception as exc:  # noqa: BLE001
        result.update(status="LOAD_FAILED", error=f"{type(exc).__name__}: {exc}", errors=list(ERRORS))
        return result
    result["load_s"] = round(time.perf_counter() - t0, 2)
    result.update(name=plugin.name, vendor=plugin.vendor, is_instrument=bool(plugin.is_instrument),
                  has_editor=bool(plugin.has_editor))
    if plugin.has_editor:
        plugin.hidden_editor = window_state_name == "hidden"
        probe = Probe(plugin, main, log, baseline)
        run_editor_session(probe)
        result.update(probe.result)
    else:
        result["status"] = "NO_EDITOR"
    try:
        plugin.close()
    except Exception as exc:  # noqa: BLE001
        ERRORS.append(f"close: {type(exc).__name__}: {exc}")
    result["mouse_edits"] = _mouse_edits_summary(result.get("mouse"))
    result["keys_make_sound"] = {k: v.get("keys_make_sound") for k, v in result.get("keys", {}).items()}
    result["keys_delivered"] = {k: v.get("delivered_to_window_proc") for k, v in result.get("keys", {}).items()}
    result["errors"] = list(ERRORS)
    result.setdefault("status", "ERRORS" if ERRORS else "OK")
    return result


def _mouse_edits_summary(mouse) -> dict:
    if not mouse:
        return {}
    return {mode: {name: r.get("performEdit") for name, r in targets.items()} for mode, targets in mouse.items()}


def run_single(path: str, window_state_name: str) -> dict:
    os.environ["VEXT_ROOT"] = tempfile.mkdtemp(prefix="vext-editor-probe-")
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # as app/host_worker._prepare does
    except Exception:  # noqa: BLE001
        pass
    load_host()
    return probe_plugin(path, window_state_name)


# ---------------------------------------------------------------- driver
def _kill_tree(proc: subprocess.Popen) -> None:
    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        proc.kill()
    except OSError:
        pass


def run_child(path: Path, window_state_name: str) -> dict:
    env = dict(os.environ)
    env["VEXT_ROOT"] = tempfile.mkdtemp(prefix="vext-editor-probe-")
    cmd = [sys.executable, str(Path(__file__).resolve()), str(path), "--window", window_state_name]
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out_f, stderr=err_f, env=env,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        status = "done"
        try:
            proc.wait(timeout=CHILD_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            status = "TIMEOUT"
        out_f.seek(0)
        text = out_f.read().decode(errors="replace")
        err_f.seek(0)
        err_tail = err_f.read().decode(errors="replace")[-800:]
    line = next((ln[len(MARKER):] for ln in text.splitlines() if ln.startswith(MARKER)), None)
    if line:
        result = json.loads(line)
    else:
        result = {"plugin": path.stem, "path": str(path), "window_state": window_state_name,
                  "status": status, "stderr_tail": err_tail}
    if status == "TIMEOUT":
        result["status"] = "TIMEOUT"
    return result


def _key_cell(key: dict | None) -> str:
    """edits / sound / WM_KEYDOWN reaching the window procedure (of 14 presses)."""
    if not key:
        return "-"
    down = (key.get("delivered_to_window_proc") or {}).get("WM_KEYDOWN", 0)
    return f"{key.get('performEdit', '-')} edits / sound {key.get('keys_make_sound')} / KEYDOWN {down}"


def _cell(value) -> str:
    return "-" if value is None else str(value)


def _pair(d: dict, a: str, b: str) -> str:
    return f"{_cell(d.get(a))} / {_cell(d.get(b))}"


def markdown_table(results: list[dict]) -> str:
    head = ("| Plugin | Window | Status | Load s | Instr. | View | Resizable | Mouse post child / top | "
            "Mouse send child / top | Keys no focus | Keys focus | Keys sent | Render before | Render after | "
            "Cloaked | Monitor Hz | WARP | Threads new | Errors |")
    rows = [head, "|" + "---|" * (head.count("|") - 1)]
    for r in results:
        mouse = r.get("mouse_edits") or {}
        keys = r.get("keys") or {}
        view = r.get("attached", {}).get("view_client")
        attached = r.get("attached") or {}
        peer_state = r.get("peer_state") or {}
        top_state = (attached.get("top") or {})
        monitor = (top_state.get("monitor") or {}).get("refresh_hz")
        rows.append("| " + " | ".join([
            _cell(r.get("name") or r.get("plugin")), _cell(r.get("window_state")), _cell(r.get("status")),
            _cell(r.get("load_s")), _cell(r.get("is_instrument")),
            "x".join(str(v) for v in view) if view else "-",
            _cell(attached.get("resizable")),
            _pair(mouse.get("post", {}), "child", "top"), _pair(mouse.get("send", {}), "child", "top"),
            _key_cell(keys.get("without_focus")), _key_cell(keys.get("with_focus")),
            _key_cell(keys.get("sent_no_focus")),
            render_summary(r.get("renders_before") or {}), render_summary(r.get("renders_after") or {}),
            _cell((peer_state.get("cloaked") if peer_state else None) or top_state.get("cloaked")),
            _cell(monitor),
            _cell((attached.get("modules") or {}).get("warp_loaded")),
            _cell((attached.get("threads") or {}).get("created_after_show")),
            str(len(r.get("errors") or [])),
        ]) + " |")
    return "\n".join(rows)


def run_all() -> int:
    results = []
    for path in DEFAULT_PLUGINS:
        for state in WINDOW_STATES:
            print(f"probing {path.name} ({state}) ...", file=sys.stderr, flush=True)
            results.append(run_child(path, state))
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_file = OUT_DIR / f"{stamp}.json"
    out_file.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    print(markdown_table(results))
    print(f"\nraw JSON: {out_file}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("vst3", nargs="?", help="one .vst3 to probe (prints a PROBE_JSON line)")
    parser.add_argument("--window", choices=WINDOW_STATES, default="hidden")
    parser.add_argument("--all", action="store_true", help="drive every default plugin in both window states")
    args = parser.parse_args(argv)
    if args.all:
        return run_all()
    if not args.vst3:
        parser.error("give a .vst3 path, or --all")
    result = run_single(args.vst3, args.window)
    print(MARKER + json.dumps(result, default=str))
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
