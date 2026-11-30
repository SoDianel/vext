"""Out-of-process plugin host: loads ONE plugin, shows its real editor window,
plays audio through it (a local file, or live input: the in-app browser's
audio, streamed in by the backend) and can screenshot the editor.

  python -m app.host_worker <plugin path> [--format VST3|VST2|CLAP] [--name N]
         [--hint <catalog name>] [--waves <bundle name>] [--cache <folder>] [--probe]
         [--hidden] [--capture <png>]
  python -m app.host_worker --standby

Formats: VST3, VST2 and CLAP, all through VEXT's own ctypes hosts (app/hosting/vst3.py, vst2.py,
clap.py; their editor is embedded in a VEXT window). A VST3 bundle folder is opened through its inner
binary. A Waves bundle is opened through its WaveShell (--waves picks the shell plugin,
app/hosting/waves.py). --probe only loads the plugin, processes a little silence and exits
(plugin_host's background check).

--hidden: the editor's windows are kept off the screen (DWM-cloaked, see _Hold)
until the desktop shell has put them in its frame and posts REVEAL_MESSAGE to
the editor (or the "reveal" command comes, or REVEAL_FALLBACK_S pass). No
window ever flashes at the top-left before the frame adopts it.

--capture <png>: the picture job (plugin_host.pictures_*): opens the editor
cloaked (never shown), waits until it has rendered, saves it as <png> and
exits. No audio, no MIDI. Events: captured_auto {path, width, height, tries,
method} or error {message, code: blank | dialog | timeout | ...}.

--standby: a warm worker. Starts Python and imports the hosting modules, says
"ready", then waits for {"cmd":"load","path":...,"args":[...]} on stdin and
goes on as if started with those (plugin_host keeps one ready: opening a
plugin then skips process start-up and imports).

Runs as its own process (spawned by app/plugin_host.py) so a misbehaving plugin
can only take this process down, never the VEXT backend. Talks over pipes:
JSON lines in on stdin (commands), JSON lines out on stdout (events). Native
code writing to stdout can't corrupt them (see _take_stdout).

  commands: {"cmd":"play","source":"<audio file>","start_s":0, <AUDIO>,
             "envelope":[<EDIT>...], "loop":[start_s, end_s]|null, "dry":false,
             "until":[start_s, end_s]|null,  (until: a selection played once, it ends at end_s)
             "mix":{"path":"<recording WAV>","source":1.0,"recording":1.0}|null}
            (mix: the Audio tab's recording plays along with the file, into the plugin)
            {"cmd":"mix","source":1.0,"recording":0.0}  (its gains while it plays: the M buttons)
            (dry: no plugin, no gains: the Audio tab's recording played back as it is)
            {"cmd":"edit","envelope":[<EDIT>...]}   {"cmd":"loop","range":[start_s, end_s]|null}
            {"cmd":"record","on":true,"path":"<float WAV>","duration_s":187.2}   {"cmd":"record","on":false}
            {"cmd":"pause"}  {"cmd":"resume"}  {"cmd":"seek","seconds":12.5}
            {"cmd":"stop"}   {"cmd":"bypass","on":true}
            {"cmd":"live","on":true,"rate":48000, <AUDIO>}     {"cmd":"live","on":false}
            {"cmd":"instrument","on":true, <AUDIO>}  (render an instrument from MIDI; on:false stops)
            {"cmd":"reconfigure", <AUDIO>}   (whatever plays restarts with these settings)
            {"cmd":"midi","events":[[144,60,100],...]}   (the on-screen keyboard; no ack needed)
            {"cmd":"midi_inputs","inputs":"*"|["<id>",...],"channel":0..16,"block_pitchbend":bool}   {"cmd":"panic"}
            {"cmd":"tone"}   (Configuration's Test, mixed into what plays)
            {"cmd":"tap","path":"<ring file>"}   (the analysis ring every block is written to: app/analysis_tap.py)
            {"cmd":"capture","path":"<png>"}   {"cmd":"reveal"}   {"cmd":"quit"}
            {"cmd":"gain","in_db":0,"out_db":0,"auto_balance":false}   (any of them; see _Gains)
            <AUDIO> = "driver":"wasapi|wasapi_exclusive|directsound|mme|asio","device":"<id>",
                      "samplerate":48000,"blocksize":512,"safe":false,"buffer":"auto|25|50|100|200|400|800"
                      (see _open_stream; buffer: the Plugin buffer in ms, see _RenderQueue)
            <EDIT> = {"type":"fade_in|fade_out|gain","start_s":0,"end_s":1.5,"gain":0.8}   (envelope_gain)
  events:   status {message, dialog, seconds}   (while loading: progress, or a dialog to answer)
            loaded {is_instrument, accepts_midi, midi_out_capable, name, live_port, live_key, format, plugin_name,
                    load_s, no_output (an analyzer: fed the audio, the input is heard)}
            error {message, code}  (before loaded: why it can't open; code: plugin_host.ISSUE_CODES)
            probed {ok, format, plugin_name, load_s, is_instrument, has_editor}   (--probe only)
            rendered {ok, peak}   (--probe, instruments: it survived playing a note)
            editor {hwnd, width, height, hidden}   (once the editor window exists, again on
            resize; hidden: still cloaked, waiting for the frame)   revealed {how}
            ready {pid}   (--standby: imports done, waiting for "load")
            playing {dry, loop} / position {xruns, peak_out, rec_dirty, latency_ms, ahead_ms, target_ms,
                    starves, load_pct, render_peak_ms} / paused / resumed / stopped
            (file playback; rec_dirty: [first, end) frames of the recording written since the last one;
             ahead_ms / target_ms: what the Plugin buffer holds / aims at; starves: times it ran dry;
             load_pct: the plugin's render time as a share of real time; render_peak_ms: its slowest block)
            record {on, path, rate, frames, created, dirty}   (on: armed; rate/frames once its file is open)
            live_started {rate, out_rate, block, note} / live {stats, xruns, ahead_ms, target_ms, starves,
                    load_pct, render_peak_ms} / live_stopped
            instrument_started {note} / instrument {peak_out, xruns, held, latency_ms} / instrument_stopped
            midi {count, last, held, recent: [[t, device, [bytes]]]}   (MIDI activity, at most every 0.1 s)
            midi_inputs {open, failed: [{id, error}], available}   tone {audio}
            bypass / captured / error / ack / closed
            gain {in_db, out_db, auto_balance, balance_db, reduction_db}   (the periodic events
            position / live / instrument also carry balance_db and reduction_db)
            (every *_started / playing event carries "audio": the stream that opened
            {driver, device, device_name, hostapi, rate, block, safe, buffer_ms,
            latency_ms, buffer, target_ms}, and a "note" when the device, rate or mode had to fall back)

File playback, live input and an instrument's sound share the output and
exclude each other: starting one stops the other. MIDI (hardware
inputs opened here, and the "midi" command) reaches instruments, and VST2/CLAP
effects that take it, in whatever plays (_MidiRouter).

Live input: the worker listens on 127.0.0.1:<live_port>. A client sends
"<live_key>\\n", then raw interleaved float32 stereo at the live rate. The most
recent connection wins. A short buffer (see _LiveBuffer) absorbs the jitter, and
the Plugin buffer (_RenderQueue) runs the plugin ahead of the device with it.

File and live playback run two threads: a render thread (source or browser input
through the plugin, into the Plugin buffer, ahead of the device) and the output
thread (what the device gets: the analysis tap, test tone, peak, the heard position,
the periodic events). The plugin is called by one thread at a time (Player._plugin_lock).
Instruments are unchanged: one thread, no buffer (MIDI played live needs the lowest latency).

A command may carry an "id"; the worker answers with {"event":"ack","id":...,
"error":null|"<why>"} once the command has been applied (or refused), so the
backend can return the new state, or the reason. Commands without an id report
a failure as an "error" event instead.

The audio-device helpers below are also imported by the backend (to list
devices and validate the setting), so importing this module must have no side
effects: stdout is only taken over in main().
"""

import collections
import ctypes
import json
import math
import os
import secrets
import socket
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

WASAPI_HOST_NAME = "Windows WASAPI"
DIRECTSOUND_HOST_NAME = "Windows DirectSound"
NO_EDITOR_REASON = "it has no editor window of its own (VEXT shows plugins by their editor)"


_out_lock = threading.Lock()
_stdout = sys.stdout


def emit(event: str, **fields) -> None:
    with _out_lock:
        _stdout.write(json.dumps({"event": event, **fields}) + "\n")
        _stdout.flush()


# ---------- editor window ----------

EDITOR_DIAG_PASSES = ((1.5, "1.5s"), (4.0, "4s"))  # seconds after the reveal


def _editor_diag_pass(ed: int, label: str) -> None:
    """One render diagnostic pass, on a daemon thread (log only; see win_editor.diagnose_editor)."""
    try:
        if not _user32.IsWindow(ed):
            return
        from app.hosting import win_editor
        print(f"[editor] diag pass {label}", file=sys.stderr, flush=True)
        for line in win_editor.diagnose_editor(ed):
            print(line, file=sys.stderr, flush=True)
    except Exception as exc:  # noqa: BLE001 - diagnostics must never affect the editor
        print(f"[editor] diag pass failed: {exc!r}", file=sys.stderr, flush=True)


def _schedule_editor_diag(ed: int) -> None:
    try:
        for delay, label in EDITOR_DIAG_PASSES:
            timer = threading.Timer(delay, _editor_diag_pass, args=(ed, label))
            timer.daemon = True
            timer.start()
    except Exception as exc:  # noqa: BLE001
        print(f"[editor] diag schedule failed: {exc!r}", file=sys.stderr, flush=True)

# Private library objects, so the argtypes set here never leak into other code
# of the backend (which imports this module for the device helpers).
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

_ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_user32.EnumWindows.argtypes = [_ENUM_PROC, wintypes.LPARAM]
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.IsWindow.argtypes = [wintypes.HWND]
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.IsIconic.argtypes = [wintypes.HWND]
_user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.GetDC.argtypes = [wintypes.HWND]
_user32.GetDC.restype = wintypes.HDC
_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
_user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
_gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
_gdi32.CreateCompatibleDC.restype = wintypes.HDC
_gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
_gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
_gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
_gdi32.SelectObject.restype = wintypes.HGDIOBJ
_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
_gdi32.DeleteDC.argtypes = [wintypes.HDC]
_gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                             ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
_gdi32.CreateRectRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
_gdi32.CreateRectRgn.restype = wintypes.HRGN
_user32.GetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN]
_user32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
_user32.GetWindowRgnBox.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.RedrawWindow.argtypes = [wintypes.HWND, ctypes.c_void_p, wintypes.HRGN, wintypes.UINT]
RDW_INVALIDATE, RDW_UPDATENOW, RDW_ALLCHILDREN = 0x0001, 0x0100, 0x0080


def _redraw_editor_tree(hwnd) -> bool:
    """Invalidates an editor and all its children and repaints them now (after the reveal). Best-effort."""
    try:
        return bool(_user32.RedrawWindow(hwnd, None, None, RDW_INVALIDATE | RDW_ALLCHILDREN | RDW_UPDATENOW))
    except Exception:  # noqa: BLE001
        return False

_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
# 32-bit user32 has no *LongPtrW exports (they are macros for *LongW there): the
# 32-bit worker (32-bit plugins, see plugin_host.worker_command) uses those.
_PTR64 = ctypes.sizeof(ctypes.c_void_p) == 8
_set_window_long = _user32.SetWindowLongPtrW if _PTR64 else _user32.SetWindowLongW
_get_window_long = _user32.GetWindowLongPtrW if _PTR64 else _user32.GetWindowLongW
_set_window_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
_set_window_long.restype = ctypes.c_void_p
_get_window_long.argtypes = [wintypes.HWND, ctypes.c_int]
_get_window_long.restype = ctypes.c_void_p
_user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.CallWindowProcW.restype = ctypes.c_ssize_t
_user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.DefWindowProcW.restype = ctypes.c_ssize_t

_HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
_user32.SetWindowsHookExW.argtypes = [ctypes.c_int, _HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
_user32.SetWindowsHookExW.restype = wintypes.HHOOK
_user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
_user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
_user32.CallNextHookEx.restype = ctypes.c_ssize_t
_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
_user32.RegisterWindowMessageW.restype = wintypes.UINT
_user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 wintypes.UINT]
_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetClassNameW.restype = ctypes.c_int
_user32.GetParent.argtypes = [wintypes.HWND]
_user32.GetParent.restype = wintypes.HWND
_user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
_user32.GetWindow.restype = wintypes.HWND
_user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
_user32.SystemParametersInfoW.restype = wintypes.BOOL

PW_CLIENTONLY = 1
PW_RENDERFULLCONTENT = 2  # also captures DirectComposition / GPU-drawn content
GWLP_WNDPROC, GWLP_HWNDPARENT = -4, -8
GW_OWNER = 4
WM_SHOWWINDOW, WM_WINDOWPOSCHANGING, WM_WINDOWPOSCHANGED, WM_NCDESTROY = 0x0018, 0x0046, 0x0047, 0x0082
WM_TIMER = 0x0113
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0004, 0x0010
SWP_HIDEWINDOW, SWP_SHOWWINDOW = 0x0080, 0x0040
SPI_GETWORKAREA = 0x0030
WH_CBT, HCBT_CREATEWND = 5, 3
HCBT_ACTIVATE = 5
WS_CHILD = 0x40000000
HWND_MESSAGE = 0xFFFFFFFFFFFFFFFD
GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW, WS_EX_APPWINDOW, WS_EX_NOACTIVATE = 0x80, 0x40000, 0x08000000


def _held_window_style(style: int, forever: bool = False) -> int:
    """Held and capture editors stay out of the Windows taskbar while unowned."""
    extra = WS_EX_TOOLWINDOW | (WS_EX_NOACTIVATE if forever else 0)
    return (int(style or 0) | extra) & ~WS_EX_APPWINDOW


def _capture_window_style(style: int) -> int:
    """Capture editors are tools, never independent taskbar apps or focus targets."""
    return _held_window_style(style, forever=True)


def _capture_window(hwnd) -> None:
    if not hwnd:
        return
    if _hold.forever or (_hold.active and not _window_owner(int(hwnd))):
        style = _get_window_long(hwnd, GWL_EXSTYLE) or 0
        updated = _held_window_style(style, forever=_hold.forever)
        if updated != style:
            _set_window_long(hwnd, GWL_EXSTYLE, updated)


def _restore_unowned_window_style(hwnd) -> None:
    """Restores normal taskbar eligibility if an editor is revealed frameless/unowned."""
    if not hwnd or _hold.forever or _window_owner(int(hwnd)):
        return
    style = _get_window_long(hwnd, GWL_EXSTYLE) or 0
    updated = style & ~(WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
    if updated != style:
        _set_window_long(hwnd, GWL_EXSTYLE, updated)
DWMWA_CLOAK, DWMWA_CLOAKED = 13, 14
# The desktop shell posts this to the editor window once it has put it in its
# frame (plugin_frame.rs, REVEAL_MESSAGE there: same name): the editor shows.
REVEAL_MESSAGE = _user32.RegisterWindowMessageW("VEXT.RevealEditor")
# Sibling message (and "hold" stdin command): re-cloak and re-arm acknowledged reveal.
HOLD_MESSAGE = _user32.RegisterWindowMessageW("VEXT.HoldEditor")
# --hidden without a frame that ever reveals it (the shell failed to adopt it):
# shown anyway this long after the editor was first reported.
REVEAL_FALLBACK_S = 8.0
GRAPH_UNOWNED_WARN_S = 15.0


class _WINDOWPOS(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("insert_after", wintypes.HWND), ("x", ctypes.c_int), ("y", ctypes.c_int),
                ("cx", ctypes.c_int), ("cy", ctypes.c_int), ("flags", wintypes.UINT)]


class _CREATESTRUCTW(ctypes.Structure):
    # lpszName and lpszClass are c_void_p, NEVER LPCWSTR: Win32 passes integer atoms
    # (MAKEINTATOM <= 0xFFFF, e.g. 0x8000 for menus or preset popups) in lpszClass,
    # and ctypes LPCWSTR runs wcslen() on the integer -> 0xc0000005 / 0xc000041d crash.
    _fields_ = [("lpCreateParams", wintypes.LPVOID), ("hInstance", wintypes.HINSTANCE), ("hMenu", wintypes.HMENU),
                ("hwndParent", wintypes.HWND), ("cy", ctypes.c_int), ("cx", ctypes.c_int), ("y", ctypes.c_int),
                ("x", ctypes.c_int), ("style", wintypes.LONG), ("lpszName", ctypes.c_void_p),
                ("lpszClass", ctypes.c_void_p), ("dwExStyle", wintypes.DWORD)]


class _CbtCreateWndW(ctypes.Structure):
    _fields_ = [("lpcs", ctypes.POINTER(_CREATESTRUCTW)), ("hwndInsertAfter", wintypes.HWND)]


_dwm = None


def _cloak(hwnd, on: bool) -> bool:
    """DWM-cloaks a window of this process (or uncloaks it). A cloaked window is
    still "visible" to its program (no hide: JUCE would take that as closed),
    DWM still composes it (PrintWindow captures it, GPU content included), but
    nothing of it reaches the screen and it gets no mouse input. Windows only
    lets a process cloak its own windows."""
    global _dwm
    if _dwm is None:
        _dwm = ctypes.WinDLL("dwmapi")
        _dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        _dwm.DwmSetWindowAttribute.restype = ctypes.c_long
    if on and "cloak" in os.environ.get("VEXT_DEV_HOLD_OFF", ""):  # dev switch (tools/dev/editor_probe.py) only
        return True  # pretend: the hold's bookkeeping still runs, nothing is cloaked
    value = wintypes.BOOL(bool(on))
    return _dwm.DwmSetWindowAttribute(hwnd, DWMWA_CLOAK, ctypes.byref(value), ctypes.sizeof(value)) == 0


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
    ]


def _window_owner(hwnd: int) -> int:
    """Returns the non-zero owner or parent HWND if a frame has adopted `hwnd`, else 0."""
    if not hwnd:
        return 0
    parent_fn = getattr(_user32, "GetWindowLongPtrW" if _PTR64 else "GetWindowLongW", None)
    hwnd_parent = parent_fn(hwnd, GWLP_HWNDPARENT) if parent_fn is not None else _get_window_long(hwnd, GWLP_HWNDPARENT)
    return int(
        (_user32.GetWindow(hwnd, GW_OWNER) or 0)
        or (_user32.GetParent(hwnd) or 0)
        or (hwnd_parent or 0)
    )


def _is_message_only(hwnd: int) -> bool:
    return ((_user32.GetParent(hwnd) or 0) & 0xFFFFFFFFFFFFFFFF) == HWND_MESSAGE


def _window_thread(hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    return int(_user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or 0)


def _is_owned_by(hwnd: int, editor_hwnd: int) -> bool:
    """True if `hwnd` is owned by `editor_hwnd` (directly or via an owned popup chain)."""
    if not hwnd or not editor_hwnd or int(hwnd) == int(editor_hwnd):
        return False
    cur = int(hwnd)
    seen = {cur}
    for _ in range(16):
        owner = int(_user32.GetWindow(cur, GW_OWNER) or 0)
        if owner == int(editor_hwnd):
            return True
        if not owner or owner in seen:
            return False
        seen.add(owner)
        cur = owner
    return False


def _centre_on_work_area(hwnd: int) -> None:
    """Centres `hwnd` on the primary monitor's work area before an unowned reveal."""
    wa = wintypes.RECT()
    if not _user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(wa), 0):
        return
    wr = wintypes.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(wr)):
        return
    width = max(0, wr.right - wr.left)
    height = max(0, wr.bottom - wr.top)
    x = wa.left + max(0, (wa.right - wa.left - width) // 2)
    y = wa.top + max(0, (wa.bottom - wa.top - height) // 2)
    _user32.SetWindowPos(hwnd, None, x, y, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)


def _process_owned_windows(editor_hwnd: int) -> list[int]:
    """Top-level windows of this process owned by `editor_hwnd`."""
    if not editor_hwnd:
        return []
    pid = os.getpid()
    found: list[int] = []

    @_ENUM_PROC
    def visit(hwnd, _):
        owner_pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
        if owner_pid.value == pid and _is_owned_by(int(hwnd), editor_hwnd):
            found.append(int(hwnd))
        return True

    _user32.EnumWindows(visit, 0)
    return found


def _client_size(hwnd) -> tuple[int, int]:
    rect = wintypes.RECT()
    if not _user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return 0, 0
    return rect.right - rect.left, rect.bottom - rect.top


def _biggest_window() -> int | None:
    """The biggest visible top-level window of this process: the plugin editor."""
    pid = os.getpid()
    best = {"hwnd": None, "area": 0}

    @_ENUM_PROC
    def visit(hwnd, _):
        if not _user32.IsWindowVisible(hwnd):
            return True
        owner = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value != pid:
            return True
        width, height = _client_size(hwnd)
        if width * height > best["area"]:
            best.update(hwnd=hwnd, area=width * height)
        return True

    _user32.EnumWindows(visit, 0)
    return best["hwnd"]


class _Editor:
    """The editor window, found once and then remembered. The desktop shell
    re-owns it, strips its caption and may hide it (minimize) from outside the
    process, so it isn't searched again while it still exists: a new search
    could pick another window (or none, while it is hidden).

    Hiding it must not close it. A plugin's own window code may treat "hidden
    from outside" (the shell minimizing it, or Windows when its owner is
    minimized) as closed. So once found, the window is subclassed: hide
    notifications (WM_WINDOWPOSCHANGING/CHANGED carrying SWP_HIDEWINDOW) go
    straight to DefWindowProc, past the plugin. The window still really hides
    and shows again; the plugin just never notices.

    `ready` is set once the editor is on screen (or its loop is over).

    The same window procedure serves _Hold: windows it subclasses at creation
    are cloaked when they are first shown, and REVEAL_MESSAGE uncloaks them."""

    def __init__(self):
        self._lock = threading.Lock()
        self._sub_lock = threading.Lock()
        self.hwnd: int | None = None
        self._original: dict[int, int] = {}  # hwnd -> its original window procedure
        self._proc = _WNDPROC(self._window_proc)  # referenced here so it's never collected
        # VST2/CLAP (app/hosting): the editor is VEXT's own window, known by the
        # plugin object; it is never searched for, and needs no subclassing.
        self.owner = None
        self.ready = threading.Event()

    def find(self) -> int | None:
        with self._lock:
            owner = self.owner
            if owner is not None and not getattr(owner, "floating_editor", False):
                self.hwnd = getattr(owner, "editor_hwnd", None)
                return self.hwnd
            if self.hwnd and _user32.IsWindow(self.hwnd):
                return self.hwnd
            self.hwnd = _biggest_window()
            if owner is not None:  # a floating CLAP editor: the plugin's own window, closed by the plugin
                return self.hwnd
            if self.hwnd:
                self.subclass(self.hwnd)
            return self.hwnd

    def subclass(self, hwnd: int) -> None:
        """Puts _window_proc in front of the window's own procedure (once)."""
        with self._sub_lock:
            if hwnd in self._original:
                return
            # Recorded before the swap: the new procedure may run at once.
            original = _get_window_long(hwnd, GWLP_WNDPROC)
            if original:
                self._original[hwnd] = original
                _set_window_long(hwnd, GWLP_WNDPROC, ctypes.cast(self._proc, ctypes.c_void_p))

    def _is_editor_hwnd(self, hwnd: int) -> bool:
        ed = self.hwnd
        if not ed and self.owner is not None and not getattr(self.owner, "floating_editor", False):
            ed = getattr(self.owner, "editor_hwnd", None)
        return bool(ed and int(hwnd) == int(ed))

    def unsubclass_others(self) -> None:
        """Gives every subclassed window but the editor its own procedure back
        (the ones _Hold caught besides it), unless someone subclassed it since."""
        ours = ctypes.cast(self._proc, ctypes.c_void_p).value
        with self._sub_lock:
            for hwnd, original in list(self._original.items()):
                if self._is_editor_hwnd(hwnd) or not _user32.IsWindow(hwnd):
                    continue
                if _get_window_long(hwnd, GWLP_WNDPROC) == ours:
                    _set_window_long(hwnd, GWLP_WNDPROC, original)
                    self._original.pop(hwnd, None)

    def _reveal_window(self, wparam, lparam=0):
        if wparam == 0:
            reveal_source = "frame"
        else:
            reveal_source = "command" if wparam == 1 else "fallback"
        _hold.reveal(reveal_source, frameless=bool(lparam))
        return 0

    def _handle_windowpos(self, hwnd: int, msg: int, lparam: int) -> bool:
        flags = _WINDOWPOS.from_address(lparam).flags
        is_editor = self._is_editor_hwnd(hwnd)
        if flags & SWP_HIDEWINDOW and is_editor:
            return True
        if msg == WM_WINDOWPOSCHANGING and flags & SWP_SHOWWINDOW:
            _hold.on_show(hwnd)
        elif msg == WM_WINDOWPOSCHANGED and is_editor:
            _hold.check_reveal()
        return False

    def _window_proc(self, hwnd, msg, wparam, lparam):
        original = self._original.get(hwnd)
        if original is None:  # not ours (can't happen): behave like a plain window
            return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        try:
            if msg == REVEAL_MESSAGE:
                return self._reveal_window(wparam, lparam)
            if msg == HOLD_MESSAGE:
                _hold.hold()
                return 0
            if msg in (WM_WINDOWPOSCHANGING, WM_WINDOWPOSCHANGED) and lparam:
                if self._handle_windowpos(hwnd, msg, lparam):
                    return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)
            elif msg == WM_SHOWWINDOW and wparam:
                _hold.on_show(hwnd)
            elif msg == WM_TIMER and self._is_editor_hwnd(hwnd):
                _hold.check_reveal()
            elif msg == WM_NCDESTROY:  # the window's last message: put the original back
                _set_window_long(hwnd, GWLP_WNDPROC, original)
                with self._sub_lock:
                    self._original.pop(hwnd, None)
        except Exception:  # noqa: BLE001 - never let an exception reach the plugin's message loop
            pass
        return _user32.CallWindowProcW(original, hwnd, msg, wparam, lparam)

    def visible(self, hwnd) -> bool:
        """Shown and not minimized (the shell hides it while its frame is minimized)."""
        return bool(_user32.IsWindowVisible(hwnd)) and not _user32.IsIconic(hwnd)


_editor = _Editor()


def _cs_class_name(hwnd: int, raw_cls) -> str:
    """Window class name for HCBT_CREATEWND without dereferencing Win32 atoms (<= 0xFFFF)."""
    if isinstance(raw_cls, str):
        return raw_cls
    if not raw_cls or (isinstance(raw_cls, int) and raw_cls <= 0xFFFF):
        return ""
    if hasattr(_user32, "GetClassNameW"):
        buf = ctypes.create_unicode_buffer(64)
        n = _user32.GetClassNameW(hwnd, buf, 64)
        return buf.value if n > 0 else ""
    return ""


class _Hold:
    """Keeps the editor off the screen until the desktop shell has placed it
    (--hidden), or for good (--capture: the picture job).

    Before: the editor was shown at
    once, at the top-left of the screen, and the frame adopted it ~0.2 s later:
    a visible jump. Now a CBT hook on the main thread (the thread that creates
    the editor) subclasses every top-level window as it is created, and the
    subclass cloaks it (DWM) when it is first shown, before anything reaches
    the screen. No hide, no move: JUCE sees a normal visible window. The frame
    places the cloaked editor, shows itself, then posts REVEAL_MESSAGE; the
    "reveal" command (no frame) and REVEAL_FALLBACK_S do the same. Once
    revealed, the hook goes and later windows (menus, popups) show normally.
    Whatever else was cloaked is freed too (a login dialog made while holding:
    shown ones get the editor as owner), and a lightweight hook on the editor's
    thread makes the editor the owner of later unowned top-levels (_own_new_window).

    start() runs on the main thread before the windows exist: for the
    Playground right before the editor opens (loading dialogs still show), for
    the picture job before loading (a license dialog stays hidden too; the job
    gives up on it)."""

    def __init__(self):
        self.active = False
        self.forever = False
        self._hook = None
        self._held: set[int] = set()
        self._cloaked: set[int] = set()
        self._pending: str | None = None  # consumed by _watch_editor once the editor appears
        self._intent: str | None = None   # acknowledged reveal intent ("frame" | "command")
        self._frameless: bool = False
        self._lock = threading.Lock()
        self._cbt = _HOOKPROC(self._on_cbt)
        self._own_hook = None  # after the reveal: new unowned top-levels get the editor as owner
        self._own_cbt = _HOOKPROC(self._on_own_cbt)
        self._own_wp = _WNDPROC(self._own_window_proc)
        self._own_pending: dict[int, int] = {}  # new window -> its own procedure, until its first message
        self.revealed = threading.Event()

    def start(self, forever: bool = False) -> None:
        self.forever = forever
        with self._lock:
            self._pending = None
            self._intent = None
            self._frameless = False
            self.revealed.clear()
        kernel32 = ctypes.WinDLL("kernel32")
        self._hook = _user32.SetWindowsHookExW(WH_CBT, self._cbt, None, kernel32.GetCurrentThreadId())
        self.active = bool(self._hook)  # no hook: the editor shows the old way

    @staticmethod
    def _editor_hwnd() -> int | None:
        hwnd = _editor.hwnd
        if not hwnd and _editor.owner is not None and not getattr(_editor.owner, "floating_editor", False):
            hwnd = getattr(_editor.owner, "editor_hwnd", None)
        return int(hwnd) if hwnd else None

    def _on_cbt(self, code, wparam, lparam):
        try:
            if code == HCBT_ACTIVATE and self.forever:
                return 1  # JUCE/plugin toFront calls must not steal focus during capture.
            if code == HCBT_CREATEWND and self.active and wparam and lparam:
                cs = ctypes.cast(lparam, ctypes.POINTER(_CbtCreateWndW)).contents.lpcs.contents
                message_only = ((cs.hwndParent or 0) & 0xFFFFFFFFFFFFFFFF) == 0xFFFFFFFFFFFFFFFD  # HWND_MESSAGE
                if not cs.style & WS_CHILD and not message_only:
                    cs.dwExStyle = _held_window_style(cs.dwExStyle, forever=self.forever)
                    _capture_window(int(wparam))
                    with self._lock:
                        self._held.add(int(wparam))
                        if _cloak(int(wparam), True):
                            self._cloaked.add(int(wparam))
                    _editor.subclass(int(wparam))
        except Exception:  # noqa: BLE001 - the hook must always pass the event on
            pass
        return _user32.CallNextHookEx(self._hook, code, wparam, lparam)

    def _on_own_cbt(self, code, wparam, lparam):
        try:
            if code == HCBT_CREATEWND and wparam and lparam and not self.forever:
                cs = ctypes.cast(lparam, ctypes.POINTER(_CbtCreateWndW)).contents.lpcs.contents
                self._own_new_window(cs, int(wparam))
        except Exception:  # noqa: BLE001 - the hook must always pass the event on
            pass
        return _user32.CallNextHookEx(self._own_hook, code, wparam, lparam)

    def _own_new_window(self, cs, hwnd: int) -> bool:
        """A plugin dialog/popup/file chooser with no owner is about to exist:
        makes the editor its owner, so it stacks above the editor and VEXT's frame
        instead of behind them (the worker is never the foreground process).
        Windows ignores a CREATESTRUCT.hwndParent change here, and refuses
        SetWindowLongPtr this early, so _own_proc does it on the window's first
        message and then takes itself out. Children, message-only windows,
        windows with an explicit owner and tooltips are left alone."""
        if cs.style & WS_CHILD or cs.hwndParent:
            return False  # a child, an explicit owner, or HWND_MESSAGE
        ed = self._editor_hwnd()
        if not ed or ed == hwnd or not _user32.IsWindow(ed):
            return False
        name = _cs_class_name(hwnd, cs.lpszClass)
        if name.lower() == "tooltips_class32":
            return False
        original = _get_window_long(hwnd, GWLP_WNDPROC)
        if not original:
            return False
        self._own_pending[hwnd] = original
        _set_window_long(hwnd, GWLP_WNDPROC, ctypes.cast(self._own_wp, ctypes.c_void_p))
        return True

    def _own_window_proc(self, hwnd, msg, wparam, lparam):
        original = self._own_pending.pop(int(hwnd), 0)
        if not original:
            return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        try:
            ed = self._editor_hwnd()
            if ed and _user32.IsWindow(ed) and not _window_owner(hwnd):
                _set_window_long(hwnd, GWLP_HWNDPARENT, ed)
            if _get_window_long(hwnd, GWLP_WNDPROC) == ctypes.cast(self._own_wp, ctypes.c_void_p).value:
                _set_window_long(hwnd, GWLP_WNDPROC, original)
        except Exception:  # noqa: BLE001 - never let an exception reach the plugin's message loop
            pass
        return _user32.CallWindowProcW(original, hwnd, msg, wparam, lparam)

    def _start_own_hook(self, ed: int) -> None:
        tid = _window_thread(ed)  # the editor's thread: the one the plugin creates its dialogs on
        if not tid or self.forever:
            return
        with self._lock:
            if self._own_hook:
                return
            self._own_hook = _user32.SetWindowsHookExW(WH_CBT, self._own_cbt, None, tid)

    def stop_own_hook(self) -> None:
        with self._lock:
            hook, self._own_hook = self._own_hook, None
        if hook:
            _user32.UnhookWindowsHookEx(hook)

    def on_show(self, hwnd: int) -> None:
        """A held window is about to show (its own thread): cloak it first."""
        _capture_window(hwnd)
        post_args = None
        with self._lock:
            if not self.active or hwnd not in self._held:
                return
            already = hwnd in self._cloaked
            if _cloak(hwnd, True):
                self._cloaked.add(hwnd)
            if not already and hwnd in self._cloaked and self._intent and not self.forever:
                post_args = (self._intent, self._frameless)
        if post_args is not None:
            intent, frameless = post_args
            ed = self._editor_hwnd()
            if ed == int(hwnd) and (frameless or _window_owner(ed)):
                wparam = {"frame": 0, "command": 1}.get(intent, 1)
                _user32.PostMessageW(ed, REVEAL_MESSAGE, wparam, 1 if frameless else 0)

    def cloaked(self, hwnd) -> bool:
        return int(hwnd or 0) in self._cloaked

    def _can_reveal_locked(self, ed: int | None, source: str, owner: int) -> tuple[bool, bool]:
        if not ed or ed not in self._cloaked:
            if source != "fallback":
                self._intent = source
            return False, False
        if source == "fallback":
            return (owner == 0, owner == 0)
        if owner == 0 and not self._frameless:
            self._intent = source
            return False, False
        return True, owner == 0

    def _release_strays(self, ed: int) -> None:
        """Nothing we cloaked stays cloaked (self._lock held): a login dialog or
        popup the plugin made while holding is unowned, so the editor's reveal
        would leave it invisible, and modal over the editor. A shown one gets the
        editor as owner (it stacks above it) and shows; a hidden one is just
        uncloaked (cloaking only matters while it is visible) and forgotten."""
        for hwnd in list(self._cloaked):
            if not _user32.IsWindow(hwnd):
                visible = False
            else:
                visible = bool(_user32.IsWindowVisible(hwnd)) and not _is_message_only(hwnd)
                if visible and not _window_owner(hwnd) and not _get_window_long(hwnd, GWL_STYLE) & WS_CHILD:
                    _set_window_long(hwnd, GWLP_HWNDPARENT, ed)
                _cloak(hwnd, False)
            self._cloaked.discard(hwnd)
            if not visible:
                self._held.discard(hwnd)

    def _uncloak_editor(self, ed: int, centre: bool, source: str) -> None:
        if centre:
            _restore_unowned_window_style(ed)
            _centre_on_work_area(ed)
        with self._lock:
            if not self.active or self.forever:
                return
            targets = [h for h in self._cloaked if h == ed or _is_owned_by(h, ed)]
            for hwnd in targets:
                _cloak(hwnd, False)
                self._cloaked.discard(hwnd)
            kicked = 0
            try:
                if os.environ.get("VEXT_DEV_NO_KICK") == "1":  # dev switch (tools/dev/editor_probe.py) only
                    raise RuntimeError("skipped by VEXT_DEV_NO_KICK")
                from app.hosting import win_editor
                # JUCE 8 D2D editors attached while cloaked (see helper): the count is logged below.
                kicked = int(win_editor.restart_child_presenters(ed))
            except Exception as exc:  # noqa: BLE001  best-effort: must never break the reveal
                print(f"[editor] reveal: child presenter kick failed: {exc!r}", file=sys.stderr, flush=True)
            self._release_strays(ed)
            self.active = False
            self._pending = None
            self._intent = None
            self._frameless = False
            hook, self._hook = self._hook, None
        if hook:
            _user32.UnhookWindowsHookEx(hook)
        self._start_own_hook(ed)
        _editor.unsubclass_others()
        # Outside the lock: UPDATENOW can dispatch paint messages synchronously into the editor's procedures.
        redrawn = _redraw_editor_tree(ed)
        print(f"[editor] reveal: kicked {kicked} child presenter(s), "
              f"{'redrawn' if redrawn else 'redraw failed'}", file=sys.stderr, flush=True)
        if kicked == 0:
            print("[editor] reveal: no direct child presenter found (editor may not repaint)",
                  file=sys.stderr, flush=True)
        self.revealed.set()
        if source == "fallback":
            emit("revealed", how="fallback", fallback=True, kicked=kicked)
        else:
            emit("revealed", how=source, kicked=kicked)
        _schedule_editor_diag(ed)

    def reveal(self, how: str, frameless: bool | None = None) -> None:
        """Reveals the editor and its owned windows once shown and adopted (or frameless)."""
        source = "fallback" if how == "timeout" else how
        ed = self._editor_hwnd()
        owner = _window_owner(ed) if ed else 0
        with self._lock:
            if not self.active or self.forever:
                return
            if frameless is not None:
                self._frameless = bool(frameless)
            allowed, centre = self._can_reveal_locked(ed, source, owner)
        if allowed and ed is not None:
            self._uncloak_editor(ed, centre, source)

    def check_reveal(self) -> None:
        """Main-thread check: uncloaks once ownership appears after a reveal intent."""
        with self._lock:
            if not self.active or self.forever or not self._intent:
                return
            intent = self._intent
            frameless = self._frameless
        self.reveal(intent, frameless=frameless)

    def hold(self) -> None:
        """Re-cloaks the editor and re-arms acknowledged reveal (main thread)."""
        if self.forever:
            return
        self.stop_own_hook()  # holding windows is the cloak hook's job again
        hwnd = self._editor_hwnd() or _editor.find()
        if hwnd and _user32.IsWindow(hwnd):
            _editor.subclass(int(hwnd))
        with self._lock:
            self._pending = None
            self._intent = None
            self._frameless = False
            self.revealed.clear()
            if hwnd and _user32.IsWindow(hwnd):
                hwnd_i = int(hwnd)
                for target in [hwnd_i, *_process_owned_windows(hwnd_i)]:
                    self._held.add(target)
                    if _cloak(target, True):
                        self._cloaked.add(target)
            hook = self._hook
            if not hook:
                kernel32 = ctypes.WinDLL("kernel32")
                hook = _user32.SetWindowsHookExW(WH_CBT, self._cbt, None, kernel32.GetCurrentThreadId())
                self._hook = hook
            self.active = bool(hook) or bool(self._cloaked)
            targets = [int(hwnd), *_process_owned_windows(int(hwnd))] if hwnd and _user32.IsWindow(hwnd) else []
        for target in targets:
            _capture_window(target)

    def request_hold(self, main_thread=None) -> None:
        """From any thread: re-cloaks the editor and re-arms acknowledged reveal."""
        if self.forever:
            return
        hwnd = self._editor_hwnd() or _editor.find()
        if hwnd and int(hwnd) in self._original_targets():
            _user32.PostMessageW(hwnd, HOLD_MESSAGE, 0, 0)
            return
        if main_thread is not None:
            main_thread.post(self.hold)
            return
        with self._lock:
            self._pending = None
            self._intent = None
            self._frameless = False
            self.revealed.clear()

    def request_reveal(self, how: str = "command", frameless: bool | None = None) -> None:
        """From any thread: records reveal intent or asks the editor's thread to reveal."""
        source = "fallback" if how == "timeout" else how
        with self._lock:
            if not self.active or self.forever:
                return
            if frameless is not None:
                self._frameless = bool(frameless)
            use_frameless = self._frameless
            hwnd = self._editor_hwnd()
            ready = bool(hwnd and int(hwnd) in self._original_targets())
            if not ready:
                if source != "fallback":
                    self._pending = source
                    self._intent = source
                return
            if source != "fallback":
                self._intent = source
        _user32.PostMessageW(hwnd, REVEAL_MESSAGE, {"frame": 0, "command": 1}.get(source, 2),
                             1 if use_frameless else 0)

    def _original_targets(self) -> set:
        return set(_editor._original)

    def uncloak_all(self, bottom: bool = False) -> None:
        """The picture job's fallback (cloaked capture stayed blank): really show
        the windows, at the bottom of the z-order, without activating them."""
        with self._lock:
            targets = list(self._cloaked)
            self._cloaked.clear()
            self.active = False
        for hwnd in targets:
            _capture_window(hwnd)  # GPU fallback must not add a taskbar button either.
            _cloak(hwnd, False)
            if bottom:
                _user32.SetWindowPos(hwnd, wintypes.HWND(1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)  # HWND_BOTTOM


_hold = _Hold()


# The desktop shell's frame (plugin_frame.rs, HOTKEY_MESSAGE there: same name) hears Space
# pressed in the editor through this message (wParam: its number) and tells the page.
HOTKEY_MESSAGE = _user32.RegisterWindowMessageW("VEXT.Hotkey")
WH_GETMESSAGE, PM_REMOVE, VK_SPACE = 3, 1, 0x20
WM_NULL, WM_KEYDOWN, WM_KEYUP, WM_CHAR = 0x0000, 0x0100, 0x0101, 0x0102
GA_ROOT = 2
_user32.GetFocus.restype = wintypes.HWND
_user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
_user32.GetAncestor.restype = wintypes.HWND
_user32.GetKeyState.argtypes = [ctypes.c_int]
_user32.GetKeyState.restype = ctypes.c_short


class _SpaceKey:
    """Space is VEXT's Play / Stop, even while the plugin's editor has the
    keyboard: a message hook on the main thread (the editor's thread) turns
    it into WM_NULL before the plugin sees it (a plugin that wants Space, e.g. a text
    field, never gets it), and each press is reported: `hotkey {seq}` to the
    backend (host state `space_seq`) and HOTKEY_MESSAGE to the frame, which
    owns the editor, for the page at once. With Ctrl / Alt / Win it is the
    plugin's."""

    def __init__(self):
        self.seq = 0
        self._hook = None
        self._proc = _HOOKPROC(self._on_key)

    def start(self) -> None:
        kernel32 = ctypes.WinDLL("kernel32")
        self._hook = _user32.SetWindowsHookExW(WH_GETMESSAGE, self._proc, None, kernel32.GetCurrentThreadId())

    @staticmethod
    def _modified() -> bool:
        return any(_user32.GetKeyState(vk) & 0x8000 for vk in (0x11, 0x12, 0x5B, 0x5C))  # Ctrl, Alt, Win

    def _on_key(self, code, wparam, lparam):
        try:
            if code >= 0 and lparam:
                msg = ctypes.cast(lparam, ctypes.POINTER(wintypes.MSG)).contents
                space = (msg.message in (WM_KEYDOWN, WM_KEYUP) and msg.wParam == VK_SPACE) or (
                    msg.message == WM_CHAR and msg.wParam == 0x20)
                if space and not self._modified():
                    if wparam == PM_REMOVE and msg.message == WM_KEYDOWN and not msg.lParam & (1 << 30):  # not a repeat
                        self._pressed()
                    msg.message = WM_NULL  # swallowed: never reaches the plugin
        except Exception:  # noqa: BLE001 - the hook must always pass the message on
            pass
        return _user32.CallNextHookEx(self._hook, code, wparam, lparam)

    def _pressed(self) -> None:
        self.seq += 1
        emit("hotkey", key="space", seq=self.seq)
        root = _user32.GetAncestor(_user32.GetFocus(), GA_ROOT)
        frame = _user32.GetWindow(root, GW_OWNER) if root else None
        if frame:
            pid = wintypes.DWORD()
            _user32.GetWindowThreadProcessId(frame, ctypes.byref(pid))
            if pid.value != os.getpid():  # the shell's frame, not one of the plugin's own windows
                _user32.PostMessageW(frame, HOTKEY_MESSAGE, self.seq, 0)


_space = _SpaceKey()


def _check_graph_unowned(hwnd: int, graph: bool, unowned_since: float | None, warned: bool):
    if not graph or not _hold.active or _hold.forever or _window_owner(hwnd):
        return None, False if not _hold.active else warned
    now = time.monotonic()
    if unowned_since is None:
        return now, warned
    if not warned and now - unowned_since >= GRAPH_UNOWNED_WARN_S:
        emit("warning", message=f"Graph editor 0x{int(hwnd):x} still unowned after {int(GRAPH_UNOWNED_WARN_S)} s",
             hwnd=int(hwnd))
        warned = True
    return unowned_since, warned


def _watch_editor(stop: threading.Event, graph: bool = False) -> None:
    """Reports the editor window as soon as it exists, and again whenever its
    client size changes (physical pixels; the worker is DPI aware). Looks
    often until it's there: the plugin's audio waits for it (_Editor.ready).
    A held editor (--hidden) is revealed after REVEAL_FALLBACK_S if the frame
    never did it."""
    last = None
    fallback = None
    unowned_since = None
    warned = False
    while True:
        hwnd = _editor.find()
        if hwnd:
            if _hold.active and not _window_owner(hwnd):
                _capture_window(hwnd)
            last = _report_editor_size(hwnd, last)
            fallback = _reveal_editor_when_ready(fallback, graph)
            unowned_since, warned = _check_graph_unowned(hwnd, graph, unowned_since, warned)
        if stop.wait(0.25 if _editor.ready.is_set() else 0.03):
            if fallback is not None:
                fallback.cancel()
            return


def _print_window(hwnd, width: int, height: int):
    """The window's client area rendered by PrintWindow (works while covered by
    other windows), or None if that failed or came back blank."""
    from PIL import Image

    screen_dc = _user32.GetDC(None)
    mem_dc = _gdi32.CreateCompatibleDC(screen_dc)
    bitmap = _gdi32.CreateCompatibleBitmap(screen_dc, width, height)
    try:
        previous = _gdi32.SelectObject(mem_dc, bitmap)
        ok = _user32.PrintWindow(hwnd, mem_dc, PW_CLIENTONLY | PW_RENDERFULLCONTENT)
        _gdi32.SelectObject(mem_dc, previous)  # GetDIBits needs the bitmap deselected
        if not ok:
            return None
        header = _BITMAPINFOHEADER(biSize=ctypes.sizeof(_BITMAPINFOHEADER), biWidth=width,
                                   biHeight=-height, biPlanes=1, biBitCount=32)  # top-down, BI_RGB
        pixels = ctypes.create_string_buffer(width * height * 4)
        if not _gdi32.GetDIBits(mem_dc, bitmap, 0, height, pixels, ctypes.byref(header), 0):
            return None
    finally:
        _gdi32.DeleteObject(bitmap)
        _gdi32.DeleteDC(mem_dc)
        _user32.ReleaseDC(None, screen_dc)
    image = Image.frombuffer("RGB", (width, height), pixels.raw, "raw", "BGRX", 0, 1)
    if all(low == high for low, high in image.getextrema()):
        return None  # one flat colour: the content wasn't rendered into the bitmap
    return image


def _grab_screen(hwnd, width: int, height: int):
    """Fallback: raise the (visible) window and copy its client area from the screen."""
    from PIL import ImageGrab

    _user32.SetForegroundWindow(hwnd)
    threading.Event().wait(0.3)  # let GPU-drawn UIs repaint after being raised
    origin = wintypes.POINT(0, 0)
    _user32.ClientToScreen(hwnd, ctypes.byref(origin))
    box = (origin.x, origin.y, origin.x + width, origin.y + height)
    return ImageGrab.grab(bbox=box, all_screens=True)


class _whole_editor:
    """While capturing: an editor the desktop shell scrolls in its frame (a
    window region smaller than its client area, plugin_frame.rs clip) only
    paints the part that shows, so PrintWindow would give the rest black. For
    the capture it is cloaked (off the screen: the frame's body shows for a
    moment), its region taken off and a full repaint awaited; afterwards the
    region goes back (unless the shell set a new one meanwhile) and the cloak
    comes off. An editor that shows whole is left alone."""

    REPAINT_S = 0.35  # GPU-drawn editors repaint on their own timer

    def __init__(self, hwnd):
        self.hwnd = hwnd
        self.saved = None
        self.cloaked = False

    def _clipped(self) -> bool:
        box, win = wintypes.RECT(), wintypes.RECT()
        if _user32.GetWindowRgnBox(self.hwnd, ctypes.byref(box)) == 0:  # ERROR: no region
            return False
        _user32.GetWindowRect(self.hwnd, ctypes.byref(win))
        origin = wintypes.POINT(0, 0)
        _user32.ClientToScreen(self.hwnd, ctypes.byref(origin))
        left, top = origin.x - win.left, origin.y - win.top
        width, height = _client_size(self.hwnd)
        return box.left > left or box.top > top or box.right < left + width or box.bottom < top + height

    def __enter__(self):
        if not self._clipped():
            return self
        region = _gdi32.CreateRectRgn(0, 0, 0, 0)
        if not region or _user32.GetWindowRgn(self.hwnd, region) == 0:
            if region:
                _gdi32.DeleteObject(region)
            return self
        self.saved = region
        self.cloaked = not _hold.cloaked(self.hwnd) and _cloak(self.hwnd, True)
        _user32.SetWindowRgn(self.hwnd, None, True)
        _user32.RedrawWindow(self.hwnd, None, None, 0x0001 | 0x0080 | 0x0100)  # INVALIDATE | ALLCHILDREN | UPDATENOW
        threading.Event().wait(self.REPAINT_S)
        return self

    def __exit__(self, *exc):
        if self.saved is not None:
            box = wintypes.RECT()
            if _user32.GetWindowRgnBox(self.hwnd, ctypes.byref(box)) == 0:  # still none: put it back
                if _user32.SetWindowRgn(self.hwnd, self.saved, True):
                    self.saved = None  # the system owns it now
            if self.saved is not None:
                _gdi32.DeleteObject(self.saved)
        if self.cloaked:
            _cloak(self.hwnd, False)
        return False


def capture_editor(path: str) -> str:
    """Saves the editor as a PNG at `path`. Returns how ('print' or 'screen').
    A hidden editor (its frame minimized) is never shown for this: the desktop
    shell owns its visibility."""
    hwnd = _editor.find()
    if not hwnd:
        raise RuntimeError("the plugin editor window is not open")
    if _user32.IsIconic(hwnd):  # a free-standing editor minimized by the user (no desktop shell)
        _user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        threading.Event().wait(0.3)
    width, height = _client_size(hwnd)
    if width <= 0 or height <= 0:
        raise RuntimeError("the plugin editor window has no size")
    with _whole_editor(hwnd):
        image, how = _print_window(hwnd, width, height), "print"
    if image is None:
        if _hold.cloaked(hwnd):  # not on screen yet: a screen grab would copy what's behind it
            raise RuntimeError("the plugin's window hasn't drawn anything yet; try again in a moment")
        if not _editor.visible(hwnd):
            raise RuntimeError("the plugin window is minimized: restore it to capture it")
        image, how = _grab_screen(hwnd, width, height), "screen"
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    image.save(path, "PNG")
    return how


# ---------- audio devices (shared with the backend and app/audio_tool.py) ----------

# Driver types (the audio_driver setting) -> the PortAudio host API they use.
# WDM-KS is left out: it opens the device exclusively and is unreliable with
# many drivers (WASAPI exclusive covers that need). ASIO needs PortAudio's ASIO
# build, which sounddevice ships (see sounddevice_module).
DRIVERS = {
    "wasapi": WASAPI_HOST_NAME,
    "wasapi_exclusive": WASAPI_HOST_NAME,
    "directsound": DIRECTSOUND_HOST_NAME,
    "mme": "MME",
    "asio": "ASIO",
}
DRIVER_LABELS = {"wasapi": "WASAPI", "wasapi_exclusive": "WASAPI (exclusive)", "directsound": "DirectSound",
                 "mme": "MME", "asio": "ASIO"}
# Host APIs offered, best first.
OUTPUT_HOSTAPIS = (WASAPI_HOST_NAME, DIRECTSOUND_HOST_NAME, "MME", "ASIO")
SAMPLE_RATES = (44100, 48000, 88200, 96000, 176400, 192000)
BLOCK_SIZES = (64, 128, 256, 512, 1024, 2048, 4096)
# Safe Mode: this many extra buffers queued ahead of the device (and twice the
# live input's jitter buffer). Each one adds one buffer of latency.
SAFE_EXTRA_BLOCKS = 2
TEST_TONE = {"hz": 440.0, "seconds": 0.6, "amplitude": 0.03}
# The Plugin buffer (Player._run_file / _run_live): how far ahead of the device the plugin runs.
# "auto" starts at AUTO_START_S and grows (up to AUTO_MAX_S) when a plugin's slow moments outlast it.
PLUGIN_BUFFERS = ("auto", "25", "50", "100", "200", "400", "800")  # legacy choices (file tests)
AUTO_START_S = 0.06      # Auto's first target (local file playback)
AUTO_MAX_S = 1.0         # Auto never grows past this on local files
LIVE_START_S = 0.09      # Live browser cushion (~90 ms; independent of Plugin buffer)
LIVE_SAFE_S = 0.16       # Live browser cushion with Safe Mode on (~160 ms)
LIVE_MAX_S = 0.40        # Live browser cushion cap (absorbs bursts without multi-second mutes)
BROWSER_CHUNK = 2048     # frames per message from browser_capture.js: keep in step
LIVE_IDLE_S = 0.5        # no browser input for this long: silence is fed through the plugin (tails ring out)


def render_target(setting, rate: int, block: int, live: bool, learned_s: float = 0.0) -> tuple[int, bool]:
    """(target frames, adaptive) for the Plugin buffer setting. Never below two blocks; the browser
    path never below two of its chunks (its messages arrive one chunk at a time)."""
    floor = max(2 * block, 2 * BROWSER_CHUNK) if live else 2 * block
    if str(setting or "auto") == "auto":
        auto_floor = max(floor, 3 * BROWSER_CHUNK, int(0.12 * rate)) if live else floor
        return max(auto_floor, int(max(AUTO_START_S, learned_s) * rate)), True
    try:
        ms = int(setting)
    except (TypeError, ValueError):
        ms = int(AUTO_START_S * 1000)
    return max(floor, int(ms * rate / 1000)), False
# The backend restarts PortAudio to see new devices (plugin_host.audio_devices,
# audio_setup): never from two threads at once.
PORTAUDIO_LOCK = threading.Lock()


def asio_driver_names() -> list[str]:
    """The ASIO drivers installed, from the registry (nothing is loaded)."""
    import winreg

    names = []
    for view in (winreg.KEY_WOW64_64KEY, 0):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\ASIO", 0, winreg.KEY_READ | view) as key:
                for i in range(256):
                    try:
                        name = winreg.EnumKey(key, i)
                    except OSError:
                        break
                    if name not in names:
                        names.append(name)
        except OSError:
            continue
    return names


def sounddevice_module(asio: bool = False):
    """sounddevice, imported on first use. Its ASIO build of PortAudio is only
    loaded when the first user in this process wants ASIO: initializing it
    loads every installed ASIO driver (seconds, and a driver a DAW is using
    may not like being opened by another process). The choice is fixed once
    imported; has_asio(sd) tells which one this process got."""
    if asio and "sounddevice" not in sys.modules:
        os.environ["SD_ENABLE_ASIO"] = "1"
    import sounddevice as sd

    return sd


def has_asio(sd) -> bool:
    return any(api["name"] == "ASIO" for api in sd.query_hostapis())


def stream_extra(sd, device: dict | None, driver: str | None):
    """PortAudio's host-specific settings: WASAPI shared mode lets Windows
    convert the rate (any rate opens); exclusive mode talks to the device
    directly (only its own rates, lowest latency, other apps go silent)."""
    if device and device["hostapi"] == WASAPI_HOST_NAME:
        if driver == "wasapi_exclusive":
            return sd.WasapiSettings(exclusive=True)
        return sd.WasapiSettings(auto_convert=True)
    return None


def _system_default_index(sd) -> int | None:
    """Windows' default output as WASAPI sees it (shared mode follows the
    Windows mixer, so any rate works). PortAudio's own default is the MME one,
    which has far more latency; it's only the fallback."""
    for api in sd.query_hostapis():
        if api["name"] == WASAPI_HOST_NAME and api["default_output_device"] >= 0:
            return api["default_output_device"]
    index = sd.default.device[1]
    return index if index is not None and index >= 0 else None


def _devices(sd) -> list[dict]:
    apis = sd.query_hostapis()
    default_index = _system_default_index(sd)
    out = []
    for index, d in enumerate(sd.query_devices()):
        api = apis[d["hostapi"]]
        channels = d["max_output_channels"]
        if channels < 1 or api["name"] not in OUTPUT_HOSTAPIS:
            continue
        out.append({
            "index": index, "id": f"{d['name']}, {api['name']}", "name": d["name"],
            "hostapi": api["name"], "default": index == default_index,
            "api_default": index == api.get("default_output_device", -1),
            "channels": channels, "default_samplerate": d["default_samplerate"],
            "low_latency_ms": round(float(d["default_low_output_latency"]) * 1000, 1),
        })
    out.sort(key=lambda d: OUTPUT_HOSTAPIS.index(d["hostapi"]))  # stable: device order kept per API
    return out


def output_devices(sd) -> list[dict]:
    """Output devices of the offered host APIs, WASAPI first. `id` is the
    "name, host API" string, which is what the audio_output_device setting
    stores (a bare name is accepted too). `default` marks the one device that
    the empty setting ("system default") plays through; `api_default` the
    default of its own host API (an empty setting with that driver type)."""
    return _devices(sd)


def find_output_device(sd, wanted: str, driver: str | None = None) -> dict | None:
    """The device a setting value names: its exact id first, else the first
    device with that name (the driver type's host API first). An empty value
    is the driver type's default device (no driver: the system default).
    None if it isn't there."""
    wanted = (wanted or "").strip()
    devices = _devices(sd)
    api = DRIVERS.get(driver or "")
    if not wanted:
        if api:
            mine = [d for d in devices if d["hostapi"] == api]
            return next((d for d in mine if d["api_default"]), None) or (mine[0] if mine else None)
        return next((d for d in devices if d["default"]), None)
    return (next((d for d in devices if d["id"] == wanted), None)
            or next((d for d in devices if d["name"] == wanted and (not api or d["hostapi"] == api)), None)
            or next((d for d in devices if d["name"] == wanted), None))


def supported_rates(sd, device: dict | None, driver: str | None) -> dict:
    """{"rates": [the SAMPLE_RATES that open], "native": [those the device runs
    at itself]}. Shared modes (WASAPI shared, DirectSound, MME) open at any
    rate because Windows converts; `native` is then the Windows mixer's rate
    (WASAPI) or unknown ([]). Exclusive WASAPI and ASIO only open at native rates."""
    if device is None:
        return {"rates": list(SAMPLE_RATES), "native": []}
    def opens(rate, extra) -> bool:
        try:
            sd.check_output_settings(device=device["index"], samplerate=rate, channels=min(2, device["channels"]), dtype="float32",
                  extra_settings=extra)
            return True
        except Exception:  # noqa: BLE001 - PortAudioError / ValueError: refused
            return False

    extra = stream_extra(sd, device, driver)
    rates = [r for r in SAMPLE_RATES if opens(r, extra)]
    if device["hostapi"] == WASAPI_HOST_NAME and driver != "wasapi_exclusive":
        native = [r for r in SAMPLE_RATES if opens(r, None)]
    elif device["hostapi"] in ("ASIO",) or driver == "wasapi_exclusive":
        native = list(rates)
    else:
        native = []
    return {"rates": rates, "native": native}


def stream_latency(block: int, rate: int, safe: bool, device: dict | None) -> float:
    """The latency asked of PortAudio (seconds): one buffer, never below what
    the device itself calls low latency (MME and DirectSound glitch below it);
    Safe Mode queues SAFE_EXTRA_BLOCKS more buffers ahead of the device."""
    base = block / rate
    if device and device["hostapi"] in ("MME", DIRECTSOUND_HOST_NAME):
        base = max(base, (device.get("low_latency_ms") or 0) / 1000)
    elif device and device["hostapi"] == "ASIO":
        # PortAudio's blocking ASIO ring buffer needs >= 2 blocks so write() never deadlocks (-9987).
        base = max(2 * block / rate, (device.get("low_latency_ms") or 0) / 1000)
    return base + (SAFE_EXTRA_BLOCKS * block / rate if safe else 0.0)


_perf_lock = threading.Lock()
_perf_users = 0
_perf_gc: tuple | None = None
_perf_local = threading.local()


def _set_mxcsr(value: int):
    """Best-effort: loads MXCSR on this thread (x64 Windows) via a tiny machine-code stub; returns the old
    value, or None when not possible. Never raises."""
    try:
        if os.name != "nt" or ctypes.sizeof(ctypes.c_void_p) != 8:
            return None
        stub = getattr(_set_mxcsr, "_stub", None)
        if stub is None:
            code = bytes.fromhex("4883EC08" "0FAE1C24" "8B0424" "890C24" "0FAE1424" "4883C408" "C3")
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.VirtualAlloc.restype = ctypes.c_void_p
            k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD]
            k32.VirtualProtect.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD,
                                           ctypes.POINTER(wintypes.DWORD)]
            mem = k32.VirtualAlloc(None, len(code), 0x3000, 0x04)  # commit|reserve, read-write
            if not mem:
                return None
            ctypes.memmove(mem, code, len(code))
            old = wintypes.DWORD(0)
            if not k32.VirtualProtect(mem, len(code), 0x20, ctypes.byref(old)):  # then execute-read
                return None
            stub = ctypes.CFUNCTYPE(ctypes.c_uint32, ctypes.c_uint32)(mem)
            _set_mxcsr._stub = stub
        return int(stub(ctypes.c_uint32(value & 0xFFFFFFFF)))
    except Exception:  # noqa: BLE001 - denormal flushing is an optimisation
        return None


def _perf_begin() -> None:
    """Audio thread start: flush denormals (FTZ/DAZ), 1 ms system timer, no automatic gen-2 GC while live.
    Everything best-effort; _perf_end undoes it (refcounted across threads)."""
    global _perf_users, _perf_gc
    try:
        old = _set_mxcsr(0x1F80)
        if old is not None:
            _set_mxcsr(old | 0x8040)
            _perf_local.mxcsr = old
        with _perf_lock:
            _perf_users += 1
            if _perf_users == 1:
                try:
                    ctypes.WinDLL("winmm").timeBeginPeriod(1)
                except (OSError, AttributeError):
                    pass
                try:
                    import gc
                    _perf_gc = gc.get_threshold()
                    gc.collect()
                    gc.freeze()
                    gc.set_threshold(_perf_gc[0], _perf_gc[1], 1_000_000)
                except Exception:  # noqa: BLE001
                    _perf_gc = None
    except Exception:  # noqa: BLE001
        pass


def _perf_end() -> None:
    global _perf_users, _perf_gc
    try:
        old = getattr(_perf_local, "mxcsr", None)
        if old is not None:
            _perf_local.mxcsr = None
            _set_mxcsr(old)
        with _perf_lock:
            if _perf_users <= 0:
                return
            _perf_users -= 1
            if _perf_users == 0:
                try:
                    ctypes.WinDLL("winmm").timeEndPeriod(1)
                except (OSError, AttributeError):
                    pass
                if _perf_gc is not None:
                    import gc
                    gc.set_threshold(*_perf_gc)
                    gc.unfreeze()
                    _perf_gc = None
    except Exception:  # noqa: BLE001
        pass


_audio_priority = "high"  # Configuration > Audio > Priority (normal | high | highest), see app/hosting/rt_priority.py


def _apply_audio_priority(audio: dict | None) -> None:
    """Process-wide scheduling for this audio worker, from the audio settings' `priority`: the priority
    class (never realtime) and an opt-out from Windows 11's efficiency-mode / timer throttling, which
    would otherwise demote a hidden background worker and glitch at any buffer size. Best-effort."""
    global _audio_priority
    try:
        from app.hosting import rt_priority

        level = rt_priority.normalize((audio or {}).get("priority"))
        first = getattr(_apply_audio_priority, "_done", False) is False
        if first or level != _audio_priority:
            _audio_priority = level
            rt_priority.apply_process_priority(level)
            if first:
                rt_priority.disable_power_throttling()
            _apply_audio_priority._done = True
    except Exception:  # noqa: BLE001 - scheduling is an optimisation, never a reason to fail playback
        pass


def _pro_audio_thread():
    """Raises the calling (audio) thread to Windows' "Pro Audio" scheduling
    class (MMCSS), as DAWs do, and to the Priority setting's thread priority. Returns a handle for
    _normal_thread, or None.
    Also _perf_begin(): every call is paired with _normal_thread, which does _perf_end()."""
    _perf_begin()
    try:
        from app.hosting import rt_priority

        rt_priority.apply_thread_priority(_audio_priority)
    except Exception:  # noqa: BLE001
        pass
    try:
        avrt = ctypes.WinDLL("avrt")
        avrt.AvSetMmThreadCharacteristicsW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        avrt.AvSetMmThreadCharacteristicsW.restype = wintypes.HANDLE
        task = wintypes.DWORD(0)
        return avrt.AvSetMmThreadCharacteristicsW("Pro Audio", ctypes.byref(task)) or None
    except (OSError, AttributeError):
        return None


def _normal_thread(handle) -> None:
    _perf_end()
    if handle:
        try:
            avrt = ctypes.WinDLL("avrt")
            avrt.AvRevertMmThreadCharacteristics.argtypes = [wintypes.HANDLE]
            avrt.AvRevertMmThreadCharacteristics(handle)
        except (OSError, AttributeError):
            pass


def _com_init() -> bool:
    """Initializes COM on the calling audio thread. ASIO drivers are COM
    objects: PortAudio only initializes COM on the thread that started it,
    so an ASIO stream opened from any other thread fails with "Failed to
    load ASIO driver". Returns whether _com_done must undo it."""
    try:
        return ctypes.windll.ole32.CoInitializeEx(None, 0x2) in (0, 1)  # COINIT_APARTMENTTHREADED: S_OK / S_FALSE
    except OSError:
        return False


def _com_done(initialized: bool) -> None:
    if initialized:
        try:
            ctypes.windll.ole32.CoUninitialize()
        except OSError:
            pass


_asio_panel_ffi = None  # a second cffi binding onto the same already-loaded DLL (see below)
_asio_panel_lib = None


def _asio_panel_funcs(sd):
    """A cffi handle onto PortAudio's ASIO-only extension functions, which
    sounddevice's own binding doesn't declare. dlopen on the exact DLL file
    sounddevice already loaded returns that same loaded module (Windows never
    loads one DLL twice into a process), so this reaches the ASIO driver
    PortAudio already initialized, with no separate COM connection."""
    global _asio_panel_ffi, _asio_panel_lib
    if _asio_panel_lib is None:
        import cffi

        _asio_panel_ffi = cffi.FFI()
        _asio_panel_ffi.cdef("""
            typedef int PaError;
            typedef int PaDeviceIndex;
            PaError PaAsio_ShowControlPanel(PaDeviceIndex device, void *systemSpecific);
            PaError PaAsio_GetAvailableBufferSizes(PaDeviceIndex device, long *minBufferSizeFrames,
                long *maxBufferSizeFrames, long *preferredBufferSizeFrames, long *granularity);
            const char *Pa_GetErrorText(PaError errorCode);
        """)
        _asio_panel_lib = _asio_panel_ffi.dlopen(sd._libname)
    return _asio_panel_ffi, _asio_panel_lib


def _asio_error_text(ffi, lib, err: int) -> str:
    try:
        return ffi.string(lib.Pa_GetErrorText(err)).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - the numeric code still tells the story
        return f"PortAudio error {err}"


def asio_preferred_buffer(sd, device_index: int) -> int | None:
    """The ASIO driver's current preferred buffer size (samples), or None if
    PortAudio can't report it."""
    ffi, lib = _asio_panel_funcs(sd)
    values = ffi.new("long[4]")
    err = lib.PaAsio_GetAvailableBufferSizes(int(device_index), values + 0, values + 1, values + 2, values + 3)
    return int(values[2]) if err == 0 else None


def asio_control_panel(sd, device_index: int) -> str | None:
    """Shows the ASIO driver's own control panel (blocks until the user closes
    it) through PortAudio's PaAsio_ShowControlPanel, the sanctioned way to reach
    it: the driver is already initialized as part of loading the ASIO build of
    PortAudio (see sounddevice_module). Returns an error message, or None on
    success."""
    ffi, lib = _asio_panel_funcs(sd)
    err = lib.PaAsio_ShowControlPanel(int(device_index), ffi.NULL)
    return None if err == 0 else _asio_error_text(ffi, lib, err)


def _test_gain() -> float:
    """VEXT_TEST_OUTPUT_GAIN scales what reaches the device (automated tests
    keep real plugins quiet); the levels reported are measured before it."""
    try:
        return max(0.0, min(1.0, float(os.environ.get("VEXT_TEST_OUTPUT_GAIN", "1"))))
    except ValueError:
        return 1.0


# ---------- audio sources ----------

def check_source(source: str) -> None:
    """Raises if `source` can't be played: only local audio files can."""
    if not os.path.isfile(source):
        raise ValueError("that file doesn't exist")


class _Decoder:
    """A media file decoded to stereo float32 at a fixed rate, read in blocks. Seekable."""

    def __init__(self, path: str, rate: int):
        import av

        self.rate = rate
        self.container = av.open(path)
        self.stream = self.container.streams.audio[0]
        if self.container.duration:
            self.duration = self.container.duration / av.time_base
        elif self.stream.duration and self.stream.time_base:
            self.duration = float(self.stream.duration * self.stream.time_base)
        else:
            self.duration = None
        self._restart(skip_until=None)

    def _restart(self, skip_until):
        import av
        import numpy as np

        self.resampler = av.AudioResampler(format="fltp", layout="stereo", rate=self.rate)
        self.pending = np.zeros((2, 0), dtype=np.float32)
        self.frames = self.container.decode(self.stream)
        self.skip_until = skip_until
        self.eof = False

    def seek(self, seconds: float) -> None:
        import av

        seconds = max(0.0, seconds)
        # Lands on the packet at or before the target; the rest is trimmed while decoding.
        self.container.seek(int(seconds * av.time_base))
        self._restart(skip_until=seconds)

    def _append(self, frame) -> None:
        import numpy as np

        chunks = [out.to_ndarray() for out in self.resampler.resample(frame)]
        if not chunks:
            return
        data = np.concatenate(chunks, axis=1)
        if self.skip_until is not None and frame is not None and frame.time is not None:
            drop = int(round((self.skip_until - frame.time) * self.rate))
            data = data[:, max(drop, 0):]
        self.skip_until = None
        self.pending = np.concatenate([self.pending, data], axis=1)

    def read(self, n: int):
        """The next (2, <=n) block, or None at the end."""
        while self.pending.shape[1] < n and not self.eof:
            try:
                frame = next(self.frames)
            except StopIteration:
                self.eof = True
                self._append(None)  # flush what the resampler still holds
                break
            if self.skip_until is not None and frame.time is not None:
                if frame.time + frame.samples / frame.sample_rate <= self.skip_until:
                    continue
            self._append(frame)
        if not self.pending.shape[1]:
            return None
        block, self.pending = self.pending[:, :n], self.pending[:, n:]
        return block

    def close(self) -> None:
        self.container.close()


# ---------- the Audio tab: edits, the recording after the plugin ----------

# A 32-bit float WAV (WAVE_FORMAT_IEEE_FLOAT): RIFF, fmt (16 bytes), fact, then the
# data. The Audio tab's decoded file and its recording are both this, so FFmpeg
# plays them (a "play" source like any other) and the backend reads samples at
# a known offset (app/playground_audio.py).
WAV_FLOAT_HEADER = 56


def float_wav_header(channels: int, rate: int, frames: int) -> bytes:
    import struct

    data = frames * channels * 4
    return (b"RIFF" + struct.pack("<I", WAV_FLOAT_HEADER - 8 + data) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 3, channels, rate, rate * channels * 4, channels * 4, 32)
            + b"fact" + struct.pack("<II", 4, frames & 0xFFFFFFFF)
            + b"data" + struct.pack("<I", data))


def read_wav_layout(path: str) -> dict | None:
    """{channels, rate, frames, offset} of a 32-bit float WAV (only those: what
    VEXT writes itself), else None."""
    import struct

    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return None
    if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    pos, fmt = 12, None
    while pos + 8 <= len(head):
        cid, size = head[pos:pos + 4], struct.unpack("<I", head[pos + 4:pos + 8])[0]
        if cid == b"fmt ":
            fmt = struct.unpack("<HHIIHH", head[pos + 8:pos + 24])
        elif cid == b"data":
            if not fmt or fmt[0] != 3 or fmt[5] != 32:
                return None
            channels = fmt[1]
            try:
                avail = os.path.getsize(path) - (pos + 8)
            except OSError:
                return None
            return {"channels": channels, "rate": fmt[2], "offset": pos + 8,
                    "frames": max(0, min(size, avail)) // (channels * 4)}
        pos += 8 + size + (size & 1)
    return None


# ---------- without FFmpeg: the 32-bit worker ----------

# PyAV has no 32-bit Windows build, so the worker that hosts 32-bit plugins
# (plugin_host.worker_command) has no FFmpeg. Everything it plays is a float WAV
# VEXT wrote itself (the Audio tab's decoded file, its recording), so it reads
# those directly and resamples with _SincResampler. The 64-bit worker keeps FFmpeg.

def _have_av() -> bool:
    try:
        import av  # noqa: F401
    except ImportError:
        return False
    return True


class _SincResampler:
    """Streams (2, n) float32 blocks from one rate to another: a Kaiser-windowed
    sinc (32 taps, 1024 phases), low-passed below the lower Nyquist."""

    HALF, PHASES, BETA = 16, 1024, 8.6

    def __init__(self, in_rate: int, out_rate: int):
        import numpy as np

        self.step = in_rate / out_rate  # input samples per output sample
        cutoff = min(1.0, out_rate / in_rate) * 0.95
        k = np.arange(-self.HALF + 1, self.HALF + 1, dtype=np.float64)
        x = k[None, :] - (np.arange(self.PHASES + 1, dtype=np.float64) / self.PHASES)[:, None]
        window = np.i0(self.BETA * np.sqrt(np.clip(1 - (x / self.HALF) ** 2, 0, None))) / np.i0(self.BETA)
        self.table = (cutoff * np.sinc(cutoff * x) * window).astype(np.float32)  # (PHASES + 1, 2 * HALF)
        self.offsets = k.astype(np.int64)
        self.buf = np.zeros((2, self.HALF - 1), dtype=np.float32)  # history: the first taps see silence
        self.t = float(self.HALF - 1)  # where the next output sample falls in buf

    def __call__(self, block, final: bool = False):
        import numpy as np

        self.buf = np.concatenate([self.buf, np.asarray(block, dtype=np.float32).reshape(2, -1)], axis=1)
        if final:
            self.buf = np.concatenate([self.buf, np.zeros((2, self.HALF), dtype=np.float32)], axis=1)
        last = self.buf.shape[1] - self.HALF - 1  # the last position whose taps are all in buf
        if last < self.t:
            return np.zeros((2, 0), dtype=np.float32)
        n = int((last - self.t) // self.step) + 1
        pos = self.t + self.step * np.arange(n)
        base = np.floor(pos).astype(np.int64)
        phase = np.rint((pos - base) * self.PHASES).astype(np.int64)
        idx = base[:, None] + self.offsets[None, :]
        weights = self.table[phase]
        out = np.stack([(self.buf[c][idx] * weights).sum(axis=1) for c in (0, 1)]).astype(np.float32)
        self.t += self.step * n
        drop = max(0, int(self.t) - self.HALF + 1)
        self.buf, self.t = self.buf[:, drop:], self.t - drop
        return out


class _WavDecoder:
    """_Decoder for VEXT's float WAVs, without FFmpeg (the 32-bit worker). Reads
    to the end of the file (a recording still being written grows), mono as
    both sides, resampled to `rate` when the file's rate differs."""

    def __init__(self, path: str, rate: int):
        layout = read_wav_layout(path)
        if layout is None:
            raise ValueError("this host (32-bit, no FFmpeg) only plays VEXT's own WAV files")
        self.rate, self.layout = rate, layout
        self.file = open(path, "rb")  # noqa: SIM115 - held until close()
        self.duration = layout["frames"] / layout["rate"] if layout["rate"] else None
        self.seek(0)

    def seek(self, seconds: float) -> None:
        import numpy as np

        lay = self.layout
        self.frame = min(int(max(0.0, seconds) * lay["rate"]), self._frames())
        self.resampler = _SincResampler(lay["rate"], self.rate) if lay["rate"] != self.rate else None
        self.pending = np.zeros((2, 0), dtype=np.float32)
        self.eof = False

    def _frames(self) -> int:
        lay = self.layout
        try:
            return max(0, os.fstat(self.file.fileno()).st_size - lay["offset"]) // (lay["channels"] * 4)
        except OSError:
            return 0

    def _raw(self, n: int):
        import numpy as np

        ch = self.layout["channels"]
        n = max(0, min(n, self._frames() - self.frame))
        self.file.seek(self.layout["offset"] + self.frame * ch * 4)
        data = np.frombuffer(self.file.read(n * ch * 4), dtype="<f4")
        n = data.size // ch
        self.frame += n
        data = data[:n * ch].reshape(n, ch).T
        if ch == 1:
            return np.vstack([data, data])
        return np.ascontiguousarray(data[:2])

    def read(self, n: int):
        """The next (2, <=n) block, or None at the end."""
        import numpy as np

        if self.resampler is None:
            block = self._raw(n)
            return block if block.shape[1] else None
        while self.pending.shape[1] < n and not self.eof:
            raw = self._raw(max(n, 1024))
            self.eof = raw.shape[1] == 0
            self.pending = np.concatenate([self.pending, self.resampler(raw, final=self.eof)], axis=1)
        if not self.pending.shape[1]:
            return None
        block, self.pending = self.pending[:, :n], self.pending[:, n:]
        return block

    def close(self) -> None:
        self.file.close()


def _open_decoder(path: str, rate: int):
    return _Decoder(path, rate) if _have_av() else _WavDecoder(path, rate)


def envelope_gain(ops, t):
    """The gain the Audio tab's edits give the samples at times `t` (seconds,
    float64 array): every op multiplies in over [start_s, end_s): fade_in
    rises 0 -> 1 linearly, fade_out falls 1 -> 0, gain is a constant
    (Normalize). Outside an op's range it changes nothing."""
    import numpy as np

    g = np.ones(t.shape, dtype=np.float32)
    if not ops or not t.size:
        return g
    lo, hi = float(t[0]), float(t[-1])
    for op in ops:
        s, e = float(op.get("start_s", 0)), float(op.get("end_s", 0))
        if e <= s or e <= lo or s > hi:
            continue
        inside = (t >= s) & (t < e)
        kind = op.get("type")
        if kind == "gain":
            g[inside] *= np.float32(op.get("gain", 1.0))
            continue
        x = ((t[inside] - s) / (e - s)).astype(np.float32)
        if kind == "fade_in":
            fade_gain = x
        else:
            fade_gain = (1.0 - x) if kind == "fade_out" else 1.0
        g[inside] *= fade_gain
    return g


class _Recorder:
    """The Audio tab's recording: what comes out of the plugin while the file
    plays, written at the file's own time positions into a float WAV that
    covers the whole file at the stream's rate (punch-in: a later pass over
    the same time overwrites it; never-played parts stay silent).

    Tap point: after IN, the plugin, OUT and Auto-Balance (exactly the signal
    sent to the device), before the Test tone and the test-only output gain.
    Playback thread only, except arm()/disarm() under Player._lock."""

    def __init__(self):
        self.want: dict | None = None  # {path, duration_s} while armed
        self.f = None
        self.path = self.rate = None
        self.frames = 0
        self.dirty: list | None = None  # [first, end) frames written since the last report

    def ensure(self, rate: int) -> dict | None:
        """Opens the file for this rate (once). Returns the 'record' event
        fields when it (re)opened, else None."""
        want = self.want
        if not want or (self.f and self.path == want["path"] and self.rate == rate):
            return None
        self.close()
        frames = max(1, int(-(-float(want["duration_s"]) * rate // 1)))
        path = want["path"]
        layout = read_wav_layout(path)
        created = not (layout and layout["channels"] == 2 and layout["rate"] == rate and layout["frames"] == frames
                       and layout["offset"] == WAV_FLOAT_HEADER)
        if created:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:  # silence everywhere until played (the file system zero-fills)
                f.write(float_wav_header(2, rate, frames))
                f.truncate(WAV_FLOAT_HEADER + frames * 8)
        self.f = open(path, "r+b")
        self.path, self.rate, self.frames = path, rate, frames
        return {"on": True, "path": path, "rate": rate, "frames": frames, "created": created}

    def write(self, frame: int, sound) -> None:
        import numpy as np

        if not self.f:
            return
        n = sound.shape[1]
        start, end = max(0, frame), min(self.frames, frame + n)
        if end <= start:
            return
        part = sound[:, start - frame:end - frame]
        self.f.seek(WAV_FLOAT_HEADER + start * 8)
        self.f.write(np.ascontiguousarray(part.T, dtype="<f4").tobytes())
        self.dirty = [min(self.dirty[0], start), max(self.dirty[1], end)] if self.dirty else [start, end]

    def take_dirty(self) -> list | None:
        """The frames written since the last call (flushed: the backend reads them now)."""
        if not self.dirty or not self.f:
            return None
        self.f.flush()
        dirty, self.dirty = self.dirty, None
        return dirty

    def close(self) -> list | None:
        dirty = self.take_dirty()
        if self.f:
            try:
                self.f.close()
            except OSError:
                pass
        self.f = None
        self.path = self.rate = None
        return dirty


class _LiveBuffer:
    """Live input waiting to be played: a FIFO of (n, 2) float32 chunks from the browser. The render
    thread takes block-sized pieces as the plugin needs them (take); the Plugin buffer does the priming
    and the jitter absorbing. Past `limit` frames the oldest audio is dropped back to `limit // 2` (the
    sender ran ahead for a long time: latency stays bounded). Input is discarded while live playback
    isn't running."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self.active = False
        self.configure(limit=2 * BROWSER_CHUNK)

    def configure(self, limit: int) -> None:
        with self._lock:
            self._chunks: collections.deque = collections.deque()
            self._size = 0
            self.limit = limit
            self.frames_in = self.dropped = 0
            self._peak = 0.0

    def push(self, frames) -> None:
        import numpy as np

        with self._cond:
            if not self.active or not len(frames):
                return
            self._chunks.append(frames)
            self._size += len(frames)
            self.frames_in += len(frames)
            self._peak = max(self._peak, float(np.abs(frames).max()))
            if self._size > self.limit:
                self.dropped += self._discard(self._size - self.limit // 2)
            self._cond.notify_all()

    XFADE_FRAMES = 96  # ~2 ms at 48 kHz: the splice where audio is dropped is crossfaded, not cut

    def _discard(self, n: int) -> int:
        import numpy as np

        dropped = 0
        lead = []  # the first XFADE_FRAMES of what is dropped: it continues what was last played
        need = self.XFADE_FRAMES
        while n > 0 and self._chunks:
            head = self._chunks[0]
            if len(head) <= n:
                self._chunks.popleft()
                cut = len(head)
            else:
                self._chunks[0] = head[n:]
                cut = n
            if need > 0:
                lead.append(head[:min(cut, need)])
                need -= len(lead[-1])
            n -= cut
            dropped += cut
        self._size -= dropped
        if lead and self._chunks:
            old = np.concatenate(lead)
            new = self._chunks[0]
            m = min(len(old), len(new))
            if m > 1:
                w = np.linspace(0.0, 1.0, m, dtype=np.float32)[:, None]
                head = np.array(new, dtype=np.float32)  # a copy: the pushed array is not ours
                head[:m] = old[:m] * (1.0 - w) + head[:m] * w
                self._chunks[0] = head
        return dropped

    def take(self, n: int):
        """The next (2, n) float32 block, or None while fewer than n frames are buffered."""
        import numpy as np

        with self._lock:
            if self._size < n:
                return None
            parts, left = [], n
            while left:
                head = self._chunks[0]
                if len(head) <= left:
                    parts.append(self._chunks.popleft())
                    left -= len(head)
                else:
                    parts.append(head[:left])
                    self._chunks[0] = head[left:]
                    left = 0
            self._size -= n
        return np.ascontiguousarray(np.concatenate(parts).T, dtype=np.float32)

    @property
    def fill(self) -> int:
        with self._lock:
            return self._size

    def drain(self, max_n: int):
        """Up to `max_n` buffered frames as (2, k) float32, or None when empty."""
        import numpy as np

        with self._lock:
            if not self._size or max_n <= 0:
                return None
            n = min(self._size, max_n)
            parts, left = [], n
            while left:
                head = self._chunks[0]
                if len(head) <= left:
                    parts.append(self._chunks.popleft())
                    left -= len(head)
                else:
                    parts.append(head[:left])
                    self._chunks[0] = head[left:]
                    left = 0
            self._size -= n
        return np.ascontiguousarray(np.concatenate(parts).T, dtype=np.float32)

    def wait(self, timeout: float) -> None:
        """The render thread waits here for input: until the next push, or `timeout` s."""
        with self._cond:
            self._cond.wait(timeout)

    def stats(self, rate: int, underruns: int = 0) -> dict:
        """Counters, the buffered time and the input peak since the last call (underruns: the queue's)."""
        with self._lock:
            peak, self._peak = self._peak, 0.0
            return {"frames_in": self.frames_in, "dropped": self.dropped, "underruns": underruns,
                    "buffer_ms": round(self._size * 1000 / rate, 1), "peak_in": round(peak, 5)}


def _slew_block(seg, block: int):
    """Linearly compresses `(2, block + k)` into `(2, block)` (~0.1% micro-slew) to absorb clock drift cleanly."""
    import numpy as np

    pos = np.linspace(0.0, seg.shape[1] - 1, block, dtype=np.float64)
    idx = np.minimum(np.floor(pos).astype(np.int64), seg.shape[1] - 2)
    frac = (pos - idx).astype(np.float32)[None, :]
    return np.ascontiguousarray(seg[:, idx] * (1.0 - frac) + seg[:, idx + 1] * frac, dtype=np.float32)


class _LiveOutStream:
    """Pulls exact `(2, block)` blocks at `out_rate` from a `_LiveBuffer` fed at `in_rate`, resampling
    ahead of the plugin when rates differ and gently slewing when clock drift accumulates."""

    def __init__(self, buffer: _LiveBuffer, in_rate: int, out_rate: int, block: int):
        import numpy as np

        self.buffer = buffer
        self.in_rate = int(in_rate or out_rate)
        self.out_rate = int(out_rate)
        self.block = int(block)
        self.resample = None
        if self.in_rate != self.out_rate:
            resampler_type = _Resampler if _have_av() else _SincResampler
            self.resample = resampler_type(self.in_rate, self.out_rate)
        self.pending = np.zeros((2, 0), dtype=np.float32)

    def take_block(self, slew_threshold: int):
        import numpy as np

        b = self.block
        if self.resample is None:
            if self.buffer.fill > slew_threshold and b >= 32:
                seg = self.buffer.take(b + 2)
                if seg is not None:
                    return _slew_block(seg, b)
            return self.buffer.take(b)
        while self.pending.shape[1] < b + 2:
            raw = self.buffer.drain(max(b * 2, BROWSER_CHUNK))
            if raw is None:
                break
            conv = self.resample(raw)
            if conv.shape[1]:
                self.pending = np.concatenate([self.pending, conv], axis=1)
        avail = self.pending.shape[1] + int(self.buffer.fill * self.out_rate / max(1, self.in_rate))
        if avail > slew_threshold and self.pending.shape[1] >= b + 2 and b >= 32:
            seg, self.pending = self.pending[:, :b + 2], self.pending[:, b + 2:]
            return _slew_block(seg, b)
        if self.pending.shape[1] >= b:
            seg, self.pending = self.pending[:, :b], self.pending[:, b:]
            return np.ascontiguousarray(seg, dtype=np.float32)
        return None


FADE_IN_S = 0.003  # after a silence (a starve, a seek, the start): the sound ramps in over this long


def fade_in(sound, rate: int):
    """A copy of `sound` (2, n) whose first FADE_IN_S ramp up from zero: no click where the sound comes
    back after silence. The chunk's own arrays stay as they are (the analysis tap has them)."""
    import numpy as np

    out = sound.copy()
    m = min(out.shape[1], int(rate * FADE_IN_S))
    out[:, :m] *= np.linspace(0.0, 1.0, m, dtype=np.float32)[None, :]
    return out


SOFT_KNEE = 0.89  # the output safety stage is transparent below this; above it a tanh knee tops out at 1.0
FADE_OUT_S = 0.0025  # when the queue starves: the last sound decays to zero over this long, not a cut


def soft_limit(sound):
    """The last stage before the device: samples within +-SOFT_KNEE pass untouched; beyond it a tanh
    knee (continuous in value and slope) approaches +-1.0 and never reaches past it. Never a hard clip."""
    import numpy as np

    a = np.abs(sound)
    if not a.size or float(a.max()) <= SOFT_KNEE:
        return sound
    room = 1.0 - SOFT_KNEE
    shaped = SOFT_KNEE + room * np.tanh((a - SOFT_KNEE) / room)
    out = np.where(a > SOFT_KNEE, np.copysign(shaped, sound), sound).astype(np.float32, copy=False)
    return np.clip(out, -1.0, 1.0)  # only float rounding at the very edge: tanh(x) <= 1 already


def fade_out_tail(last, n: int, shape):
    """(2, n) block that starts at the last frame played (`last`, (2,)) and falls to zero by a
    half-cosine: the silence after a starve begins without a step. `shape` is the device block."""
    import numpy as np

    out = np.zeros(shape, dtype=np.float32)
    m = min(n, out.shape[1] if out.ndim == 2 else 0)
    if m > 1:
        out[:, :m] = np.asarray(last, dtype=np.float32)[:, None] * \
            (0.5 * (1.0 + np.cos(np.linspace(0.0, np.pi, m))))[None, :].astype(np.float32)
    return out


MAX_PLUGIN_DELAY_S = 4.0  # a plugin's reported latency beyond this is taken as nonsense (ignored)


class _Segment:
    """A run of a block out of the plugin that came from one stretch of input (see _Align.match):
    output frames [o0, o1), the file time `at` of their input (None: no file time, e.g. silence fed to let
    the plugin's tail out), the input's `epoch`, and that input as it went in: `data` (before IN: the
    analysis tap's Before) and `sent` (after IN: what Bypass plays)."""

    __slots__ = ("o0", "o1", "at", "epoch", "data", "sent")

    def __init__(self, o0, o1, at, epoch, data, sent):
        self.o0, self.o1, self.at, self.epoch, self.data, self.sent = o0, o1, at, epoch, data, sent


class _Align:
    """Plugin delay compensation. A plugin with latency hands back what went in `delay` frames earlier,
    and a host may withhold part of that delay (a block can come back shorter than it went in): RX 8
    De-click reported 31 931 frames and 26 299 fewer came back than went in, and what did
    come back still lagged 5 632. Whatever the split, the newest frame out is the input frame `delay`
    before the newest frame in. This keeps the recent input (with its file time and epoch) and says, for
    each block out, which input it is: the Analyzer's Before is that input (in phase with After), the
    recording and the playhead use its file time, and output that is still the plugin's start-up latency
    (or older than a seek) can be recognized and dropped. Render thread only."""

    def __init__(self, rate: int):
        import numpy as np

        self.rate = rate
        self.fed = 0  # input frames fed so far
        self.real_end = 0  # `fed` after the last input that had a file time
        self._hist: collections.deque = collections.deque()  # (start, at, epoch, data, sent)
        self._keep = int(MAX_PLUGIN_DELAY_S * rate) + 16384
        self._zeros = np.zeros((2, 0), dtype=np.float32)

    def feed(self, at, epoch, data, sent=None) -> None:
        n = data.shape[1]
        self._hist.append((self.fed, at, epoch, data, data if sent is None else sent))
        self.fed += n
        if at is not None:
            self.real_end = self.fed
        while self._hist and self._hist[0][0] + self._hist[0][3].shape[1] < self.fed - self._keep:
            self._hist.popleft()

    def pending(self, delay: int) -> int:
        """Frames of input with a file time that the plugin hasn't handed back yet."""
        return max(0, self.real_end - (self.fed - delay))

    def match(self, n_out: int, delay: int) -> list:
        """The input behind the `n_out` frames the plugin just handed back, as _Segments in order
        (contiguous input merged). Input from before anything was fed / no longer kept: at None, zeros."""
        import numpy as np

        segs: list = []
        idx = self.fed - delay - n_out  # the input frame behind the first frame out
        o = 0
        for start, at, epoch, data, sent in self._hist:
            n = data.shape[1]
            if o >= n_out:
                break
            if start + n <= idx:
                continue
            if idx < start:  # before this chunk: nothing kept for it
                k = min(n_out - o, start - idx)
                z = np.zeros((2, k), dtype=np.float32)
                segs.append(_Segment(o, o + k, None, None, z, z))
                o, idx = o + k, idx + k
                if o >= n_out:
                    break
            off = idx - start
            k = min(n_out - o, n - off)
            self._append_match_segment(segs, o, at, epoch, data, sent, off, k)
            o, idx = o + k, idx + k
        if o < n_out:  # past the newest input: only when the plugin reports less delay than it has
            z = np.zeros((2, n_out - o), dtype=np.float32)
            segs.append(_Segment(o, n_out, None, None, z, z))
        return segs

    def _append_match_segment(self, segs, o, at, epoch, data, sent, off, k) -> None:
        import numpy as np

        t = None if at is None else at + off / self.rate
        last = segs[-1] if segs else None
        if (last is not None and t is not None and last.at is not None and last.epoch == epoch
                and abs(last.at + (last.o1 - last.o0) / self.rate - t) < 0.5 / self.rate):
            last.o1 += k  # the same stretch of input goes on
            last.data = np.concatenate([last.data, data[:, off:off + k]], axis=1)
            last.sent = np.concatenate([last.sent, sent[:, off:off + k]], axis=1)
        else:
            segs.append(_Segment(o, o + k, t, epoch, data[:, off:off + k], sent[:, off:off + k]))

    def before(self, n_out: int, delay: int):
        """The input behind the `n_out` frames just handed back, as one (2, n_out) block (zeros where none)."""
        import numpy as np

        segs = self.match(n_out, delay)
        if len(segs) == 1:
            return segs[0].data
        return np.concatenate([s.data for s in segs], axis=1) if segs else self._zeros


class _Chunk:
    """One rendered block: `sound` (2, n) float32 = what goes to the device (after IN, plugin, OUT,
    Auto-Balance); `before` = what went into the plugin (the analysis tap's Before), `at` = the file time
    of its first frame (None: not from the file), `device` = `sound` at the device's rate (the browser
    path resamples when the device refused the browser's rate), `end` = the source finished (no audio)."""

    __slots__ = ("sound", "before", "device", "at", "n", "bypass", "end", "graph_taps", "graph_tail")

    def __init__(self, sound=None, before=None, at=None, bypass=False, end=False, device=None, graph_taps=None,
                 graph_tail=False):
        self.sound, self.before, self.at, self.bypass, self.end = sound, before, at, bypass, end
        self.device = sound if device is None else device
        self.graph_taps = graph_taps
        self.graph_tail = graph_tail
        self.n = 0 if sound is None else int(sound.shape[1])


def _trim_loop_chunk(ch, keep) -> _Chunk:
    return _Chunk(ch.sound[:, :keep], before=None if ch.before is None else ch.before[:, :keep],
                  at=ch.at, bypass=ch.bypass, graph_taps=None if ch.graph_taps is None else
                  tuple(None if x is None else x[:, :keep] for x in ch.graph_taps))


class _RenderQueue:
    """The Plugin buffer: processed audio waiting for the device. The render thread runs the plugin
    ahead of the device by up to `target` frames, so a block that takes longer than real time (iZotope
    RX's FFT frames, a busy moment) is absorbed instead of heard as a gap. The output thread takes
    chunks as the device needs them. Output starts (and restarts after running dry) only once `target`
    frames are queued, or the source's end is. Running dry while playing is a *starve*: Auto then grows
    `target` (x1.5 + a block, up to AUTO_MAX_S). `flush` drops what wasn't heard (seek, pause) and bumps
    `epoch`: a chunk rendered for an older epoch is refused by `put`."""

    def __init__(self, rate: int, block: int, target: int, adaptive: bool,
                 prime_frames: int | None = None, max_s: float = AUTO_MAX_S):
        self.rate, self.block = rate, block
        self.target, self.adaptive = target, adaptive
        self._follow_target = prime_frames is None
        self.prime = target if prime_frames is None else max(block, min(target, int(prime_frames)))
        self.max = max(target, int(max_s * rate))
        self._cond = threading.Condition()
        self._items: collections.deque = collections.deque()
        self.frames = 0
        self.epoch = 0
        self.seek_to: float | None = None   # set by flush(seek_to=): the render thread seeks there first
        self.primed = False
        self.ended = False
        self.closed = False
        self.failed = False  # the render thread gave up (its error is reported): the output ends unfinished
        self.starves = 0
        # Render statistics since the last take_stats(): seconds spent rendering, seconds of audio rendered,
        # the slowest chunk.
        self._busy = self._audio = self._worst = 0.0

    def wait_room(self, timeout: float) -> bool:
        """Render thread: True once there's room for another chunk (or the queue closed)."""
        with self._cond:
            if self.frames < self.target or self.closed:
                return True
            self._cond.wait(timeout)
            return self.frames < self.target or self.closed

    def take_seek(self) -> tuple[int, float | None]:
        """Render thread, before each chunk: (the epoch to render for, a seek to apply first or None)."""
        with self._cond:
            seek, self.seek_to = self.seek_to, None
            return self.epoch, seek

    def put(self, chunk: _Chunk, epoch: int) -> bool:
        with self._cond:
            if epoch != self.epoch or self.closed:
                return False  # flushed meanwhile: never heard
            self._items.append(chunk)
            self.frames += chunk.n
            self.ended = self.ended or chunk.end
            self._cond.notify_all()
            return True

    def get(self) -> _Chunk | None:
        """Output thread (never blocks): the next chunk, or None = play silence (priming or starved)."""
        with self._cond:
            if not self.primed:
                if self.frames >= self.prime or (self.ended and self._items):
                    self.primed = True
                else:
                    return None
            if not self._items:
                self.primed = False
                self.starves += 1
                if self.adaptive:
                    self.target = min(self.max, int(self.target * 1.5) + self.block)
                    if self._follow_target:
                        self.prime = self.target
                    else:
                        self.prime = min(self.target, min(int(0.22 * self.rate), int(self.prime * 1.35) + self.block))
                    self._cond.notify_all()
                return None
            chunk = self._items.popleft()
            self.frames -= chunk.n
            self._cond.notify_all()
            return chunk

    def wait_ready(self, timeout: float) -> bool:
        """Before starting the device, wait for the same priming threshold as get()."""
        with self._cond:
            if not (self.frames >= self.prime or self.ended or self.closed):
                self._cond.wait(timeout)
            return self.frames >= self.prime or self.ended or self.closed

    def flush(self, seek_to: float | None = None) -> None:
        with self._cond:
            self._items.clear()
            self.frames, self.primed, self.ended = 0, False, False
            self.epoch += 1
            self.seek_to = seek_to
            self._cond.notify_all()

    def follow_loop(self, loop) -> bool:
        """The loop changed while it plays (a selection made or moved, Loop pressed): what's queued was
        rendered for the old one. From the first chunk that no longer fits (past the new end, or a jump back
        the new loop doesn't make) it is dropped (a chunk across the new end is cut there), and the render
        thread goes on from where the kept audio ends, or from the loop's start when that is its end. What
        is heard then follows the selection at once instead of playing out the old buffer. Returns whether
        anything was dropped."""
        eps = 3.0 / self.rate
        with self._cond:
            items = list(self._items)
            cut, resume, keep, prev_end = None, None, 0, None
            for i, ch in enumerate(items):
                action, next_resume, next_keep = self._loop_chunk_action(ch, prev_end, loop, eps)
                if action == 'stop':
                    break
                if action == 'cut':
                    cut, resume, keep = i, next_resume, next_keep
                    break
                prev_end = ch.at + ch.n / self.rate
            if cut is None:
                return False
            kept = items[:cut]
            if keep > 0:
                kept.append(_trim_loop_chunk(items[cut], keep))
            self._items = collections.deque(kept)
            self.frames = sum(c.n for c in kept)
            self.ended = False
            if not kept:
                self.primed = False
            self.epoch += 1
            self.seek_to = resume
            self._cond.notify_all()
            return True

    def _loop_jump_resume(self, at, prev_end, loop, eps) -> float | None:
        if prev_end is not None and abs(at - prev_end) > eps:
            start, end = loop if loop else (None, None)
            wrap = loop and abs(prev_end - end) < 0.002 and abs(at - start) < 0.002
            if not wrap:
                return start if loop and prev_end >= end - eps else prev_end
        return None

    def _loop_chunk_action(self, ch, prev_end, loop, eps) -> tuple[str, float | None, int]:
        start, end = loop if loop else (None, None)
        if ch.end:
            return ('cut', start, 0) if loop else ('stop', None, 0)
        if ch.at is None:
            return 'stop', None, 0
        ch_end = ch.at + ch.n / self.rate
        resume = self._loop_jump_resume(ch.at, prev_end, loop, eps)
        if resume is not None:
            return 'cut', resume, 0
        if loop and ch.at >= end - eps:
            return 'cut', start, 0
        if loop and ch.at < end < ch_end - eps:
            return 'cut', start, int(round((end - ch.at) * self.rate))
        return 'keep', None, 0

    def wait_flush(self, epoch: int, timeout: float) -> None:
        """Render thread, after queuing the end: waits for a flush (a seek / loop back) or the close."""
        with self._cond:
            if self.epoch == epoch and not self.closed:
                self._cond.wait(timeout)

    def grow(self, frames: int) -> None:
        """Auto: a chunk took long enough that the buffer may not cover the next one: grow before it starves."""
        with self._cond:
            if self.adaptive and frames > self.target:
                self.target = min(self.max, frames)
                if self._follow_target:
                    self.prime = self.target
                self._cond.notify_all()

    def set_target(self, frames: int) -> None:
        with self._cond:
            self.target = frames
            if self._follow_target:
                self.prime = frames
            else:
                self.prime = min(self.prime, frames)
            self._cond.notify_all()

    def note_render(self, seconds: float, frames: int) -> None:
        with self._cond:
            self._busy += seconds
            self._audio += frames / self.rate
            self._worst = max(self._worst, seconds)

    def take_stats(self) -> dict:
        """For the periodic events: the buffer, its fill, starves, and the plugin's load since the last call
        (load_pct = render time / audio time: above 100 the plugin can't keep up at all, no buffer helps)."""
        with self._cond:
            load = 100.0 * self._busy / self._audio if self._audio else 0.0
            worst = self._worst
            self._busy = self._audio = self._worst = 0.0
            return {"ahead_ms": round(self.frames * 1000 / self.rate, 1),
                    "target_ms": round(self.target * 1000 / self.rate, 1),
                    "starves": self.starves, "load_pct": round(load, 1), "render_peak_ms": round(worst * 1000, 1)}

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()


class _LiveInput:
    """The local TCP socket the backend streams the browser's audio into.
    Listens on 127.0.0.1 only and needs `key` first, so nothing else on the
    machine can feed the plugin. A new connection replaces the previous one."""

    def __init__(self):
        self.key = secrets.token_hex(16)
        self.buffer = _LiveBuffer()
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(4)
        self.port = self._server.getsockname()[1]
        self._lock = threading.Lock()
        self._conn: socket.socket | None = None
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def connected(self) -> bool:
        return self._conn is not None

    def close(self) -> None:
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        self._server.close()

    def _accept(self) -> None:
        while True:
            try:
                conn, _addr = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        import numpy as np

        try:
            conn.settimeout(3)
            head = b""
            while b"\n" not in head and len(head) < 256:
                chunk = conn.recv(256)
                if not chunk:
                    raise OSError("closed")
                head += chunk
            line, _, carry = head.partition(b"\n")
            if not secrets.compare_digest(line.strip(), self.key.encode()):
                raise OSError("wrong key")
            conn.settimeout(None)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            conn.close()
            return
        with self._lock:
            previous, self._conn = self._conn, conn
        if previous:
            previous.close()
        try:
            data = carry
            while self._conn is conn:
                usable = len(data) - len(data) % 8  # whole stereo float32 frames only
                if usable:
                    self.buffer.push(np.frombuffer(data[:usable], dtype=np.float32).reshape(-1, 2))
                data = data[usable:]
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
        except OSError:
            pass
        finally:
            with self._lock:
                if self._conn is conn:
                    self._conn = None
            conn.close()


class _Resampler:
    """Streams (2, n) float32 blocks from one rate to another (only used when
    the output device refused the browser's rate)."""

    def __init__(self, in_rate: int, out_rate: int):
        import fractions

        import av

        self._av = av
        self.in_rate = in_rate
        self._time_base = fractions.Fraction(1, in_rate)
        self._pts = 0
        self._audio_converter = av.AudioResampler(format="fltp", layout="stereo", rate=out_rate)

    def __call__(self, block):
        import numpy as np

        frame = self._av.AudioFrame.from_ndarray(np.ascontiguousarray(block, dtype=np.float32),
                                                 format="fltp", layout="stereo")
        frame.sample_rate = self.in_rate
        frame.pts, frame.time_base = self._pts, self._time_base
        self._pts += block.shape[1]
        out = [f.to_ndarray() for f in self._audio_converter.resample(frame)]
        return np.concatenate(out, axis=1) if out else np.zeros((2, 0), dtype=np.float32)


def _is_release(data: bytes) -> bool:
    """Note-off (or note-on at velocity 0), sustain off, all notes/sound off:
    messages that are always safe to deliver late."""
    kind = data[0] & 0xF0
    return (kind == 0x80 or (kind == 0x90 and len(data) > 2 and data[2] == 0)
            or (kind == 0xB0 and len(data) > 2 and (data[1] in (120, 123) or (data[1] == 64 and data[2] < 64))))


class _MidiRouter:
    """MIDI for the open plugin: hardware inputs (app/hosting/midi.py, opened
    in this process) and the Playground's on-screen keyboard (the "midi"
    command), queued for the audio thread. Each block takes what arrived
    during the previous block, placed at the same relative position: a
    constant one-block delay instead of jitter. While no audio loop delivers
    MIDI, note-ons are dropped (never replayed later in a burst); releases are
    kept, so a key let go during a restart doesn't hang. Held notes are
    tracked so panic() can release them."""

    MAX_QUEUE = 4096

    def __init__(self):
        self._lock = threading.Lock()
        self._queue: collections.deque = collections.deque(maxlen=self.MAX_QUEUE)
        self._listening = False
        self._panic = False
        self.channel = 0  # hardware inputs: 0 = every channel, else only 1..16
        # Bypass pitch bend: hardware pitch-bend messages (0xEn, 14-bit, centre 8192) are dropped
        # before they count (count / last / recent) or reach the plugin.
        # Turning it on centres the bend on every channel, so a bend held at that moment can't stick.
        self.block_pitchbend = False
        self._center_bend = False
        self.held: set = set()  # (channel, key) the plugin got a note-on for (audio thread only)
        self.count = 0  # messages received, for the activity indicator
        self.last = ""  # the last one, as hex
        self.recent: list = []  # [[time.time(), device, [bytes]]] since the last "midi" event (capped)
        self.dirty = False
        self._inputs = None  # app.hosting.midi.MidiInputs, created on first use
        self.inputs = {"open": [], "failed": [], "available": []}

    def push(self, data: bytes, t: float | None = None, device: str = "") -> None:
        """A channel message from a hardware input (`device`) or the on-screen
        keyboard (no device: the channel filter doesn't apply)."""
        if not data or not 0x80 <= data[0] <= 0xEF:
            return
        data = bytes(data)
        if self.block_pitchbend and (data[0] & 0xF0) == 0xE0:
            return  # bypassed pitch bend: not counted, not shown, not played
        if device:  # for the toolbar's MIDI indicator: every hardware message, even filtered ones
            with self._lock:
                self.recent.append([time.time(), device, list(data)])
                self.dirty = True
        if device and self.channel and (data[0] & 0x0F) != self.channel - 1:
            return
        with self._lock:
            self.count += 1  # a filtered-out message still shows the keyboard is sending
            self.last = data.hex(" ").upper()
            self.dirty = True
            if self._listening or _is_release(data):
                self._queue.append((time.perf_counter() if t is None else t, data))

    def listen(self, on: bool) -> None:
        """An audio loop starts (or stops) delivering MIDI to the plugin."""
        with self._lock:
            self._listening = on
            if on:  # what waited meanwhile: only releases are still meaningful
                kept = [(t, d) for t, d in self._queue if _is_release(d)]
                self._queue.clear()
                self._queue.extend(kept)

    def panic(self) -> None:
        """All notes off: the next block releases every held note and sends
        sustain off, all notes off and all sound off on every channel."""
        with self._lock:
            self._queue.clear()
            self._panic = True

    def drain(self, now: float, since: float, block: int) -> list:
        """[(offset, bytes)] for the block about to render: what arrived
        between `since` (the previous drain) and `now`, spread over the block
        the way it was spread over that time. Audio thread."""
        with self._lock:
            items = list(self._queue)
            self._queue.clear()
            panic, self._panic = self._panic, False
            center, self._center_bend = self._center_bend, False
        events = [(0, m) for m in self._release_all()] if panic else []
        if center and not panic:  # panic centres the bend too
            events += [(0, bytes((0xE0 | ch, 0x00, 0x40))) for ch in range(16)]
        if panic:
            self.dirty = True  # the held count changed: report it
        span = now - since
        for t, data in items:
            offset = int((t - since) / span * block) if span > 0 else 0
            events.append((min(max(offset, 0), block - 1), data))
            self._track(data)
        events.sort(key=lambda e: e[0])  # stable: the panic messages stay first
        return events

    def _track(self, data: bytes) -> None:
        kind, ch = data[0] & 0xF0, data[0] & 0x0F
        if kind == 0x90 and len(data) > 2 and data[2] > 0:
            self.held.add((ch, data[1]))
        elif kind in (0x80, 0x90) and len(data) > 1:
            self.held.discard((ch, data[1]))
        elif kind == 0xB0 and len(data) > 2 and data[1] in (120, 123):
            self.held = {(c, k) for c, k in self.held if c != ch}

    def _release_all(self) -> list[bytes]:
        msgs = [bytes((0x80 | ch, key, 0)) for ch, key in sorted(self.held)]
        self.held = set()
        for ch in range(16):  # sustain off, all notes off, all sound off, pitch bend to centre
            msgs += [bytes((0xB0 | ch, 64, 0)), bytes((0xB0 | ch, 123, 0)), bytes((0xB0 | ch, 120, 0)),
                     bytes((0xE0 | ch, 0x00, 0x40))]
        return msgs

    def set_block_pitchbend(self, on: bool) -> None:
        with self._lock:
            if on and not self.block_pitchbend:
                self._center_bend = True
            self.block_pitchbend = bool(on)

    def set_inputs(self, wanted, channel: int, reserved=()) -> dict:
        """Opens the hardware inputs `wanted` ("*" = all, a list of ids, empty
        = none) and sets the channel filter. Returns {open, failed, available}."""
        from app.hosting import midi

        self.channel = channel if 0 <= channel <= 16 else 0
        if not wanted and self._inputs is None:
            self.inputs = {"open": [], "failed": [], "available": [d["id"] for d in midi.list_inputs()]}
            return self.inputs
        if self._inputs is None:
            self._inputs = midi.MidiInputs(self.push)
        self.inputs = self._inputs.open(wanted, reserved)
        return self.inputs

    def shutdown(self) -> None:
        if self._inputs is not None:
            try:
                self._inputs.shutdown()
            except Exception:  # noqa: BLE001
                pass

    def stats(self) -> dict:
        with self._lock:
            self.dirty = False
            recent, self.recent = self.recent[-32:], []
            return {"count": self.count, "last": self.last, "held": len(self.held), "recent": recent}


def _report_midi(router: _MidiRouter, stop: threading.Event) -> None:
    """The activity indicator: a "midi" event at most every 0.1 s, only when
    something arrived."""
    while not stop.wait(0.1):
        if router.dirty:
            emit("midi", **router.stats())


def _valid_midi_messages(events) -> list[bytes]:
    """Extract non-empty byte payloads from take_midi_out() dicts in order, skipping midi=None."""
    out = []
    for event in events:
        raw = event.get("midi") if isinstance(event, dict) else None
        if raw is None:
            continue
        data = bytes(raw)
        if data:
            out.append(data)
    return out


class _MidiOutSender:
    """Non-blocking FIFO queue for plugin MIDI output (app/hosting/midi_output.py).

    The audio/render thread enqueues bytes without waiting; a background thread sends
    them in order so a slow or stalled WinMM port never stalls audio rendering."""

    MAX_QUEUE = 4096

    def __init__(self, port: str | None = None, sink=None):
        self._lock = threading.Lock()
        self._wake = threading.Condition(self._lock)
        self._queue: collections.deque = collections.deque(maxlen=self.MAX_QUEUE)
        raw_port = os.environ.get("VEXT_MIDI_OUTPUT") if port is None else port
        self._port = self._clean_port(raw_port)
        self._sink = sink
        self._closed = False
        self._thread: threading.Thread | None = None

    @staticmethod
    def _clean_port(port) -> str | None:
        text = str(port or "").strip()
        return text or None

    @property
    def port(self) -> str | None:
        with self._lock:
            return self._port

    def set_output(self, port: str | None = None, sink=None) -> None:
        with self._lock:
            self._port = self._clean_port(port)
            self._sink = sink
            if self._port is None and self._sink is None:
                self._queue.clear()

    def enqueue(self, events) -> None:
        """Queue MIDI bytes from take_midi_out() without blocking the caller."""
        if not events:
            return
        messages = _valid_midi_messages(events)
        if not messages:
            return
        with self._lock:
            if self._closed or (self._sink is None and self._port is None):
                return
            self._queue.extend(messages)
            if self._thread is None:
                # Start lazily so plugins without MIDI output or unconfigured sessions spawn no thread.
                self._thread = threading.Thread(target=self._run, name="midi-out", daemon=True)
                self._thread.start()
            self._wake.notify()

    def _run(self) -> None:
        while True:
            with self._lock:
                while not self._queue and not self._closed:
                    self._wake.wait(timeout=0.5)
                if self._closed and not self._queue:
                    return
                data = self._queue.popleft()
                sink, port = self._sink, self._port
            self._send_one(data, sink, port)

    @staticmethod
    def _send_one(data: bytes, sink, port: str | None) -> None:
        try:
            if sink is not None:
                sink(data)
            elif port is not None:
                from app.hosting import midi_output

                midi_output.send_midi(port, data)
        except Exception:  # noqa: BLE001 - a missing or busy MIDI port must not stop audio or the sender
            pass

    def shutdown(self, timeout: float = 1.0) -> None:
        with self._lock:
            self._closed = True
            thread = self._thread
            port = self._port
            self._wake.notify_all()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        if port is not None:
            try:
                from app.hosting import midi_output

                midi_output.close_outputs()
            except Exception:  # noqa: BLE001
                pass


def tone_block(start: int, n: int, rate: int, total: int):
    """Frames [start, start+n) of the test tone (TEST_TONE: a quiet sine with
    10 ms fades), as a (2, n) float32 block."""
    import numpy as np

    i = np.arange(start, start + n, dtype=np.float64)
    fade = max(1, int(rate * 0.01))
    envelope = np.clip(np.minimum(i / fade, (total - i) / fade), 0.0, 1.0)
    wave = TEST_TONE["amplitude"] * envelope * np.sin(2 * np.pi * TEST_TONE["hz"] * i / rate)
    return np.repeat(wave[None, :].astype(np.float32), 2, axis=0)


class _Tone:
    """Configuration > Audio's Test while this worker is playing: the test tone
    mixed into what it plays (the device is already this worker's)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pos = self._total = 0
        self._rate = 0

    def start(self) -> None:
        with self._lock:
            self._pos, self._total, self._rate = 0, -1, 0  # sized at the first block (its rate)

    def mix(self, sound, rate: int):
        with self._lock:
            if self._total == -1 or self._rate != rate and self._total:
                self._pos, self._total, self._rate = 0, int(TEST_TONE["seconds"] * rate), rate
            if self._pos >= self._total:
                return sound
            n = min(sound.shape[1], self._total - self._pos)
            start = self._pos
            self._pos += n
        sound = sound.copy()
        sound[:, :n] += tone_block(start, n, rate, self._total)
        return sound


GAIN_MIN_DB, GAIN_MAX_DB = -60.0, 12.0  # the frame's IN / OUT knobs; at the minimum: silence
BALANCE_RANGE_DB = (-40.0, 24.0)  # how far Auto-Balance may turn the output down / up
BALANCE_TAU_S = 0.6  # its loudness estimates (and its gain) follow over about this long
BALANCE_REF_DBFS = -18.0  # an instrument has no input to match: its output aims here (RMS)
LIMIT_CEILING = 10 ** (-1.0 / 20)  # Auto-Balance's safety limiter: peaks stay under -1 dBFS
LIMIT_RELEASE_S = 0.25


def _db_to_gain(db) -> float:
    if db is None or db <= GAIN_MIN_DB:
        return 0.0
    return 10 ** (float(db) / 20)


class _Gains:
    """The frame's IN and OUT gains around the plugin, and Auto-Balance.

    IN scales what goes into the plugin, OUT what comes out (bypassed: the dry
    signal, IN and OUT still apply). Auto-Balance (not while bypassed) keeps
    the output about as loud as what went in, so a plugin that adds +30 dB can
    still be heard safely: two slow loudness estimates (input after IN,
    output after OUT) set a gain that glides there, and a limiter with an
    instant attack keeps peaks under -1 dBFS. Every gain change is ramped over
    a block: no zipper noise. Audio thread; set() from any thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self.in_db, self.out_db, self.auto = 0.0, 0.0, False
        self._in = self._out = 1.0  # the gains the last block ended at
        self._ms_in = self._ms_out = 0.0  # mean squares (Auto-Balance's loudness estimates)
        self.balance_db = 0.0
        self._balance = 1.0
        self._limit = 1.0
        self.reduction_db = 0.0  # what the limiter takes off now (report)

    def set(self, in_db=None, out_db=None, auto=None) -> dict:
        with self._lock:
            if in_db is not None:
                self.in_db = max(GAIN_MIN_DB, min(GAIN_MAX_DB, float(in_db)))
            if out_db is not None:
                self.out_db = max(GAIN_MIN_DB, min(GAIN_MAX_DB, float(out_db)))
            if auto is not None and bool(auto) != self.auto:
                self.auto = bool(auto)
                self._ms_in = self._ms_out = 0.0
            return self.info()

    def info(self) -> dict:
        return {"in_db": self.in_db, "out_db": self.out_db, "auto_balance": self.auto,
                "balance_db": round(self.balance_db, 1) if self.auto else 0.0,
                "reduction_db": round(self.reduction_db, 1) if self.auto else 0.0}

    @staticmethod
    def _ramp(block, start: float, end: float):
        import numpy as np

        if start == end:
            return block if end == 1.0 else block * np.float32(end)
        return block * np.linspace(start, end, block.shape[1], dtype=np.float32)[None, :]

    def pre(self, data):
        """IN: what the plugin gets."""
        with self._lock:
            target = _db_to_gain(self.in_db)
        out = self._ramp(data, self._in, target)
        self._in = target
        return out

    def post(self, sound, reference, rate: int, balance: bool = True):
        """OUT, then Auto-Balance and its limiter. `reference`: what went into
        the plugin (None: an instrument, which aims at BALANCE_REF_DBFS)."""
        import numpy as np

        with self._lock:
            target, auto = _db_to_gain(self.out_db), self.auto and balance
        sound = self._ramp(sound, self._out, target)
        self._out = target
        if not auto:
            self.reduction_db = 0.0
            self._balance, self._limit = 1.0, 1.0
            return sound
        n = sound.shape[1]
        # The first audible block sets the estimates outright: no loud start while they settle.
        a = 1.0 if self._ms_out <= 1e-12 else 1.0 - np.exp(-n / (rate * BALANCE_TAU_S))
        ms_out = float(np.mean(sound * sound))
        self._ms_out += a * (ms_out - self._ms_out)
        if reference is not None:
            ms_in = float(np.mean(reference * reference))
            self._ms_in += (1.0 if self._ms_in <= 1e-12 else a) * (ms_in - self._ms_in)
            ref_ms = self._ms_in
        else:
            ref_ms = 10 ** (BALANCE_REF_DBFS / 10) if self._ms_out > 1e-10 else 0.0
        if ref_ms > 1e-8 and self._ms_out > 1e-12:  # both sides audible: aim the output at the input
            want = 10 * np.log10(ref_ms / self._ms_out)
            want = max(BALANCE_RANGE_DB[0], min(BALANCE_RANGE_DB[1], want))
            self.balance_db += a * (want - self.balance_db)
        gain = 10 ** (self.balance_db / 20)
        if a == 1.0:
            self._balance = gain  # primed: no ramp from unity
        sound = self._ramp(sound, self._balance, gain)
        self._balance = gain
        peak = np.abs(sound).max(axis=0).astype(np.float64) if n else np.zeros(0)
        # Per-sample gain the ceiling needs; the gain is the lowest of "what each sample needs" and "the
        # previous gain released linearly": instant attack (never above the ceiling), smooth release,
        # and it starts from the previous block's last gain, so there is no step between blocks.
        with np.errstate(divide="ignore"):
            need = np.minimum(1.0, LIMIT_CEILING / np.maximum(peak, 1e-12))
        step = 1.0 / (rate * LIMIT_RELEASE_S)
        idx = np.arange(n, dtype=np.float64)
        env = np.concatenate(([self._limit], need - (idx + 1) * step))
        gain = np.minimum(1.0, np.minimum.accumulate(env)[1:] + (idx + 1) * step) if n else np.zeros(0)
        gain = np.minimum(gain, need)
        if n:
            sound = sound * gain.astype(np.float32)[None, :]
            self._limit = float(gain[-1])
        self.reduction_db = -20 * float(np.log10(max(float(gain.min()), 1e-6))) if n and gain.min() < 1.0 else 0.0
        return soft_limit(sound)


def _clean_envelope(ops) -> list:
    out = []
    for op in ops or []:
        if isinstance(op, dict) and op.get("type") in ("fade_in", "fade_out", "gain"):
            out.append({"type": op["type"], "start_s": float(op.get("start_s") or 0),
                        "end_s": float(op.get("end_s") or 0), "gain": float(op.get("gain") or 1.0)})
    return out


def _clean_mix(mix) -> dict | None:
    if not isinstance(mix, dict) or not mix.get("path"):
        return None
    gain = lambda key: min(1.0, max(0.0, float(mix.get(key, 1.0))))  # noqa: E731
    return {"path": str(mix["path"]), "source": gain("source"), "recording": gain("recording")}


def _clean_loop(loop) -> tuple | None:
    try:
        start, end = float(loop[0]), float(loop[1])
    except (TypeError, ValueError, IndexError):
        return None
    return (max(0.0, start), end) if end - max(0.0, start) >= 0.01 else None


def _output_device_name(device) -> str:
    return device["name"] if device else "the default device"


class Player:
    """Plays one source at a time through the plugin: a file, or live input.
    Commands (from the stdin thread) only change flags under the lock; the
    playback thread applies them. Every start gets a new generation number, so
    a superseded playback thread can never emit events again."""

    REPORT_EVERY = 0.25  # seconds between position / live / instrument events

    def __init__(self, plugin, live_input: _LiveInput | None, midi: _MidiRouter | None = None,
                 midi_out: _MidiOutSender | None = None):
        self.plugin = plugin
        self.live_input = live_input
        self.midi = midi or _MidiRouter()
        self.midi_out = midi_out or _MidiOutSender()
        self.tone = _Tone()
        self.gains = _Gains()  # the frame's IN / OUT and Auto-Balance
        self.bypass = False
        self.position = 0.0
        self._lock = threading.Lock()
        self._wake = threading.Condition(self._lock)
        self._gen = 0
        self._mode: str | None = None  # 'file' | 'live' | 'instrument' | None
        self._paused = False
        self._seek_to: float | None = None
        self._thread: threading.Thread | None = None
        self._source: str | None = None  # the file playing
        self._live_rate = 48000  # the rate the live input arrives at
        self.stream_info: dict | None = None  # the open stream (see _open_stream), while one plays
        self._signal_patch = None
        self._signal_audio = None
        # The Audio tab (file playback): its edits as a gain envelope (envelope_gain), the
        # loop (start_s, end_s) or None, dry = no plugin (its recording played back), and
        # the recording of what comes out of the plugin (_Recorder).
        self.envelope: list = []
        self.loop: tuple | None = None
        # A selection played once (start_s, end_s): playing ends at end_s (exactly, so a
        # recording ends there too); a seek outside it plays on to the file's end.
        self.until: tuple | None = None
        # The Audio tab's recording played along with the file, both into the plugin (a chain:
        # what one plugin made is what the next one hears): {path, source, recording} (gains,
        # the panes' M buttons), or None. Recording again drops it (that file gets overwritten).
        self.mix: dict | None = None
        self.dry = False
        self.recorder = _Recorder()
        # The analysis ring (app/analysis_tap.py): every block that plays is copied into it for
        # the Analyzer and the browser recording. None until plugin_host sends the "tap" command.
        self._tap = None
        # MIDI reaches instruments and every effect with an event input (all three hosts take MIDI and audio).
        self.is_instrument = bool(getattr(plugin, "is_instrument", False))
        self.accepts_midi = self.is_instrument or bool(getattr(plugin, "accepts_midi", False))
        self.midi_out_capable = bool(getattr(plugin, "midi_out_capable", False))
        # No audio output (VST3 analyzers / MIDI effects, app/hosting/vst3.py): fed the audio, the input is heard.
        self.no_output = bool(getattr(plugin, "no_output", False))
        # The Plugin buffer's learned target (seconds) per kind of playback: the next play starts with what
        # this one needed (Auto only; never shrinks while the worker lives).
        self._learned_s = 0.0
        self._learned_live_s = 0.0
        # One plugin call at a time: a render thread that outlived a timed-out join can't overlap the next one.
        self._plugin_lock = threading.Lock()
        # The Plugin buffer of the file playing (follow_loop when the loop changes), and whether the output
        # is waiting for it (priming after a start / seek, or starved): the playhead doesn't move then.
        self._queue: _RenderQueue | None = None
        self.buffering = False

    def _plugin_delay(self) -> int:
        """The latency the plugin reports now, in frames (it may change with its settings): see _Align."""
        try:
            value = getattr(self.plugin, "latency_samples", 0)
            return max(0, min(int(value or 0), int(MAX_PLUGIN_DELAY_S * 192000)))
        except Exception:  # noqa: BLE001 - not reported: taken as none
            return 0

    def _drain_midi_out(self) -> None:
        take = getattr(self.plugin, "take_midi_out", None)
        if not callable(take):
            return
        try:
            events = take()
        except Exception:  # noqa: BLE001 - MIDI out failure must not break audio rendering
            return
        if events:
            self.midi_out.enqueue(events)

    def _process(self, data, rate: int, events=()):
        """One block through the plugin (with the MIDI `events` [(offset, bytes)]
        if it takes MIDI). Always (2, n) float32."""
        with self._plugin_lock:
            if events and self.accepts_midi:
                out = self.plugin(data, rate, reset=False, midi=events)
            else:
                out = self.plugin(data, rate, reset=False)
            self._drain_midi_out()
            return out

    def _through(self, data, rate: int, events, bypass: bool):
        """One block of a source through IN, the plugin, OUT and Auto-Balance.
        Bypassed: the dry signal (IN and OUT still apply), but the plugin
        still processes it, so its state stays warm for switching back."""
        sent = self.gains.pre(data)
        if bypass and self.no_output:
            # An analyzer (no output: it's heard dry anyway): bypassed = no longer fed.
            return self.gains.post(sent, sent, rate, balance=False)
        wet = self._process(sent, rate, events)
        return self.gains.post(sent if bypass else wet, sent, rate, balance=not bypass)

    def _gain_report(self) -> dict:
        g = self.gains.info()
        return {"balance_db": g["balance_db"], "reduction_db": g["reduction_db"]}

    def _midi_for(self, now: float, since: float, block: int) -> list:
        """The MIDI for the next block, when this plugin takes MIDI."""
        return self.midi.drain(now, since, block) if self.accepts_midi else []

    def _fresh_start(self) -> None:
        """Clears tails before a new source (the hosts run it on the main thread themselves)."""
        if hasattr(self.plugin, "reset"):
            self.plugin.reset()

    def _prepare_stream_plugin(self, block: int, fresh: bool = True) -> None:
        """Matches the plugin's max block size to the stream's before rendering starts; reactivating
        for a new block size already clears tails, so reset() is not run a second time."""
        set_block = getattr(self.plugin, "set_block_size", None)
        if callable(set_block) and getattr(self.plugin, "block_size", block) != block:
            set_block(block)
            return
        if fresh:
            self._fresh_start()

    def _say(self, gen: int, event: str, **fields) -> bool:
        """Emits only while `gen` is still the current playback."""
        with self._lock:
            if gen != self._gen:
                return False
            callback = getattr(self.plugin, 'graph_event', None)
            if callback:
                callback(event, fields)
            emit(event, **fields)
            return True

    def play(self, source: str, start_s: float, audio: dict, paused: bool = False, envelope=None, loop=None,
             dry: bool = False, until=None, mix=None) -> None:
        stopped = self.stop()
        if stopped == "live":
            emit("live_stopped")
        if dry:
            self.record_off()  # the recording plays back: nothing to record
        started = threading.Event()
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._mode, self._paused, self._seek_to = "file", bool(paused), None
            self._source = source
            self.position = max(0.0, float(start_s or 0))
            self.envelope = _clean_envelope(envelope)
            self.loop = _clean_loop(loop)
            self.until = _clean_loop(until)
            self.dry = bool(dry)
            self.mix = _clean_mix(mix) if not dry and self.recorder.want is None else None
        self._thread = threading.Thread(
            target=self._run_file, args=(gen, source, self.position, audio, started), daemon=True)
        self._thread.start()
        started.wait(timeout=5)  # until playing (or the failure) has been reported

    def instrument(self, audio: dict) -> None:
        """Renders the instrument (or MIDI-out effect) continuously (silence until
        notes arrive) until stopped: what makes it playable from MIDI."""
        if not (self.is_instrument or (self.no_output and self.midi_out_capable)):
            raise RuntimeError("this plugin isn't an instrument")
        self.stop()
        started, result = threading.Event(), {}
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._mode, self._paused, self._seek_to = "instrument", False, None
        self._thread = threading.Thread(target=self._run_instrument, args=(gen, audio, started, result), daemon=True)
        self._thread.start()
        started.wait(timeout=10)
        if result.get("error"):
            raise RuntimeError(result["error"])

    def reconfigure(self, audio: dict) -> str | None:
        """New audio settings: whatever plays restarts with them right away (a
        file from where it is, still paused if it was). Returns the mode."""
        key = tuple(audio.get(k) for k in ("driver", "device", "samplerate", "blocksize", "safe", "buffer"))
        with self._lock:
            mode, paused, source, position = self._mode, self._paused, self._source, self.position
            if mode and getattr(self, "_reconfig_state", None) == (self._gen, mode, key):
                return mode  # nothing changed since the last restart: don't tear the stream down again
        if mode == "file" and source:
            self.play(source, position, audio, paused=paused, envelope=self.envelope, loop=self.loop, dry=self.dry)
        elif mode == "live":
            self.live(audio, self._live_rate)
        elif mode == "instrument":
            self.instrument(audio)
        elif mode == "signal":
            self.signal(self._signal_patch[0], audio)
        with self._lock:
            self._reconfig_state = (self._gen, mode, key) if mode else None
        return mode

    def signal(self, patch, audio):
        """Start continuous generation, or replace parameters without restarting playback."""
        from app.signal_stream import prepare
        prepared = prepare(patch)  # expensive waveform table work stays off the audio thread
        with self._lock:
            if self._mode == 'signal' and self._signal_audio == audio:
                self._signal_patch = prepared
                return
        self.stop()
        self.record_off()
        started, result = threading.Event(), {}
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._signal_patch, self._signal_audio = prepared, dict(audio)
            self._mode = 'signal'
        self._thread = threading.Thread(target=self._run_signal, args=(gen, audio, started, result), daemon=True)
        self._thread.start()
        if not started.wait(8):
            self.stop()
            raise RuntimeError('The signal audio device did not start in time')
        if result.get('error'):
            raise RuntimeError(result['error'])

    def _run_signal(self, gen, audio, started, result):
        from app import analysis_tap
        from app.signal_stream import SignalStream
        import numpy as np
        com, boost, out = _com_init(), None, None
        try:
            sd = sounddevice_module(audio.get('driver') == 'asio')
            notes = []
            out, rate, block, info = self._open_stream(sd, audio, notes)
            with self._lock:
                if gen != self._gen:
                    return
                prepared = self._signal_patch
                self.stream_info = info
            synth = SignalStream(prepared, rate)
            self._prepare_stream_plugin(block, fresh=True)
            tap = self._tap_start(rate, analysis_tap.SIGNAL, True)
            tap_seen = self._tap
            out.start()
            self._say(gen, 'signal_started', audio=info, note=' '.join(notes))
            started.set()
            boost = _pro_audio_thread()
            if self.accepts_midi:
                self.midi.listen(True)
            _play_signal_blocks(self, gen, prepared, synth, rate, block, tap, tap_seen, out, np, analysis_tap)
        except Exception as exc:
            result['error'] = f"Couldn't play the signal: {exc}"
            if started.is_set():
                self._say(gen, 'error', message=result['error'])
        finally:
            if out is not None:
                out.close()
            if self.accepts_midi:
                self.midi.listen(False)
            _normal_thread(boost)
            _com_done(com)
            started.set()
            _signal_run_ended(self, gen)

    def set_envelope(self, ops) -> None:
        """The Audio tab's edits changed while the file plays: heard from the next block."""
        with self._lock:
            self.envelope = _clean_envelope(ops)

    def set_mix(self, source=None, recording=None) -> None:
        """The M buttons while the recording plays along (gains 0..1; None: unchanged)."""
        with self._lock:
            if self.mix is None:
                return
            mix = dict(self.mix)
            for key, value in (("source", source), ("recording", recording)):
                if value is not None:
                    mix[key] = min(1.0, max(0.0, float(value)))
            self.mix = mix

    def set_loop(self, loop) -> None:
        """A new loop (or none) while the file plays: what the Plugin buffer holds for the old one is dropped
        (_RenderQueue.follow_loop), so the sound follows the selection at once, in step with the playhead."""
        with self._lock:
            self.loop = _clean_loop(loop)
            loop, queue = self.loop, self._queue if self._mode == "file" and not self._paused else None
        if queue is not None and queue.follow_loop(loop) and not queue.frames:
            with self._lock:
                self.buffering = True  # nothing left to play until it's rendered again: the playhead waits
                emit("position", position_s=round(self.position, 3), buffering=True)

    def record_on(self, path: str, duration_s: float) -> None:
        """Arms the recording: while the file plays through the plugin, what
        comes out is written to `path` (see _Recorder)."""
        if not path or not duration_s or float(duration_s) <= 0:
            raise ValueError("record needs the file's path and length")
        with self._lock:
            self.recorder.want = {"path": str(path), "duration_s": float(duration_s)}
            mixed, self.mix = self.mix is not None, None  # it's about to be overwritten: the file alone plays on
        if mixed:
            emit("mix", on=False)
        emit("record", on=True, path=str(path))

    def record_off(self) -> None:
        """Disarms the recording and closes its file (the backend may delete it then)."""
        with self._lock:
            armed = self.recorder.want is not None
            self.recorder.want = None
            dirty = self.recorder.close()
        if armed or dirty:
            callback = getattr(self.plugin, 'graph_event', None)
            if callback:
                callback('record', {'on': False, 'dirty': dirty})
            emit("record", on=False, dirty=dirty)

    def set_tap(self, path: str) -> None:
        """Creates the analysis ring at `path` (what plays from the next start writes into it)."""
        from app import analysis_tap

        self.close_tap()
        self._tap = analysis_tap.TapWriter(str(path))

    def close_tap(self) -> None:
        """Lets go of the ring file (Windows can't delete a mapped file): before the worker exits."""
        tap, self._tap = self._tap, None
        if tap is not None:
            tap.close()

    def _tap_start(self, rate: int, mode: int, has_before: bool = True):
        """Starts the ring for this playback (None without one); returns the writer."""
        tap = self._tap
        if tap is not None:
            tap.start(rate, mode, has_before)
        return tap

    def test_tone(self) -> dict:
        """Mixes the test tone into what plays now; returns its stream info."""
        with self._lock:
            info = dict(self.stream_info) if self.stream_info and self._mode and not self._paused else None
        if info is None:
            raise RuntimeError("nothing is playing")
        self.tone.start()
        return info

    def live(self, audio: dict, rate: int) -> None:
        """Plays the live input (at `rate`) through the plugin until stopped."""
        stopped = self.stop()
        if stopped == "file":
            emit("stopped", finished=False, position_s=round(self.position, 3))
        self.record_off()
        started, result = threading.Event(), {}
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._mode, self._paused, self._seek_to = "live", False, None
            self._live_rate = int(rate or 48000)
        self._thread = threading.Thread(
            target=self._run_live, args=(gen, audio, int(rate or 48000), started, result), daemon=True)
        self._thread.start()
        started.wait(timeout=5)
        if result.get("error"):
            raise RuntimeError(result["error"])

    def stop(self) -> str | None:
        """Ends the current playback. Returns what was playing ('file', 'live' or None)."""
        with self._lock:
            mode = self._mode
            self._gen += 1
            self._mode, self._paused, self._seek_to = None, False, None
            self._wake.notify_all()
        if self._thread and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=3)
            _join_or_fail(self._thread, 7)
        if mode == 'signal' and self._tap is not None:
            self._tap.idle()
        return mode

    def stop_live(self) -> bool:
        with self._lock:
            live = self._mode == "live"
        return bool(live and self.stop())

    def pause(self) -> None:
        with self._lock:
            if self._mode == "live":
                raise RuntimeError("the browser is playing: pause it there")
            if self._mode == "file" and not self._paused:
                self._paused = True
                emit("paused", position_s=round(self.position, 3))

    def resume(self) -> None:
        with self._lock:
            if self._mode == "live":
                raise RuntimeError("the browser is playing: control it there")
            if self._mode == "file" and self._paused:
                self._paused = False
                self._wake.notify_all()
                emit("resumed", position_s=round(self.position, 3))

    def seek(self, seconds: float) -> None:
        with self._lock:
            if self._mode != "file":
                raise RuntimeError("nothing is playing")
            self._seek_to = self.position = max(0.0, float(seconds))
            if self.until and not self.until[0] - 0.001 <= self.position < self.until[1]:
                self.until = None  # moved out of the selection: plays on
            self._wake.notify_all()
            # Rendered again from there before it's heard: the playhead waits for it (buffering).
            self.buffering = not self._paused
            emit("position", position_s=round(self.position, 3), buffering=self.buffering)

    def set_bypass(self, on: bool) -> None:
        with self._lock:
            self.bypass = bool(on)
            emit("bypass", on=self.bypass)

    @staticmethod
    def _open_stream(sd, audio: dict, notes: list):
        """The output stream for the audio settings `audio` {driver, device,
        samplerate, blocksize, safe} (see stream_latency for the latency and
        Safe Mode). Rather than failing, falls back, each step explained in
        `notes`: the device's own rate, shared mode (exclusive refused), then
        the system default device. Returns (stream, rate, block, info)."""
        rate = int(audio.get("samplerate") or 48000)
        block = int(audio.get("blocksize") or 1024)
        safe = bool(audio.get("safe"))
        _apply_audio_priority(audio)  # before any audio thread starts: they all open their stream here
        driver, device, system = Player._select_output_device(sd, audio, notes)
        attempts = Player._output_attempts(device, system, rate, driver)
        error = None
        for dev, r, drv, note in attempts:
            try_block = block
            if drv == "asio" and dev:
                try:
                    pref = asio_preferred_buffer(sd, dev["index"])
                    if isinstance(pref, int) and 16 <= block <= 8192 and pref != block:
                        with PORTAUDIO_LOCK:
                            sd._terminate()
                            sd._initialize()
                            refreshed = find_output_device(sd, dev["id"], "asio")
                            if refreshed is not None:
                                dev = refreshed
                        pref = asio_preferred_buffer(sd, dev["index"])
                    if isinstance(pref, int) and 16 <= pref <= 8192:
                        try_block = pref
                except Exception:  # noqa: BLE001 - fall back to requested blocksize
                    pass
            try:
                out = sd.OutputStream(samplerate=r, channels=2, dtype="float32", blocksize=try_block,
                                      device=dev["index"] if dev else None, extra_settings=stream_extra(sd, dev, drv),
                                      latency=stream_latency(try_block, r, safe, dev))
            except (sd.PortAudioError, ValueError) as e:
                error = error or e
                continue
            if note:
                notes.append(note)
            info = {"driver": drv, "device": dev["id"] if dev else "", "device_name": _output_device_name(dev),
                    "hostapi": dev["hostapi"] if dev else "", "rate": r, "block": try_block, "safe": safe,
                    "buffer_ms": round(try_block * 1000 / r, 1), "latency_ms": round(float(out.latency) * 1000, 1)}
            return out, r, try_block, info
        raise error or RuntimeError("no output device")

    @staticmethod
    def _select_output_device(sd, audio, notes) -> tuple[str, dict | None, dict | None]:
        driver = audio.get("driver") if audio.get("driver") in DRIVERS else "wasapi"
        api = DRIVERS[driver]
        wanted = (audio.get("device") or "").strip()
        system = find_output_device(sd, "")
        if api == "ASIO" and not has_asio(sd):
            notes.append("ASIO applies from the next plugin you open (this one started its sound with another "
                         "driver type); playing through the system default until then.")
            driver, device = "wasapi", system
        else:
            driver, device = _find_driver_output(sd, wanted, driver, api, system, notes)

        return driver, device, system

    @staticmethod
    def _output_attempts(device, system, rate, driver) -> list[tuple[dict | None, int, str, str | None]]:
        attempts = [(device, rate, driver, None)]
        if device and int(device["default_samplerate"]) != rate:
            own = int(device["default_samplerate"])
            attempts.append((device, own, driver, f"{_output_device_name(device)} refused {rate:,} Hz; playing at {own:,} Hz."))
        if driver == "wasapi_exclusive":
            attempts.append((device, rate, "wasapi", f"{_output_device_name(device)} refused exclusive mode (another app may "
                                                     "hold it); playing in shared mode."))
        if system and (device is None or system["index"] != device["index"]):
            attempts.append((system, rate, "wasapi", f"{_output_device_name(device)} couldn't play; playing through the system "
                                                     f"default ({system['name']})."))
        return attempts

    def _run_file(self, gen, source, start_s, audio, started: threading.Event) -> None:
        """The output thread of file playback: opens the stream and takes the rendered blocks from the
        Plugin buffer as the device needs them (the render thread, _render_file, runs the plugin ahead)."""
        import numpy as np

        com = _com_init()  # this thread opens the stream (ASIO needs COM here)
        sd = sounddevice_module(audio.get("driver") == "asio")
        decoder = None
        along = None  # the recording playing along (self.mix), read in step with the file
        queue = render = None  # the Plugin buffer, and the render thread filling it (it owns decoder and along)
        adaptive = False
        finished = False
        boost = None
        try:
            notes: list[str] = []
            out, rate, block, info = self._open_stream(sd, audio, notes)
            try:
                target, adaptive = render_target(audio.get("buffer"), rate, block, False, self._learned_s)
                queue = _RenderQueue(rate, block, target, adaptive)
                info = {**info, "buffer": str(audio.get("buffer") or "auto"),
                        "target_ms": round(target * 1000 / rate, 1)}
                decoder = _open_decoder(source, rate)
                if start_s > 0:
                    decoder.seek(start_s)
                along = _open_mix_decoder(self, rate, start_s, along)
                self._prepare_stream_plugin(block, fresh=True)  # no tail of a previous track
                running = False  # the stream starts with the first block (not at all if paused at once)
                with self._lock:
                    if gen != self._gen:
                        return
                    self.stream_info = info
                    emit("playing", source=source, file=os.path.basename(source), duration_s=decoder.duration,
                         position_s=round(self.position, 3), paused=self._paused, note=" ".join(notes), audio=info,
                         dry=self.dry, loop=list(self.loop) if self.loop else None, mix=self.mix is not None)
                started.set()
                boost = _pro_audio_thread()
                if self.accepts_midi:
                    self.midi.listen(True)
                tap = self._tap_start(rate, 5 if self.dry else 1)
                graph_monitor = hasattr(self.plugin, 'graph_consume')
                pause_ack = threading.Event() if graph_monitor else None
                render = threading.Thread(target=self._render_file,
                                          args=(gen, queue, decoder, along, rate, block, start_s, pause_ack), daemon=True)
                render.start()  # from here the render thread owns decoder and along
                with self._lock:
                    if gen == self._gen:
                        self._queue, self.buffering = queue, True
                finished, running, until, loop = _play_file_blocks(self, gen, out, rate, block, queue, graph_monitor, pause_ack, running, tap, np, finished)
                _finish_file_output(finished, running, out, until, loop, decoder, self, gen)
            finally:
                _close_file_output(self, queue, render, adaptive, rate, out)
        except Exception as e:  # noqa: BLE001  # report anything, keep the editor alive
            self._say(gen, "error", message=f"Playback failed: {e}")
            finished = False
        finally:
            _normal_thread(boost)
            _com_done(com)
            started.set()
            _file_run_ended(self, gen, render, decoder, along, finished)

    def _render_file(self, gen, queue: _RenderQueue, decoder, along, rate: int, block: int, start_s: float,
                     pause_ack=None) -> None:
        """The render thread of file playback: the source through the plugin into `queue`, ahead of the
        device (the output thread in _run_file takes the blocks). Owns `decoder` and `along`: closes them."""
        state = {"along": along}
        import numpy as np

        com = _com_init()
        boost = _pro_audio_thread()
        state['base'], state['written'], state['ended'], state['since'] = start_s, 0, False, time.perf_counter()
        state['align'] = _Align(rate)  # plugin delay compensation: what comes out is put at the file time it came from
        state['feed'] = 0  # the stretch of input the plugin is fed now: every seek / jump starts another (see emit)
        state['expect'] = None  # the file time the next audio out should have (None: whatever comes, after a seek)
        state['last_out_end'] = 0
        state['epoch'] = queue.epoch

        def go_to(t: float) -> None:
            decoder.seek(t)
            if state['along'] is not None:
                state['along'].seek(t)
            state['base'], state['written'], state['ended'] = t, 0, False
            state['feed'] += 1  # what the plugin still holds of the input before this is dropped as it comes out
            state['expect'] = t

        def emit_out(wet, n_out: int, bypass: bool, loop) -> float | None:
            """Puts what the plugin just handed back into the queue, each stretch at the file time of the
            input it came from (_Align), and records it there. Bypassed, the input itself (after IN) is played,
            delayed the same way, so switching is seamless. Output that is still the plugin's start-up latency,
            the tail of the silence fed after the end, or from before a seek, is dropped. Output that was
            rendered for a loop that has changed since (past the new end, or a jump back it doesn't make)
            stops it: returns where to go on from, else None."""
            state['expect'], state['last_out_end'], resume = _emit_file_output(self, gen, rate, state['align'], n_out, state['delay'], state['feed'], state['expect'], wet, bypass, loop, queue, state['epoch'])
            return resume

        def finish(bypass: bool) -> None:
            """The source ended: silence goes through the plugin until what it still holds of the file has
            come out (a plugin with latency hands its last part back later), then the end goes in."""
            tail = max(0, min(int(getattr(self.plugin, 'graph_flush_frames', 0)), rate * 10))
            remainder = _drain_file_latency(self, gen, queue, state, block, rate, np, emit_out, bypass)
            _finish_graph_tail(self, queue, state['epoch'], tail, remainder, gen, block, rate, np)

        state['delay'] = self._plugin_delay()
        try:
            _render_file_blocks(self, gen, queue, decoder, rate, block, pause_ack, state, go_to, finish, emit_out, np)
        except Exception as e:  # noqa: BLE001  # report anything: the output thread must end, not play silence
            queue.failed = True
            self._say(gen, "error", message=f"Playback failed: {e}")
            queue.put(_Chunk(end=True), queue.epoch)
        finally:
            decoder.close()
            if state['along'] is not None:
                state['along'].close()
            _normal_thread(boost)
            _com_done(com)

    def _run_live(self, gen, audio, rate, started: threading.Event, result: dict) -> None:
        """The output thread of live input: opens the stream at the configured hardware rate/block,
        resamples incoming browser audio to `out_rate` in exact `block`-frame slices, and processes
        through a short live jitter cushion (independent of Plugin buffer)."""
        import numpy as np

        com = _com_init()  # this thread opens the stream (ASIO needs COM here)
        sd = sounddevice_module(audio.get("driver") == "asio")
        buffer = self.live_input.buffer
        queue = render = None
        adaptive = False
        boost = None
        try:
            for attempt in range(2):
                notes: list[str] = []
                use_audio = (
                    {**audio, "driver": "wasapi", "device": "", "samplerate": rate}
                    if attempt == 1
                    else audio
                )
                if attempt == 1:
                    notes.append("The ASIO driver timed out (its clock may be locked by Windows audio); "
                                 "playing through Windows WASAPI instead.")
                out, out_rate, block, info = self._open_stream(sd, use_audio, notes)
                queue = render = None
                adaptive = True
                try:
                    safe = bool(audio.get("safe"))
                    prime = max(2 * block, int((0.13 if safe else 0.09) * out_rate))
                    base_s = LIVE_SAFE_S if safe else LIVE_START_S
                    target = max(prime + block, int(max(base_s, self._learned_live_s) * out_rate))
                    target = min(target, max(prime + block, int(LIVE_MAX_S * out_rate)))
                    queue = _RenderQueue(out_rate, block, target, True, prime_frames=prime, max_s=LIVE_MAX_S)
                    info = {**info, "buffer": "auto", "target_ms": round(target * 1000 / out_rate, 1)}
                    buffer.configure(limit=max(4 * BROWSER_CHUNK, int(0.45 * rate)))
                    buffer.active = True
                    self._prepare_stream_plugin(block, fresh=True)
                    with self._lock:
                        if gen != self._gen:
                            return
                        self.stream_info = info
                        emit("live_started", rate=rate, out_rate=out_rate, block=block, note=" ".join(notes), audio=info)
                    started.set()
                    if boost is None:
                        boost = _pro_audio_thread()
                    if self.accepts_midi:
                        self.midi.listen(True)
                    out.start()
                    tap = self._tap_start(out_rate, 2)
                    feeder = _LiveOutStream(buffer, rate, out_rate, block)
                    render = threading.Thread(target=self._render_live,
                                              args=(gen, queue, buffer, feeder, out_rate, block), daemon=True)
                    render.start()
                    _play_live_blocks(self, gen, out, out_rate, rate, block, queue, buffer, tap, np)
                    break
                except Exception as inner_exc:
                    if attempt == 0 and info.get("driver") == "asio" and (
                        "-9987" in str(inner_exc) or "timed out" in str(inner_exc).lower()
                    ):
                        continue
                    raise
                finally:
                    buffer.active = False
                    if queue is not None:
                        queue.close()  # the render thread stops at its next step
                    stuck = False
                    if render is not None:
                        render.join(timeout=3)
                        stuck = not _join_or_fail(render, 7, raise_error=False)
                    if adaptive and queue is not None:
                        self._learned_live_s = min(LIVE_MAX_S, max(self._learned_live_s, queue.target / out_rate))
                    if self.accepts_midi:
                        self.midi.listen(False)
                    out.close()
                    if stuck:
                        raise RuntimeError("the previous render thread is still inside the plugin: not restarting the stream")
        except Exception as e:  # noqa: BLE001  # report anything, keep the editor alive
            result["error"] = f"Couldn't play the browser's audio: {e}"
            if started.is_set():  # failed later: nobody is waiting for the result
                self._say(gen, "error", message=result["error"])
        finally:
            _normal_thread(boost)
            _com_done(com)
            started.set()
            _live_run_ended(self, gen)

    def _render_live(self, gen, queue: _RenderQueue, buffer: _LiveBuffer, feeder: _LiveOutStream,
                     out_rate: int, block: int) -> None:
        """The render thread of live input: exact `(2, block)` blocks at `out_rate` through the plugin into
        `queue`. When input stops (navigation / pause) silence is rendered after LIVE_IDLE_S so tails ring out."""
        import numpy as np

        com = _com_init()
        boost = _pro_audio_thread()
        epoch = queue.epoch  # live input is never flushed: one epoch for the whole run
        align = _Align(out_rate)
        silence = np.zeros((2, block), dtype=np.float32)
        last_input, since = time.monotonic(), time.perf_counter()
        gap_target = None  # the queue's target when the input last stopped coming
        try:
            while gen == self._gen and not queue.closed:
                if not queue.wait_room(0.05):
                    continue
                slew_limit = max(2 * queue.target, int(0.24 * out_rate))
                data = feeder.take_block(slew_limit)
                now = time.monotonic()
                data, gap_target, last_input = _live_input_block(data, gap_target, now, last_input, queue, buffer, block, out_rate, silence)
                if data is None:
                    continue
                with self._lock:
                    if gen != self._gen:
                        break
                    bypass = self.bypass
                since = _render_live_block(self, data, out_rate, since, block, queue, align, bypass, None, epoch)
        except Exception as e:  # noqa: BLE001  # report anything: the output thread must end, not play silence
            self._say(gen, "error", message=f"Couldn't play the browser's audio: {e}")
            queue.put(_Chunk(end=True), queue.epoch)
        finally:
            _normal_thread(boost)
            _com_done(com)

    def _run_instrument(self, gen, audio, started: threading.Event, result: dict) -> None:
        """The instrument's sound: renders block after block from the MIDI that
        arrived meanwhile (silence while nothing plays)."""
        import numpy as np

        event = "instrument"
        com = _com_init()  # this thread opens the stream (ASIO needs COM here)
        sd = sounddevice_module(audio.get("driver") == "asio")
        boost = None
        try:
            notes: list[str] = []
            out, rate, block, info = self._open_stream(sd, audio, notes)
            try:
                self._prepare_stream_plugin(block, fresh=False)
                with self._lock:
                    if gen != self._gen:
                        return
                    self.stream_info = info
                    emit(event + "_started", note=" ".join(notes), audio=info)
                started.set()
                boost = _pro_audio_thread()
                if self.accepts_midi:
                    self.midi.listen(True)
                _play_instrument_blocks(self, gen, block, out, rate, event, np)
            finally:
                if self.accepts_midi:
                    self.midi.listen(False)
                out.close()
        except Exception as e:  # noqa: BLE001  # report anything, keep the editor alive
            result["error"] = f"Couldn't start the instrument sound: {e}"
            if started.is_set():
                self._say(gen, "error", message=result["error"])
        finally:
            _normal_thread(boost)
            _com_done(com)
            started.set()
            _instrument_run_ended(self, gen, event)


# ---------- main ----------

def _commands(plugin, player: Player, close_editor: threading.Event, reveal=None, graph=False, main_thread=None) -> None:
    graph_buffer = None
    for line in sys.stdin:
        msg, failure, result = {}, None, None
        try:
            msg = json.loads(line)
            cmd = msg.get("cmd")
            graph_buffer, result = _graph_command(graph, cmd, graph_buffer, player, msg, plugin, main_thread)

            audio = {k: msg.get(k) for k in ("device", "samplerate", "blocksize", "driver", "safe", "buffer")}
            _plugin_transport_command(plugin, cmd, msg, player)
            try:
                _playback_command(cmd, msg, player, audio)
                _source_command(cmd, msg, player, audio)
            except Exception:
                if cmd in _START_COMMANDS:  # the plugin's transport follows what the player really does
                    _restore_transport(plugin, player)
                raise
            if _editor_command(cmd, msg, player, reveal, main_thread=main_thread):
                break
        except Exception as e:  # noqa: BLE001
            failure = str(e) or type(e).__name__
            if not isinstance(msg, dict) or msg.get("id") is None:
                emit("error", message=failure)
        finally:
            if isinstance(msg, dict) and msg.get("id") is not None:
                emit("ack", id=msg["id"], error=failure, result=result)
    if graph_buffer is not None:
        graph_buffer.close()
    player.stop()
    player.record_off()
    player.close_tap()  # its file can be deleted once the worker is gone
    player.midi.shutdown()  # the MIDI keyboards are free for other apps again
    midi_out = getattr(player, "midi_out", None)
    if midi_out is not None:
        midi_out.shutdown()
    close_editor.set()


# ---------- loading ----------

class LoadError(Exception):
    """A plugin that can't be opened, with a reason code the backend keeps
    (plugin_host.ISSUE_CODES) and a sentence for the user."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _options(args) -> dict:
    """--format VST3|VST2|CLAP  --name <plugin in a multi-plugin file / shell>
    --hint <catalog name, to pick in a multi-plugin file>  --waves <bundle name>
    --waves-shells <other shells of its version, | separated: tried when the file doesn't offer --waves>
    --cache <folder for the shell-names cache>  --probe (load, process, exit)
    --hidden (wait for the frame, see _Hold)  --capture <png> (the picture job)
    --capture-screen (the picture job: show it at the bottom at once, see _auto_capture)."""
    opts = {"format": None, "name": None, "hint": None, "waves": None, "cache": None, "probe": False,
            "hidden": False, "graph": False, "capture": None, "capture_screen": False,
            "rate": 48000, "block": 1024}
    items = list(args)
    i = 0
    while i < len(items):
        key = items[i]
        if key in ("--probe", "--hidden", "--capture-screen", "--list-shell", "--refresh", "--graph"):
            opts[key[2:].replace("-", "_")] = True
            i += 1
        elif key.startswith("--") and i + 1 < len(items):
            opts[key[2:]] = items[i + 1]
            i += 2
        else:
            i += 1
    return opts


def _format_of(path: str) -> str:
    low = path.lower().rstrip("\\/")
    if low.endswith(".clap"):
        return "CLAP"
    if low.endswith(".dll"):
        return "VST2"
    return "VST3"


def _take_stdout():
    """The event pipe, kept for ourselves. Plugins' native code writes to fd 1
    (printf, std::cout) and would corrupt the JSON lines: fd 1 (and the Win32
    standard output) now point at stderr, and events go to a private copy."""
    sys.stdout.flush()
    try:
        fd = os.dup(1)
        os.dup2(2, 1)
        return os.fdopen(fd, "w", encoding="utf-8", errors="replace", buffering=1)
    except OSError:  # no usable stderr: keep the old behaviour
        return sys.stdout


def _add_dll_dirs(path: str) -> None:
    """Lets the plugin find DLLs it ships next to itself (or in its vendor's
    folder). A plain LoadLibrary doesn't look in the plugin's own folder;
    PATH is searched last, so this never shadows a system DLL."""
    from app.hosting import deps

    binary = deps.vst3_binary(path) if _format_of(path) == "VST3" else path
    dirs = deps.search_dirs(binary or path)
    if dirs:
        os.environ["PATH"] = os.pathsep.join(dirs + [os.environ.get("PATH", "")])


def _shell_names(shell: str, cache_dir: str | None, refresh: bool = False) -> list[str]:
    """The plugins a VST3 shell (a WaveShell) exposes; cached per file
    (path, size, mtime), since listing them means loading every one (~20 s). `refresh` lists them
    again: the shell file doesn't change when a plugin is licensed, but what it offers does."""
    from app.hosting import vst3

    st = os.stat(shell)
    key = f"{shell.lower()}|{st.st_size}|{int(st.st_mtime)}"
    cache_file = os.path.join(cache_dir, "shell-names.json") if cache_dir else None
    cache = {}
    if cache_file and os.path.exists(cache_file):
        try:
            with open(cache_file, encoding="utf-8") as f:
                cache = json.load(f)
        except (OSError, ValueError):
            cache = {}
    if key in cache and not refresh:
        return cache[key]
    global _loading_step
    _loading_step = "Listing the plugins in the Waves shell"
    emit("status", message=f"{_loading_step}…")
    names = vst3.audio_class_names(shell)
    _loading_step = "Loading the plugin"
    if cache_file:
        cache = {k: v for k, v in cache.items() if not k.startswith(shell.lower() + "|")}
        cache[key] = names
        os.makedirs(cache_dir, exist_ok=True)
        tmp = cache_file + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f)
        os.replace(tmp, cache_file)
    return names


def _explain_vst3(error: Exception, binary: str) -> LoadError:
    """A VST3 load failure in words: 32-bit, a missing DLL (by name), a plugin that refused to start, or
    VEXT's own host's reason."""
    from app.hosting import deps
    from app.hosting.vst2 import describe_load_error

    if why := deps.wrong_arch(binary):
        return LoadError("bitness", why)
    if isinstance(error, OSError):
        code = {193: "bitness", 126: "missing_dll", 127: "missing_dll"}.get(getattr(error, "winerror", None), "failed")
        return LoadError(code, describe_load_error(binary, error))
    text = str(error) or type(error).__name__
    if "initialize" in text or "couldn't create" in text:
        return LoadError("refused", "the plugin loaded but didn't start (it may need to be activated in its "
                                    "vendor's app, or its installation is damaged)")
    if "no audio input or output" in text:
        return LoadError("bus_layout", "its channel layout isn't supported (it has no audio input or output)")
    return LoadError("failed", f"VEXT's VST3 host couldn't load it: {text}")


def _vst3_binary(path: str):
    """The plugin's 64-bit binary (a bundle's inner one), else why it can't open."""
    from app.hosting import deps

    binary = deps.vst3_binary(path)
    if binary is None:
        if "x86-win" in deps.bundle_arches(path):
            raise LoadError("bitness", "it is a 32-bit plugin (its bundle has no 64-bit binary)")
        raise LoadError("damaged", "the bundle has no Windows 64-bit binary (damaged installation?)")
    if why := deps.wrong_arch(binary):
        raise LoadError("bitness", why)
    return binary


def _waves_pick(path: str, binary: str, opts: dict, given_names: list[str] | None = None) -> tuple[str, str, str]:
    """(shell file, its binary, the shell plugin's name) for a Waves row: the first shell that offers
    the bundle's plugin, the one the launch chose first (--waves-shells: the other shells of its major
    version, newest first). `given_names`: the given shell's names when already known (a capture module
    holds them). A shell that can't be listed is skipped, after the first. Raises not_licensed, naming
    the shells checked, when none offers it."""
    from app.hosting import deps, waves

    bundle = opts["waves"]
    shells = list(dict.fromkeys([path, *(s for s in (opts.get("waves-shells") or "").split("|") if s)]))
    checked = []
    for i, shell in enumerate(shells):
        shell_binary = binary if i == 0 else (deps.vst3_binary(shell) or shell)
        if i:
            _add_dll_dirs(shell)  # its own folder's DLLs, before it is loaded to be listed
        try:
            names = given_names if i == 0 and given_names is not None else _shell_names(shell_binary, opts["cache"])
        except Exception:  # noqa: BLE001
            if i == 0:
                raise
            checked.append(f"{waves.shell_label(shell)} (couldn't be listed)")
            continue
        name = waves.pick(bundle, names)
        if name:
            return shell, shell_binary, name
        checked.append(f"{waves.shell_label(shell)} (lists {len(names)} plugins)")
    raise LoadError("not_licensed", f"the Waves shell doesn't offer '{bundle}' (checked {', '.join(checked)}): "
                                    "most likely it isn't licensed - check Waves Central")


def _load_vst3(path: str, opts: dict, rate: int, block: int):
    """(plugin, its main-thread dispatcher, "VST3", chosen name): VEXT's own VST3 host, the only way a VST3 opens."""
    from app.hosting import win_editor
    from app.hosting.vst3 import Vst3Plugin

    binary = _vst3_binary(path)
    if opts["waves"]:
        _shell, binary, name = _waves_pick(path, binary, opts)
    else:
        name = opts["name"]
    main_thread = win_editor.MainThread()
    try:
        plugin = Vst3Plugin(binary, main_thread, rate, block, hint=opts["hint"] or None, name=name or None)
    except Exception as e:  # noqa: BLE001
        raise _explain_vst3(e, binary) from None
    if not plugin.has_editor:
        try:
            plugin.close()
        except Exception:  # noqa: BLE001
            pass
        raise LoadError("no_editor", NO_EDITOR_REASON)
    return plugin, main_thread, "VST3", plugin.name


def _load(path: str, opts: dict):
    """(plugin, its main-thread dispatcher, format, chosen name)."""
    fmt = (opts["format"] or _format_of(path)).upper()
    if fmt not in ("VST2", "VST3", "CLAP"):
        raise LoadError("format", f"{fmt} plugins can't be hosted")
    if not os.path.exists(path):
        raise LoadError("missing", "the plugin file no longer exists")
    _add_dll_dirs(path)
    rate, block = int(opts["rate"] or 48000), int(opts["block"] or 1024)
    if fmt == "VST3":
        return _load_vst3(path, opts, rate, block)
    return _load_editor_plugin(path, opts, rate, block, fmt)


def _visible_windows(exclude=None) -> list[str]:
    """Titles of this process's visible top-level windows (a dialog while
    loading), except `exclude` (the editor). Cloaked windows count: shown,
    just not on the screen yet."""
    pid, titles = os.getpid(), []

    @_ENUM_PROC
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and _user32.IsWindowVisible(hwnd) and int(hwnd or 0) != int(exclude or 0):
            buf = ctypes.create_unicode_buffer(200)
            _user32.GetWindowTextW(hwnd, buf, 200)
            titles.append(buf.value or "untitled")
        return True

    _user32.EnumWindows(visit, 0)
    return titles


_loading_step = "Loading the plugin"  # what the load is doing now, for the status line


def _watch_loading(done: threading.Event) -> None:
    """While the plugin loads: how long it's been, and any window it opened
    (registration / authorization dialogs block loading until answered)."""
    start, last = time.monotonic(), None
    while not done.wait(1.0):
        seconds = int(time.monotonic() - start)
        windows = _visible_windows()
        if windows:
            message = f"The plugin opened a window (“{windows[0]}”): answer it to finish loading."
        elif seconds >= 5:
            message = f"{_loading_step}… {seconds // 5 * 5} s"
        else:
            continue
        if message != last:
            last = message
            emit("status", message=message, dialog=bool(windows), seconds=seconds)


def _exit_now(code: int) -> None:
    """Ends the process without running DLL unload code: several plugins hang or
    crash in it (seen: Antares AVOX, Arturia REFRACT, NI Supercharger). Every
    event has been written by then."""
    try:
        _stdout.flush()
    except Exception:  # noqa: BLE001
        pass
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess(kernel32.GetCurrentProcess(), code)
    os._exit(code)  # not reached


def _release(plugin, _main_thread) -> None:
    """Closes a VST2/CLAP plugin properly (main thread); a watchdog ends the
    process if that hangs."""
    close = getattr(plugin, "close", None)
    if close is None:
        return
    watchdog = threading.Timer(5.0, _exit_now, args=(0,))
    watchdog.daemon = True
    watchdog.start()
    try:
        close()
    except Exception:  # noqa: BLE001
        pass
    watchdog.cancel()


def _disable_ime() -> None:
    """Turns the Windows IME (IMM) off for every thread of this process. Must
    run before any window exists.

    JUCE 7/8 plugins (55 of the 479 binaries here: every Vox Samples plugin,
    IK Multimedia, BABY Audio, W.A.Production, Convology XT…) answer
    WM_IME_SETCONTEXT with ImmIsUIMessageW(their own window, …), and
    ImmIsUIMessageW sends the message straight back to that window: a
    recursion that only ends when win32k refuses to nest more callbacks. With
    python.exe's 2.9 MB main-thread stack that limit comes first; with the
    PyInstaller sidecar's 1.9 MB the stack overflows first, inside a window
    callback, and the worker dies with STATUS_FATAL_USER_CALLBACK_EXCEPTION
    (0xc000041d in USER32/IMM32/ntdll). It happened whenever such a plugin's
    window got or lost keyboard focus (a click in it, then a click anywhere
    else). Without IMM no window gets WM_IME_SETCONTEXT, and where one still
    does (text services: IK's Classic Comp v6), _guard_imm_is_ui_message
    makes ImmIsUIMessageW stop forwarding to non-IME windows. The cost: no IME
    composition (CJK input) in plugin text fields; typing, dead keys and
    shortcuts are unaffected."""
    try:
        imm = ctypes.WinDLL("imm32")
        imm.ImmDisableIME.argtypes = [wintypes.DWORD]
        imm.ImmDisableIME(0xFFFFFFFF)  # (DWORD)-1: all threads of this process
    except (OSError, AttributeError):
        pass
    _guard_imm_is_ui_message()


# The IME UI messages ImmIsUIMessageW forwards (from its code on Windows 11 26100):
# WM_IME_STARTCOMPOSITION, _ENDCOMPOSITION, _COMPOSITION, _SETCONTEXT, _NOTIFY,
# _COMPOSITIONFULL, _SELECT, _SYSTEM.
_IME_UI_MESSAGES = frozenset((0x10D, 0x10E, 0x10F, 0x281, 0x282, 0x284, 0x285, 0x287))
_IMM_UI_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
_imm_hook: dict = {}


def _imm_is_ui_message(hwnd, msg, wparam, lparam):
    """ImmIsUIMessageW as Windows does it, except that it only forwards to an
    IME window: JUCE passes its own window, and forwarding there is the
    recursion _disable_ime describes."""
    if msg not in _IME_UI_MESSAGES:
        return 0
    try:
        if hwnd:
            name = ctypes.create_unicode_buffer(64)
            _user32.GetClassNameW(hwnd, name, 64)
            if "IME" in name.value.upper():
                _user32.SendMessageW(hwnd, msg, wparam, lparam)
    except Exception:  # noqa: BLE001 - never let anything unwind into a window procedure
        pass
    return 1


def _guard_imm_is_ui_message() -> None:
    """Points IMM32's ImmIsUIMessageW at _imm_is_ui_message, for every module
    of this process (a 12-byte jump over its entry). Needed beside
    ImmDisableIME: some plugins (IK Multimedia's Classic Comp v6) still get IME
    messages (text services) and recursed the same way. Only done when the
    entry looks as expected (sub rsp, imm8); otherwise ImmDisableIME alone."""
    import struct

    try:
        imm = ctypes.WinDLL("imm32")
        entry = ctypes.cast(imm.ImmIsUIMessageW, ctypes.c_void_p).value
        if not entry or ctypes.string_at(entry, 3) != b"\x48\x83\xec":
            return
        _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        _user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        _user32.SendMessageW.restype = ctypes.c_ssize_t
        proc = _IMM_UI_PROC(_imm_is_ui_message)
        target = ctypes.cast(proc, ctypes.c_void_p).value
        code = b"\x48\xb8" + struct.pack("<Q", target) + b"\xff\xe0"  # mov rax, target; jmp rax
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.VirtualProtect.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD,
                                            ctypes.POINTER(wintypes.DWORD)]
        kernel32.FlushInstructionCache.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t]
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        old = wintypes.DWORD()
        if not kernel32.VirtualProtect(entry, len(code), 0x40, ctypes.byref(old)):  # PAGE_EXECUTE_READWRITE
            return
        ctypes.memmove(entry, code, len(code))
        kernel32.VirtualProtect(entry, len(code), old.value, ctypes.byref(wintypes.DWORD()))
        kernel32.FlushInstructionCache(kernel32.GetCurrentProcess(), entry, len(code))
        _imm_hook["proc"] = proc  # referenced for the life of the process
    except (OSError, AttributeError, ValueError):
        pass


def _prepare() -> None:
    """Process set-up, before anything can create a window."""
    global _stdout
    _disable_ime()
    try:
        shell = ctypes.WinDLL('shell32')
        shell.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
        shell.SetCurrentProcessExplicitAppUserModelID('com.vext.app')
    except (OSError, AttributeError):
        pass
    _stdout = _take_stdout()
    sys.stdout = sys.stderr  # Python-level prints too
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # real pixels for capture and editor sizes
    except Exception:  # noqa: BLE001
        pass


def _apply_standby_midi_output(msg: dict) -> None:
    """A pre-started worker learns the MIDI output port at assignment: the setting may have changed since it
    started. A load without the key leaves the inherited VEXT_MIDI_OUTPUT as it is."""
    if "midi_output" not in msg:
        return
    port = str(msg.get("midi_output") or "").strip()
    if port:
        os.environ["VEXT_MIDI_OUTPUT"] = port
    else:
        os.environ.pop("VEXT_MIDI_OUTPUT", None)


def _standby() -> tuple[str, list[str]] | None:
    """--standby: imports what every plugin needs, says "ready", then waits for
    {"cmd":"load","path":...,"args":[...]}. None if the backend let it go."""
    import numpy  # noqa: F401 - imported now so the plugin's open doesn't wait for it

    from app.hosting import deps, midi, waves, win_editor  # noqa: F401
    from app.hosting import clap, vst2  # noqa: F401
    from app.hosting import vst3 as _vst3  # noqa: F401

    emit("ready", pid=os.getpid())
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("cmd") == "load" and msg.get("path"):
            _apply_standby_midi_output(msg)
            return str(msg["path"]), [str(a) for a in msg.get("args") or []]
        if msg.get("cmd") == "quit":
            break
    return None


CAPTURE_WAIT_S = 30.0  # the picture job: how long an editor may take to draw itself
CAPTURE_POLL_S = 0.25  # a fine step, so a capture ends soon after the editor stops changing
CAPTURE_STEADY_S = 0.7  # "stopped changing" is judged over this span, not one step (slow fades)
CAPTURE_SETTLE_S = 2.0  # never before this (splash screens, fade-ins)
CAPTURE_ONSCREEN_AFTER_S = 10.0  # blank while cloaked this long: try it really shown, at the bottom


def _picture_signature(image):
    """(64x40 grey thumbnail bytes, detail) of a capture: what "it drew
    something" and "it stopped changing" are judged on."""
    small = image.convert("L").resize((64, 40))
    data = small.tobytes()
    low, high = min(data), max(data)
    mean = sum(data) / len(data)
    spread = (sum((v - mean) ** 2 for v in data) / len(data)) ** 0.5
    return data, (high - low, spread)


def _auto_capture(path: str, done: threading.Event, screen: bool = False) -> None:
    """--capture: waits for the (cloaked) editor to draw itself, then saves it
    as `path` (PNG, written whole) and ends the editor loop. Gives up on a
    dialog next to the editor (a license / registration window), on an editor
    that stays blank, or after CAPTURE_WAIT_S. `screen`: an earlier capture of
    this plugin (or its vendor's) only worked shown, so it is shown at the
    bottom as soon as it exists instead of after CAPTURE_ONSCREEN_AFTER_S blank."""
    start = time.monotonic()
    previous, last_good, tries, method = None, None, 0, "print"
    blank_since = None
    recent: collections.deque = collections.deque()  # (time, signature) of the last CAPTURE_STEADY_S
    try:
        ready, last_good, tries, method = _wait_capture_frame(done, start, screen, previous, last_good, tries, method, blank_since, recent)
        if not ready:
            return
        if last_good is None:
            emit("error", code="blank", message="its window stayed blank (black or one colour)")
            return
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        last_good.save(tmp, "PNG")
        os.replace(tmp, path)
        emit("captured_auto", path=path, width=last_good.width, height=last_good.height, tries=tries,
             method=method, seconds=round(time.monotonic() - start, 1))
    except Exception as e:  # noqa: BLE001
        emit("error", code="failed", message=f"capturing failed: {e}")
    finally:
        done.set()


def _capture_commands(done: threading.Event) -> None:
    """--capture: the only command is quit (or the pipe closing)."""
    for line in sys.stdin:
        if '"quit"' in line:
            break
    done.set()


def _capture_server() -> int:
    """One WaveShell per process, sequential editors; retain one instance to keep its factory warm.

    stdin is read only here, between editors. Stop/timeout kills the worker's job object,
    so no lingering command-reader can consume the next plugin's request.
    """
    global _editor, _hold
    anchor = None
    shell = None
    module = None
    main_thread = None
    emit('ready', pid=os.getpid(), capture_server=True)
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if request.get('cmd') == 'quit':
            _exit_now(0)
        if request.get('cmd') != 'load':
            continue
        path = request.get('path') or ''
        opts = _options(request.get('args') or [])
        key = os.path.normcase(os.path.abspath(path))
        _check_capture_shell(opts, shell, key)
        shell = key
        _editor, _hold = _Editor(), _Hold()
        _hold.start(forever=True)
        loading = threading.Event()
        loader = threading.Thread(target=_watch_loading, args=(loading,), daemon=True)
        loader.start()
        started = time.monotonic()
        try:
            module, main_thread, chosen, plugin, fmt = _load_capture_shell(module, path, main_thread, opts)
        except Exception as exc:
            loading.set()
            emit('error', code=getattr(exc, 'code', 'failed'), message=str(exc))
            _exit_now(1)
        loading.set()
        loader.join(timeout=2)
        _report_capture_loaded(main_thread, plugin, fmt, chosen, started, anchor)
        _show_capture_shell(plugin, opts)
        if anchor is None:
            anchor = plugin  # one anchor only; no growing collection of plugin instances
        else:
            _release(plugin, main_thread)
        _editor.owner = None
        del plugin
        emit('capture_ready', pid=os.getpid())
    _exit_now(0)  # Waves teardown is process termination, never DLL unload during shutdown.


def _list_shell(shell: str, opts: dict) -> int:
    """--list-shell: lists (and caches, see _shell_names) the plugins of a Waves shell for the
    catalog, then exits. No plugin is opened."""
    try:
        names = _shell_names(shell, opts["cache"], bool(opts.get("refresh")))
    except Exception as e:  # noqa: BLE001
        emit("error", code="failed", message=f"Can't list the plugins of this shell: {e}")
        emit("closed")
        _exit_now(1)
    emit("shell_names", names=names)
    emit("closed")
    _exit_now(0)   # the Waves plugins it loaded crash when their DLLs unload


def _class_info(path: str) -> int:
    """--class-info <vst3>: prints the factory's class list (one `class_info` event) and exits. Nothing
    is instantiated. PACE-protected plugins hang on a normal interpreter exit, so it ends at once."""
    from app.hosting import deps, vst3

    def fail(code: str, message: str):
        emit("error", code=code, message=message)
        _exit_now(1)

    binary = deps.vst3_binary(path)
    if not binary:
        fail("missing", "no VST3 binary found")
    reason = deps.wrong_arch(binary)
    if reason:
        fail("wrong_arch", f"Can't read this plugin: {reason}")
    _add_dll_dirs(path)
    try:
        classes, vendor = vst3.class_summary(binary)
    except Exception as e:  # noqa: BLE001
        fail("failed", f"Can't read this plugin's classes: {e}")

    def text(value) -> str:
        return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value or "")

    emit("class_info", factory_vendor=vendor, classes=[
        {"category": text(c["category"]), "title": text(c["title"]), "subs": text(c["subs"]),
         "vendor": text(c["vendor"])} for c in classes])
    _exit_now(0)


def main(plugin_path: str, *args: str) -> int:
    _prepare()
    if plugin_path == '--class-info':
        return _class_info(args[0])
    if plugin_path == '--capture-server':
        return _capture_server()
    if _options(args).get("list_shell"):
        return _list_shell(plugin_path, _options(args))
    if plugin_path == "--standby":
        job = _standby()
        if job is None:
            _exit_now(0)
        plugin_path, args = job
    if plugin_path == '--signal':
        sys.setswitchinterval(.001)
        # An internal dry source, with no plugin DLL, editor or other window.
        class Identity:
            def __call__(self, data, rate, reset=False):
                return data
        player = Player(Identity(), None)
        _editor.ready.set()
        emit('loaded', format='SIGNAL', is_instrument=False, plugin_name='Signal')
        _commands(player.plugin, player, threading.Event())
        emit('closed')
        return 0
    if plugin_path == '--browser-direct':
        sys.setswitchinterval(.001)
        class DirectIdentity:
            def __call__(self, data, rate, reset=False):
                return data
        live_input = _LiveInput()
        player = Player(DirectIdentity(), live_input)
        _editor.ready.set()
        emit('loaded', format='DIRECT', is_instrument=False, plugin_name='Browser',
             live_port=live_input.port, live_key=live_input.key)
        _commands(player.plugin, player, threading.Event())
        emit('closed')
        return 0
    return _run(plugin_path, _options(args))


def _run(plugin_path: str, opts: dict) -> int:
    # The output thread waits at most ~1 ms for the interpreter while a render thread runs Python code.
    sys.setswitchinterval(0.001)
    if opts["capture"]:
        _hold.start(forever=True)  # before loading: a license dialog stays off the screen too
    loading = threading.Event()
    threading.Thread(target=_watch_loading, args=(loading,), daemon=True).start()
    started = time.monotonic()
    plugin, main_thread, fmt, chosen = _load_session_plugin(plugin_path, opts, loading)
    loading.set()
    load_s = round(time.monotonic() - started, 1)

    return _run_loaded_plugin(plugin, main_thread, fmt, chosen, load_s, opts)


def _load_session_plugin(plugin_path, opts, loading):
    try:
        return _load(plugin_path, opts)
    except LoadError as e:
        loading.set()
        emit("error", message=f"Can't open this plugin: {e}", code=e.code)
        emit("closed")
        _exit_now(1)
    except Exception as e:  # noqa: BLE001
        loading.set()
        emit("error", message=f"Can't open this plugin: {e}", code="failed")
        emit("closed")
        _exit_now(1)


def _run_loaded_plugin(plugin, main_thread, fmt, chosen, load_s, opts):
    if opts["probe"]:
        # Headless check (plugin_host check): process a little silence, then quit.
        # An instrument is reported as loaded first, then rendered from MIDI the
        # way the Playground plays it: some crash there (BreakTweaker), and the
        # backend then keeps that instrument's sound off ("rendered" never comes).
        import numpy as np

        _probe_plugin_sound(plugin, fmt, chosen, load_s, np)
        emit("closed")
        _exit_now(0)

    if main_thread is not None:
        _editor.owner = plugin
    state_dispatcher = main_thread
    if opts["capture"]:
        _run_capture_editor(plugin, main_thread, fmt, chosen, load_s, opts)
    hidden = bool(opts["hidden"])
    if hidden:
        plugin.hidden_editor = True
    if opts["hidden"]:
        _hold.start()  # the frame reveals it once placed (no window at the top-left first)
    _space.start()  # Space plays / stops in VEXT, even with the editor focused
    live_input = None if opts.get("graph") else _LiveInput()
    player = Player(plugin, live_input)
    loaded_extra = {"midi_out_capable": bool(player.midi_out_capable)} if hasattr(player, "midi_out_capable") else {}
    tempo = {"tempo_hint": plugin.tempo_hint} if getattr(plugin, "tempo_hint", None) else {}
    emit("loaded", is_instrument=player.is_instrument, name=getattr(plugin, "name", ""),
         live_port=live_input.port if live_input else None, live_key=live_input.key if live_input else None, format=fmt, plugin_name=chosen, load_s=load_s,
         accepts_midi=player.accepts_midi, no_output=player.no_output, **tempo, **loaded_extra)
    close_editor = threading.Event()
    _start_session_watchers(opts, player, close_editor, plugin, state_dispatcher)
    from app.hosting import win_editor

    prev_hidden, prev_precloak = win_editor._default_hidden, win_editor._default_precloak
    win_editor._default_hidden = hidden
    win_editor._default_precloak = not opts.get("waves")  # Waves web-view UIs break when attached cloaked
    try:
        plugin.show_editor(close_editor)  # blocks on the main thread until closed
    except Exception as e:  # noqa: BLE001
        emit("error", message=f"Editor failed: {e}")
    finally:
        win_editor._default_hidden, win_editor._default_precloak = prev_hidden, prev_precloak
    _editor.ready.set()  # no editor any more: nothing for the audio to wait for
    close_editor.set()
    player.stop()
    player.midi.shutdown()
    midi_out = getattr(player, "midi_out", None)
    if midi_out is not None:
        midi_out.shutdown()
    emit("closed")
    _release(plugin, main_thread)
    _exit_now(0)
    return 0




def _run_capture_editor(plugin, main_thread, fmt, chosen, load_s, opts):
    # The picture job: the editor, cloaked, drawn and saved; no audio, no MIDI.
    emit("loaded", is_instrument=bool(getattr(plugin, "is_instrument", False)), name=getattr(plugin, "name", ""),
         format=fmt, plugin_name=chosen, load_s=load_s, accepts_midi=False)
    done = threading.Event()
    threading.Thread(target=_capture_commands, args=(done,), daemon=True).start()
    threading.Thread(target=_watch_editor, args=(done,), daemon=True).start()
    threading.Thread(target=_auto_capture, args=(opts["capture"], done, bool(opts["capture_screen"])),
                     daemon=True).start()
    try:
        plugin.show_editor(done)
    except Exception as e:  # noqa: BLE001
        emit("error", code="failed", message=f"its editor failed: {e}")
    done.set()
    emit("closed")
    _release(plugin, main_thread)
    _exit_now(0)


def _probe_plugin_sound(plugin, fmt, chosen, load_s, np):
    instrument = bool(getattr(plugin, "is_instrument", False))
    try:
        if not instrument:
            plugin(np.zeros((2, 4800), dtype=np.float32), 48000)
            take = getattr(plugin, "take_midi_out", None)
            if callable(take):
                take()
        emit("probed", ok=True, format=fmt, plugin_name=chosen, load_s=load_s, is_instrument=instrument,
             has_editor=bool(getattr(plugin, "has_editor", True)))
    except Exception as e:  # noqa: BLE001
        emit("error", message=f"Can't open this plugin: processing failed ({e})", code="process_failed")
        instrument = False
    if instrument:
        try:
            _probe_instrument(plugin, np)
        except Exception as e:  # noqa: BLE001
            emit("rendered", ok=False, message=str(e))


def _find_driver_output(sd, wanted, driver, api, system, notes):
    device = find_output_device(sd, wanted, driver)
    if device is not None and device["hostapi"] != api:
        # Saved under another driver type: its namesake under this one, else this one's default.
        device = find_output_device(sd, device["name"], driver)
        if device is None or device["hostapi"] != api:
            device = find_output_device(sd, "", driver)
    if device is None:
        device = system
        driver = "wasapi" if device and device["hostapi"] == WASAPI_HOST_NAME else driver
        if wanted:
            notes.append(f"The output device '{wanted.rsplit(', ', 1)[0]}' isn't connected; "
                         "playing through the system default.")
    return driver, device


def _signal_run_ended(self, gen):
    with self._lock:
        if gen == self._gen:
            self._mode, self.stream_info = None, None
            if self._tap is not None:
                self._tap.idle()
            emit('signal_stopped')


def _play_signal_blocks(self, gen, prepared, synth, rate, block, tap, tap_seen, out, np, analysis_tap):
    monitor_gain, last_sound = _test_gain(), None
    last_report, peak, square, measured, xruns, clipped = time.monotonic(), 0., 0., 0, 0, False
    since = time.perf_counter()
    while True:
        with self._lock:
            if gen != self._gen:
                break
            current, bypass = self._signal_patch, self.bypass
        if current is not prepared:
            synth.update(current)
            prepared = current
        before = synth.read(block)
        clipped |= synth.clipped
        tick = time.perf_counter()
        events = self._midi_for(tick, since, block)
        since = tick
        sound = self._through(before, rate, events, bypass)
        tap_seen, tap = _signal_tap_block(self, sound, rate, tap_seen, tap, analysis_tap, before, bypass)
        peak = max(peak, float(np.abs(sound).max()))
        square += float(np.square(sound).sum())
        measured += sound.size
        heard = self.tone.mix(sound, rate) * monitor_gain
        last_sound = heard[:, -1:]
        if out.write(np.ascontiguousarray(soft_limit(heard).T, dtype=np.float32)):
            xruns += 1
        now = time.monotonic()
        if now - last_report >= self.REPORT_EVERY:
            last_report = now
            self._say(gen, 'signal', frames_out=synth.frames, rate=rate, peak_out=peak,
                      rms=math.sqrt(square / measured) if measured else 0,
                      clipped=clipped or peak > 1, xruns=xruns,
                      latency_ms=round(float(out.latency) * 1000, 1))
            peak, square, measured, clipped = 0., 0., 0, False
    if last_sound is not None:
        release = last_sound * np.linspace(1, 0, max(2, round(rate * .004)))
        out.write(np.ascontiguousarray(release.T, dtype=np.float32))


def _reveal_editor_when_ready(fallback, graph):
    if _hold.active and not _hold.forever:
        if _hold._pending:
            _hold._pending = None
            _hold.request_reveal("command")
        elif getattr(_hold, "_intent", None) and (getattr(_hold, "_frameless", False) or _window_owner(_editor.hwnd)):
            _hold.request_reveal(_hold._intent)
        elif fallback is None and not graph:
            fallback = threading.Timer(REVEAL_FALLBACK_S, _hold.request_reveal, args=("timeout",))
            fallback.daemon = True
            fallback.start()
    return fallback


def _report_editor_size(hwnd, last):
    width, height = _client_size(hwnd)
    if width > 0 and height > 0 and (hwnd, width, height) != last:  # A zero-sized client area means the window is minimized.
        last = (hwnd, width, height)
        emit("editor", hwnd=int(hwnd), width=width, height=height, hidden=_hold.active)
        _editor.ready.set()
    return last




def _load_editor_plugin(path, opts, rate, block, fmt):
    from app.hosting import deps, win_editor

    if why := deps.wrong_arch(path):
        raise LoadError("bitness", why)
    main_thread = win_editor.MainThread()
    try:
        plugin = _instantiate_editor_plugin(fmt, path, main_thread, rate, block, opts)
    except LoadError:
        raise
    except Exception as e:  # noqa: BLE001
        text = str(e) or type(e).__name__
        if "32-bit" in text:
            code = "bitness"
        elif "DLL" in text:
            code = "missing_dll"
        else:
            code = "not_licensed" if "licensed" in text else "failed"
        raise LoadError(code, text) from None
    if not plugin.has_editor:
        try:
            plugin.close()
        except Exception:  # noqa: BLE001
            pass
        raise LoadError("no_editor", NO_EDITOR_REASON)
    return plugin, main_thread, fmt, getattr(plugin, "name", "")


def _editor_command(cmd, msg, player, reveal, main_thread=None):
    if cmd == "pause":
        player.pause()
    elif cmd == "resume":
        player.resume()
    elif cmd == "seek":
        player.seek(msg["seconds"])
    elif cmd == "bypass":
        player.set_bypass(msg.get("on", False))
    elif cmd == "stop":
        mode = player.stop()
        player.record_off()
        emit("stopped", finished=False, position_s=round(player.position, 3))
        if mode in ("live", "instrument", "signal"):
            emit(f"{mode}_stopped")
    elif cmd == "capture":
        how = capture_editor(msg["path"])
        emit("captured", path=msg["path"], method=how)
    elif cmd == "gain":  # the frame's IN / OUT knobs and Auto-Balance (any of them)
        emit("gain", **player.gains.set(msg.get("in_db"), msg.get("out_db"), msg.get("auto_balance")))
    elif cmd == "reveal":  # a held editor (--hidden) that no frame will reveal
        if reveal is not None:
            reveal()
        else:
            _hold.request_reveal("command", frameless=bool(msg.get("frameless")))
    elif cmd == "hold":
        _hold.request_hold(main_thread=main_thread)
    elif cmd == "quit":
        return True
    return False


def _source_command(cmd, msg, player, audio):
    if cmd == 'signal':
        _signal_command(msg, player, audio)
    elif cmd == "instrument":
        if msg.get("on", True):
            player.instrument(audio)
        elif player.stop() == "instrument":
            emit("instrument_stopped")
    elif cmd == "reconfigure":
        player.reconfigure(audio)
    elif cmd == "panic":
        player.midi.panic()
    elif cmd == "midi_inputs":
        player.midi.set_block_pitchbend(bool(msg.get("block_pitchbend")))
        emit("midi_inputs", **player.midi.set_inputs(msg.get("inputs"), int(msg.get("channel") or 0), msg.get("reserved") or []))
    elif cmd == "midi_output":
        player.midi_out.set_output(port=msg.get("port"))
    elif cmd == "tone":
        emit("tone", audio=player.test_tone())
    elif cmd == "tap":  # the analysis ring's file (app/analysis_tap.py)
        player.set_tap(msg["path"])


def _playback_command(cmd, msg, player, audio):
    if cmd == "transport":
        # Transport updates were handled above; no audio command is needed.
        pass
    elif cmd == "midi":  # the on-screen keyboard: [[status, data1, data2], ...]
        for event in msg.get("events") or []:
            player.midi.push(bytes(int(b) & 0xFF for b in event[:3]))
    elif cmd == "play":
        player.play(msg["source"], msg.get("start_s") or 0, audio, envelope=msg.get("envelope"),
                    loop=msg.get("loop"), dry=bool(msg.get("dry")), until=msg.get("until"), mix=msg.get("mix"))
    elif cmd == "mix":  # the M buttons while the recording plays along
        player.set_mix(msg.get("source"), msg.get("recording"))
    elif cmd == "edit":  # the Audio tab's edits (fades, Normalize) while it plays
        player.set_envelope(msg.get("envelope"))
    elif cmd == "loop":
        player.set_loop(msg.get("range"))
    elif cmd == "record":
        if msg.get("on", True):
            player.record_on(msg.get("path"), msg.get("duration_s"))
        else:
            player.record_off()
    elif cmd == "live":
        _live_command(msg, player, audio)
    elif cmd == "live_rate":
        player._live_rate = int(msg.get("rate") or 48000)


_START_COMMANDS = ("play", "live", "signal", "instrument", "resume")


def _playing_now(player) -> bool:
    if player is None:
        return False
    with player._lock:
        return bool(player._mode) and not player._paused


def _restore_transport(plugin, player):
    transport = getattr(plugin, "set_transport", None)
    if transport is not None:
        transport(playing=_playing_now(player))


def _plugin_transport_command(plugin, cmd, msg, player):
    transport = getattr(plugin, "set_transport", None)
    stop_inactive_signal = cmd == 'signal' and not msg.get('on', True) and player._mode != 'signal'
    if transport is not None and not stop_inactive_signal:
        if cmd == "transport":
            from app.hosting import tempo_hint
            playing = msg.get("playing")
            if msg.get("idle") and _playing_now(player):
                # A stop reported late (the file or the browser's audio ended as another one started) must not
                # stop what is playing now.
                playing = None
            bpm, position = tempo_hint.clamp_bpm(msg.get("bpm")), msg.get("position")
            if playing is not None or bpm is not None or position is not None:
                transport(bpm=bpm, playing=playing, position=position)
        elif cmd in _START_COMMANDS:
            transport(playing=bool(msg.get("on", True)),
                      position=msg.get("start_s", 0) if cmd=="play" else None)
        elif cmd in ("stop", "pause", "quit"):
            transport(playing=False)
        elif cmd == "seek":
            transport(position=msg.get("seconds", 0))


def _graph_command(graph, cmd, graph_buffer, player, msg, plugin, main_thread):
    result = None
    if graph and cmd in ("midi_inputs", "midi_output", "instrument", "play", "live", "signal", "record", "tap"):
        raise RuntimeError("Graph instances cannot start their own audio or MIDI devices")
    if cmd == "graph_attach":
        if not graph or graph_buffer is not None:
            raise RuntimeError("Graph buffer cannot be attached")
        from app.graph_rpc import GraphBuffer
        graph_buffer = GraphBuffer.attach(msg["name"], int(msg["max_frames"]))
    elif cmd == "graph_process":
        if not graph or graph_buffer is None:
            raise RuntimeError("Graph buffer is not attached")
        result = graph_buffer.render(player, msg)
    elif cmd == "graph_transport":  # the Patcher's master tempo or play state, between blocks
        if not graph or graph_buffer is None:
            raise RuntimeError("Graph buffer is not attached")
        graph_buffer.apply_transport(player, msg.get("transport") or {})
    elif cmd in ("graph_get_state", "graph_set_state"):
        from app.graph_rpc import state_operation
        result = state_operation(plugin, player, main_thread, cmd, msg.get("state"))
    return graph_buffer, result


def _instrument_run_ended(self, gen, event):
    with self._lock:
        if gen == self._gen:
            self._mode = None
            self.stream_info = None
            tap_now = self._tap  # read once: close_tap() may run at quit
            if tap_now is not None:
                tap_now.idle()
            emit(event + "_stopped")


def _play_instrument_blocks(self, gen, block, out, rate, event, np):
    silence = np.zeros((2, block), dtype=np.float32)
    gain, xruns, frames_out, peak_out = _test_gain(), 0, 0, 0.0
    since, last_report = time.perf_counter(), time.monotonic()
    out.start()
    tap = self._tap_start(rate, 3, False)  # an instrument has no input
    live_buf = self.live_input.buffer if self.live_input is not None else None
    backing_feeder = None
    backing_primed = False
    backing_last = None
    backing_rate = 0
    if live_buf is not None:
        live_buf.configure(limit=max(4 * BROWSER_CHUNK, int(0.45 * max(rate, 48000))))
        live_buf.active = True
    try:
        while True:
            with self._lock:
                if gen != self._gen:
                    break
                bypass = self.bypass
                in_rate = int(self._live_rate or rate)
            tick = time.perf_counter()
            events = self.midi.drain(tick, since, block) if self.accepts_midi else ()
            since = tick
            wet = self._process(silence, rate, events)
            # An instrument has no dry signal: bypassed = muted.
            sound = self.gains.post(silence if bypass else wet, None, rate, balance=not bypass)
            if live_buf is not None:
                if backing_feeder is None or backing_rate != in_rate:
                    backing_feeder = _LiveOutStream(live_buf, in_rate, rate, block)
                    backing_rate = in_rate
                prime_need = max(2 * block, int(0.09 * rate))
                avail = backing_feeder.pending.shape[1] + int(live_buf.fill * rate / max(1, in_rate))
                if not backing_primed and avail >= prime_need:
                    backing_primed = True
                if backing_primed:
                    bg = backing_feeder.take_block(max(4 * block, int(0.26 * rate)))
                    if bg is not None:
                        if backing_last is None:
                            bg = fade_in(bg, rate)
                        backing_last = np.array(bg[:, -1], dtype=np.float32)
                        sound = sound + bg
                    else:
                        backing_primed = False
                        if backing_last is not None:
                            sound = sound + fade_out_tail(backing_last, int(rate * FADE_OUT_S), (2, block))
                            backing_last = None
            tap = _instrument_tap_block(self, sound, rate, tap, bypass)
            peak_out = max(peak_out, float(np.abs(sound).max()))
            sound = self.tone.mix(sound, rate)
            if gain != 1.0:
                sound = sound * gain
            if _stream_write(out, np.ascontiguousarray(soft_limit(sound).T, dtype=np.float32)):
                xruns += 1
            frames_out += block
            now = time.monotonic()
            if now - last_report >= self.REPORT_EVERY:
                last_report = now
                self._say(gen, event, **self._gain_report(), peak_out=round(peak_out, 5), xruns=xruns,
                          frames_out=frames_out,
                          held=len(self.midi.held), latency_ms=round(float(out.latency) * 1000, 1))
                peak_out = 0.0
    finally:
        if live_buf is not None:
            live_buf.active = False


def _render_live_block(self, data, rate, since, block, queue, align, bypass, resample, epoch):
    tick = time.perf_counter()
    sound = self._through(data, rate, self._midi_for(tick, since, block), bypass)
    since = tick
    dt = time.perf_counter() - tick
    queue.note_render(dt, block)
    if dt > 0.5 * queue.target / rate:  # a block that slow may not be covered by the buffer next time
        queue.grow(int(2 * dt * rate) + block)
    align.feed(None, 0, data)
    # Bypassed, the dry input is heard as it is: Before is that same block.
    before = data if bypass else align.before(sound.shape[1], self._plugin_delay())
    device = resample(sound) if resample else sound
    graph_taps = getattr(self.plugin, 'graph_taps', None)
    if graph_taps is not None:
        graph_taps = tuple(None if x is None else x.copy() for x in graph_taps)
    queue.put(_Chunk(sound, before=before, bypass=bypass, device=device, graph_taps=graph_taps), epoch)
    return since


def _live_run_ended(self, gen):
    with self._lock:
        if gen == self._gen:
            self._mode = None
            self.stream_info = None
            tap_now = self._tap  # read once: close_tap() may run at quit
            if tap_now is not None:
                tap_now.idle()
            emit("live_stopped")


def _stream_write(out, frames) -> bool:
    """Writes `frames` to `out`, restarting once if a blocking driver momentarily timed out (-9987)."""
    try:
        return bool(out.write(frames))
    except Exception as exc:
        if "-9987" in str(exc) or "timed out" in str(exc).lower():
            try:
                out.abort()
            except Exception:  # noqa: BLE001
                pass
            out.start()
            return bool(out.write(frames))
        raise


def _play_live_blocks(self, gen, out, out_rate, rate, block, queue, buffer, tap, np):
    silence = np.zeros((block, 2), dtype=np.float32)  # the device's silence
    self._live_last = None
    gain, xruns, frames_out, peak_out, after_silence = _test_gain(), 0, 0, 0.0, False
    last_report = time.monotonic()
    while True:
        with self._lock:
            if gen != self._gen:
                break
        chunk = queue.get()
        if chunk is None:
            if not after_silence and getattr(self, "_live_last", None) is not None:
                # Starved while sound was playing: decay the last frame to zero, not a cut to silence.
                _stream_write(out, np.ascontiguousarray(fade_out_tail(self._live_last, int(out_rate * FADE_OUT_S),
                                                                      (2, block)).T))
                self._live_last = None
            else:
                _stream_write(out, silence)  # not primed yet, or the browser's audio stopped coming
            after_silence = True
        elif chunk.end:
            break
        else:
            tap, after_silence, peak_out, xruns, frames_out = _play_live_chunk(self, chunk, rate, tap, after_silence, out_rate, peak_out, gain, out, xruns, frames_out, np)
        now = time.monotonic()
        if now - last_report >= self.REPORT_EVERY:
            last_report = now
            stats = buffer.stats(rate, queue.starves)
            ahead = queue.take_stats()
            self._say(gen, "live", **stats, **ahead, **self._gain_report(), frames_out=frames_out,
                      peak_out=round(peak_out, 5),
                      latency_ms=round(ahead["ahead_ms"] + stats["buffer_ms"] + out.latency * 1000, 1),
                      connected=self.live_input.connected, xruns=xruns)
            peak_out = 0.0




def _play_live_chunk(self, chunk, rate, tap, after_silence, out_rate, peak_out, gain, out, xruns, frames_out, np):
    if hasattr(self.plugin, 'graph_consume'):
        self.plugin.graph_consume(chunk.graph_taps, chunk.sound, rate, None)
    if tap is not None:
        try:
            tap.write(chunk.before, chunk.sound, chunk.bypass)
        except Exception:  # noqa: BLE001 - the analysis ring is not worth the playback
            tap = None
    device = chunk.device
    if after_silence and device.shape[1]:  # no click where the sound comes back
        device, after_silence = fade_in(device, out_rate), False
    if device.shape[1]:  # the resampler may hold a block back for a moment
        device = self.tone.mix(device, out_rate)
        peak_out = max(peak_out, float(np.abs(device).max()))
        if gain != 1.0:
            device = device * gain
        device = soft_limit(device)
        self._live_last = np.array(device[:, -1], dtype=np.float32)  # for the fade-out if the queue starves
        if _stream_write(out, np.ascontiguousarray(device.T, dtype=np.float32)):
            xruns += 1
    frames_out += chunk.n
    return tap, after_silence, peak_out, xruns, frames_out


def _instrument_tap_block(self, sound, rate, tap, bypass):
    if hasattr(self.plugin, 'graph_consume'):
        self.plugin.graph_consume(self.plugin.graph_taps, sound, rate, None)
    if tap is not None:
        try:
            tap.write(None, sound, bypass)
        except Exception:  # noqa: BLE001 - the analysis ring is not worth the playback
            tap = None
    return tap


def _live_command(msg, player, audio):
    if msg.get("on", True):
        player.live(audio, msg.get("rate") or msg.get("samplerate") or 48000)
    elif player.stop_live():
        emit("live_stopped")


def _signal_command(msg, player, audio):
    if msg.get('on', True):
        player.signal(msg.get('patch'), audio)
    else:
        with player._lock:
            is_signal = player._mode == 'signal'
        if is_signal:
            player.stop()
            emit('signal_stopped')


def _instantiate_editor_plugin(fmt, path, main_thread, rate, block, opts):
    if fmt == "CLAP":
        from app.hosting.clap import ClapPlugin

        plugin = ClapPlugin(path, main_thread, rate, block, plugin_name=opts["name"] or None,
                            hint=opts["hint"] or None)
    else:
        from app.hosting import waves
        from app.hosting.vst2 import Vst2Plugin

        choose = opts["name"] or None
        if opts["waves"]:
            bundle = opts["waves"]
            choose = lambda names: waves.pick(bundle, names)  # noqa: E731
        plugin = Vst2Plugin(path, main_thread, rate, block, shell_name=choose)
    return plugin


def _signal_tap_block(self, sound, rate, tap_seen, tap, analysis_tap, before, bypass):
    if hasattr(self.plugin, 'graph_consume'):
        self.plugin.graph_consume(self.plugin.graph_taps, sound, rate, None)
    if self._tap is not tap_seen:
        tap_seen = self._tap
        tap = self._tap_start(rate, analysis_tap.SIGNAL, True)
    if tap is not None:
        try:
            tap.write(before, sound, bypass)
        except Exception:
            tap = None  # an analyzer failure must not stop audio
    return tap_seen, tap


def _live_input_block(data, gap_target, now, last_input, queue, buffer, block, rate, silence):
    if data is not None:
        if gap_target is not None and now - last_input >= LIVE_IDLE_S:
            # The page had stopped sending (a navigation): running dry then wasn't the plugin
            # or the page's jitter, so whatever Auto grew for it is undone.
            queue.set_target(gap_target)
        gap_target = None
        last_input = now
    else:
        if gap_target is None:
            gap_target = queue.target  # input stopped coming: the target before this gap
        if now - last_input < LIVE_IDLE_S:
            buffer.wait(block / rate)  # the next block's worth of input, or the next push
            return None, gap_target, last_input
        data = silence
    return data, gap_target, last_input




def _probe_instrument(plugin, np):
    player = Player(plugin, None)
    silence, peak = np.zeros((2, 512), dtype=np.float32), 0.0
    for i in range(30):  # ~0.3 s: a note on, then off
        if i == 0:
            events = [(0, b"\x90\x3c\x64")]
        else:
            events = [(0, b"\x80\x3c\x00")] if i == 15 else []
        peak = max(peak, float(np.abs(player._process(silence, 48000, events)).max()))
    emit("rendered", ok=True, peak=round(peak, 5))


def _start_session_watchers(opts, player, close_editor, plugin, state_dispatcher):
    if not opts.get("graph"):
        threading.Thread(target=_report_midi, args=(player.midi, close_editor), daemon=True).start()
    threading.Thread(target=_commands, args=(plugin, player, close_editor, None, bool(opts.get("graph")), state_dispatcher), daemon=True).start()
    threading.Thread(target=_watch_editor, args=(close_editor, bool(opts.get("graph"))), daemon=True).start()


def _show_capture_shell(plugin, opts):
    done = threading.Event()
    watcher = threading.Thread(target=_watch_editor, args=(done,), daemon=True)
    capture = threading.Thread(target=_auto_capture, args=(opts['capture'], done, bool(opts['capture_screen'])), daemon=True)
    watcher.start(); capture.start()
    try:
        plugin.show_editor(done)
    except Exception as exc:
        emit('error', code='failed', message=f'its editor failed: {exc}')
        _exit_now(1)
    done.set()
    capture.join(timeout=5); watcher.join(timeout=2)
    if capture.is_alive() or watcher.is_alive():
        _exit_now(1)
    if _hold._hook:
        _user32.UnhookWindowsHookEx(_hold._hook)
        _hold._hook = None
    _hold.stop_own_hook()
    _hold.active = False


def _load_capture_shell(module, path, main_thread, opts):
    from app.hosting import deps, waves, win_editor
    from app.hosting.vst3 import CaptureModule, Vst3Plugin
    fresh = module is None
    if fresh:
        _add_dll_dirs(path)
        given, binary = path, deps.vst3_binary(path) or path
        module = CaptureModule(binary)
        main_thread = win_editor.MainThread()
    chosen = waves.pick(opts['waves'], module.names)
    if fresh and chosen is None and opts.get('waves-shells'):
        # Another shell of the version may offer it (the one this process loads is fixed from here on).
        path, binary, chosen = _waves_pick(given, binary, opts, given_names=module.names)
        _add_dll_dirs(path)
        module = CaptureModule(binary)
    if chosen is None:
        raise LoadError('not_licensed', 'the WaveShell does not offer the requested plugin')
    plugin = Vst3Plugin(path, main_thread, 48000, 1024, hint=chosen, capture_module=module)
    fmt = 'VST3'
    return module, main_thread, chosen, plugin, fmt


def _capture_is_steady(recent, signature, elapsed, previous):
    now = time.monotonic()
    recent.append((now, signature))
    while len(recent) > 1 and now - recent[1][0] >= CAPTURE_STEADY_S:
        recent.popleft()  # keep one frame at least CAPTURE_STEADY_S old
    settled = elapsed >= CAPTURE_SETTLE_S
    oldest_at, oldest = recent[0]
    if previous is not None and settled and now - oldest_at >= CAPTURE_STEADY_S:
        # Steady against the last step and across the whole span: a slow fade moves
        # little per step but adds up over CAPTURE_STEADY_S.
        if all(sum(abs(a - b) for a, b in zip(other[0], signature[0])) / len(signature[0]) < 1.5
               and signature[1][1] <= other[1][1] * 1.05 + 0.5 for other in (previous, oldest)):
            return True  # it stopped changing (and isn't still filling in)
    return False


def _capture_blank_frame(blank_since, method, last_good):
    blank_since = blank_since or time.monotonic()
    if (method == "print" and last_good is None
            and time.monotonic() - blank_since > CAPTURE_ONSCREEN_AFTER_S):
        _hold.uncloak_all(bottom=True)  # GPU editors that only draw on screen
        method = "screen"
    return blank_since, method




def _mix_file_input(envelope, at, np, rate, data, along, mix):
    if envelope:  # the Audio tab's fades / Normalize, before the plugin
        times = at + np.arange(data.shape[1], dtype=np.float64) / rate
        data = data * envelope_gain(envelope, times)[None, :]
    if along is not None:
        # The recording (already edited when it was made) joins the file, per the M buttons.
        n = data.shape[1]
        extra = along.read(n)
        if extra is not None and extra.shape[1] < n:
            extra = np.pad(extra, ((0, 0), (0, n - extra.shape[1])))
        data = data * np.float32(mix["source"])
        if extra is not None:
            data = data + extra * np.float32(mix["recording"])
    return data


def _trim_file_selection(until, data, at, rate):
    # A selection played once: cut at its end, then finish.
    keep = int(round((until[1] - at) * rate))
    if keep <= 0:
        data = None
    elif keep < data.shape[1]:
        data = data[:, :keep]
    return data


def _file_render_transport(self, rate, at):
    transport = getattr(self.plugin, "set_transport", None)
    if transport is not None:
        if getattr(self.plugin, "sample_rate", rate) != rate:
            self.plugin._reconfigure(rate)
        transport(position=at)


def _record_file_output(self, gen, rate, at, sound):
    with self._lock:
        if gen == self._gen and self.recorder.want and not hasattr(self.plugin, 'graph_consume'):
            opened = self.recorder.ensure(rate)
            if opened:
                emit("record", **opened)
            self.recorder.write(int(round(at * rate)), sound)


def _file_run_ended(self, gen, render, decoder, along, finished):
    if render is None:  # the render thread never started: the decoders are still ours to close
        if decoder:
            decoder.close()
        if along is not None:
            along.close()
    with self._lock:
        ended = gen == self._gen
        if ended:
            self._mode, self._paused = None, False
            self.stream_info = None
            tap_now = self._tap  # read once: close_tap() may run at quit
            if tap_now is not None:
                tap_now.idle()
            emit("stopped", finished=finished, position_s=round(self.position, 3))
    if ended:
        self.record_off()  # finished (or failed): the recording stops with it
        callback = getattr(self.plugin, 'graph_event', None)
        if callback:
            callback('file_ended', {'finished': finished})


def _join_or_fail(thread, extra_s, raise_error=True):
    """After the first join timed out the old render thread may still be inside plugin(): wait up to ``extra_s``
    more; True when it ended, else raises RuntimeError (or returns False) so no second stream starts on the plugin."""
    if thread.is_alive():
        thread.join(timeout=extra_s)
    if thread.is_alive():
        if raise_error:
            raise RuntimeError("the previous render thread is still inside the plugin: not restarting the stream")
        return False
    return True


def _close_file_output(self, queue, render, adaptive, rate, out):
    with self._lock:
        if self._queue is queue:
            self._queue, self.buffering = None, False
    if queue is not None:
        queue.close()  # the render thread stops at its next step
    stuck = False
    if render is not None:
        render.join(timeout=3)
        stuck = not _join_or_fail(render, 7, raise_error=False)
    if adaptive:  # the next play with this plugin starts with what this one needed
        self._learned_s = max(self._learned_s, queue.target / rate)
    if self.accepts_midi:
        self.midi.listen(False)
    out.close()
    if stuck:
        raise RuntimeError("the previous render thread is still inside the plugin: not restarting the stream")


def _finish_file_output(finished, running, out, until, loop, decoder, self, gen):
    if finished:
        if running:
            out.stop()  # let the last buffered blocks play out
        end = until[1] if until and not loop else decoder.duration
        if end:
            with self._lock:
                if gen == self._gen:
                    self.position = min(end, decoder.duration or end)


def _report_file_position(self, heard, last_report, xruns, peak, queue, rate, out):
    if heard is not None:
        self.position = heard
    now = time.monotonic()
    # Waiting for the buffer (heard is None) or playing again: said at once, so the page's
    # playhead stops while nothing is heard and goes on with the sound (not on a guess).
    changed = self.buffering != (heard is None)
    self.buffering = heard is None
    if changed or now - last_report >= self.REPORT_EVERY:
        last_report = now
        emit("position", position_s=round(self.position, 3), xruns=xruns, peak_out=round(peak, 5),
             rec_dirty=None if hasattr(self.plugin, 'graph_consume') else self.recorder.take_dirty(),
             **self._gain_report(), **queue.take_stats(),
             latency_ms=round((out.latency + queue.target / rate) * 1000, 1),
             buffering=self.buffering)
        peak = 0.0
    return last_report, peak


def _play_file_chunk(self, chunk, rate, tap, after_silence, peak, gain, out, xruns, np):
    sound = chunk.sound
    if hasattr(self.plugin, 'graph_consume'):
        self.plugin.graph_consume(chunk.graph_taps, sound, rate, chunk.at)
    if tap is not None:  # what is heard now (the render thread ran ahead of this)
        try:
            tap.write(chunk.before, sound, chunk.bypass)
        except Exception:  # noqa: BLE001 - the analysis ring is not worth the playback
            tap = None
    if after_silence:  # no click where the sound comes back after a silence
        sound, after_silence = fade_in(sound, rate), False
    sound = self.tone.mix(sound, rate)
    peak = max(peak, float(np.abs(sound).max()))
    if gain != 1.0:
        sound = sound * gain
    if out.write(np.ascontiguousarray(soft_limit(sound).T, dtype=np.float32)):
        xruns += 1  # the device ran dry before this block arrived
    # What's audible lags what's written by the stream's output latency.
    heard = max(chunk.at, chunk.at + chunk.n / rate - out.latency)
    return tap, after_silence, peak, xruns, heard


def _pause_file_output(self, running, out, queue, gen):
    if running:
        out.abort()  # silence now, drop what's buffered
        running = False
        # What was buffered was never heard: the render thread starts again from what was.
        with self._lock:
            heard_at = self.position
        queue.flush(seek_to=heard_at)
    with self._wake:
        if gen == self._gen and self._paused and self._seek_to is None:
            self._wake.wait(timeout=0.5)
    return running


def _monitor_paused_file(self, gen, monitoring, pause_ack, running, out, queue, block, rate, tap, gain, np):
    if not monitoring:
        pause_ack.clear()
        if running:
            out.abort()
            running = False
        with self._lock:
            heard_at = self.position
        queue.flush(seek_to=heard_at)
        monitoring = True
    # Let the file render thread finish its current block before
    # using the same graph for live notes and effect tails.
    if not pause_ack.wait(.1):
        return monitoring, running, tap
    with self._lock:
        if gen != self._gen or not self._paused:
            return monitoring, running, tap
        held_at, bypass = self.position, self.bypass
    self.plugin.set_transport(position=held_at)
    source_silence = np.zeros((2, block), dtype=np.float32)
    sound = self._through(source_silence, rate, (), bypass)
    consume = getattr(self.plugin, 'graph_consume_monitor', None)
    if consume is not None:
        consume(self.plugin.graph_taps, sound, rate)
    else:
        self.plugin.graph_consume(self.plugin.graph_taps, sound, rate, None)
    if tap is not None:
        try:
            tap.write(source_silence, sound, bypass)
        except Exception:
            tap = None
    sound = self.tone.mix(sound, rate)
    if gain != 1.0:
        sound = sound * gain
    if not running:
        out.start()
        running = True
    out.write(np.ascontiguousarray(soft_limit(sound).T, dtype=np.float32))
    return monitoring, running, tap


def _open_mix_decoder(self, rate, start_s, along):
    if self.mix:
        try:
            along = _open_decoder(self.mix["path"], rate)
            if start_s > 0:
                along.seek(start_s)
        except Exception:  # noqa: BLE001 - unreadable: the file alone plays
            along = None
            with self._lock:
                self.mix = None
    return along




def _check_capture_shell(opts, shell, key):
    if not opts.get('waves') or not opts.get('capture') or opts.get('format') != 'VST3' or (shell and shell != key):
        emit('error', code='format', message='A capture server accepts only one VST3 WaveShell.')
        _exit_now(1)


def _capture_window_status(hwnd, elapsed):
    others = _visible_windows(exclude=hwnd)
    if others:
        emit("error", code="dialog", message=f"it opened a window that needs an answer (“{others[0]}”)")
        return "stop"
    if not hwnd:
        if elapsed > CAPTURE_WAIT_S:
            emit("error", code="no_editor", message="its editor window never appeared")
            return "stop"
        return "wait"


def _process_file_input(self, data, rate, tick, since, n, bypass):
    sent = self.gains.pre(data)
    skip = bypass and self.no_output  # an analyzer bypassed: no longer fed (heard dry anyway)
    wet = None if skip else self._process(sent, rate, self._midi_for(tick, since, n))
    delay = 0 if skip else self._plugin_delay()
    return sent, skip, wet, delay


@dataclass
class _FileInputSettings:
    envelope: object
    mix: object
    dry: bool
    bypass: bool
    loop: object


@dataclass
class _FileInputContext:
    rate: int
    block: int
    queue: object
    np: object
    emit_out: object
    go_to: object
    finish: object


def _loop_file_input(data, at, settings, context, decoder, state):
    loop, dry, bypass = settings.loop, settings.dry, settings.bypass
    rate, queue, finish = context.rate, context.queue, context.finish
    epoch, along = state['epoch'], state['along']
    base, written, ended = state['base'], state['written'], state['ended']
    # Looping the selection: cut the block at its end, then go back to its start
    # (at the file's end too, unless nothing was played since the last jump).
    start, end = loop
    if data is not None and at < end:
        keep = int(round((end - at) * rate))
        if keep < data.shape[1]:
            data = data[:, :max(keep, 0)]
    if data is None or at >= end or not data.shape[1]:
        if data is None and at <= start + 0.01:
            if dry:
                queue.put(_Chunk(end=True), epoch)
            else:
                finish(bypass)
            ended = True
            return data, base, written, ended, True
        # The plugin goes on hearing the file (from the loop's start): what it hands back
        # wraps in step (emit_out), so no new stretch begins here.
        decoder.seek(start)
        if along is not None:
            along.seek(start)
        base, written = start, 0
        return data, base, written, ended, True
    return data, base, written, ended, False


def _wait_file_pause(self, pause_ack):
    if self._paused:
        if pause_ack is not None:
            pause_ack.set()
        self._wake.wait(timeout=.1)
        return True
    if pause_ack is not None:
        pause_ack.clear()
    return False


def _finish_graph_tail(self, queue, epoch, tail, remainder, gen, block, rate, np):
    def queue_tail(taps, count):
        if count and taps is not None:
            sliced = tuple(None if x is None else x[:, :count].copy() for x in taps)
            queue.put(_Chunk(graph_taps=sliced, graph_tail=True), epoch)
    if tail and remainder is not None:
        size = next((x.shape[1] for x in remainder if x is not None), 0)
        used = min(tail, size)
        queue_tail(remainder, used)
        tail -= used
    while tail > 0 and not queue.closed and gen == self._gen:
        n = min(block, tail)
        self._process(np.zeros((2, n), dtype=np.float32), rate)
        queue_tail(getattr(self.plugin, 'graph_taps', None), n)
        tail -= n
    queue.put(_Chunk(end=True), epoch)


def _emit_file_output(self, gen, rate, align, n_out, delay, feed, expect, wet, bypass, loop, queue, epoch):
    last_out_end = 0
    eps = 3.0 / rate
    for seg in align.match(n_out, delay):
        if seg.at is None or seg.epoch != feed:
            continue
        at, k = seg.at, seg.o1 - seg.o0
        resume = _file_output_resume(expect, at, eps, loop)
        if resume is not None:
            return expect, last_out_end, resume
        cut = _queue_file_segment(self, gen, rate, at, k, loop, seg, wet, bypass, queue, epoch, eps)
        last_out_end = max(last_out_end, seg.o0 + cut)
        expect = at + cut / rate
        if cut < k:
            return expect, last_out_end, loop[0]
    return expect, last_out_end, None


def _play_file_blocks(self, gen, out, rate, block, queue, graph_monitor, pause_ack, running, tap, np, finished):
    silence = np.zeros((block, 2), dtype=np.float32)
    gain, xruns, peak, after_silence = _test_gain(), 0, 0.0, False
    loop = until = None
    monitoring = False
    last_report = time.monotonic()
    while True:
        with self._lock:
            if gen != self._gen:
                break
            seek_to, self._seek_to = self._seek_to, None
            paused, loop, until = self._paused, self.loop, self.until
        if seek_to is not None:
            queue.flush(seek_to=seek_to)
        if paused:
            monitoring, running, tap = _pause_file_block(graph_monitor, self, gen, monitoring, pause_ack, running, out, queue, block, rate, tap, gain, np)
            continue
        monitoring, running, ready = _resume_file_output(monitoring, running, out, queue)
        if not ready:
            continue
        chunk = queue.get()
        action, tap, after_silence, peak, xruns, heard, finished = _consume_file_chunk(self, chunk, out, silence, after_silence, queue, rate, tap, peak, gain, xruns, np, finished)
        if action == "end":
            break
        if action == "tail":
            continue
        with self._lock:
            if gen != self._gen:
                break
            last_report, peak = _report_file_position(self, heard, last_report, xruns, peak, queue, rate, out)
    return finished, running, until, loop




def _render_file_blocks(self, gen, queue, decoder, rate, block, pause_ack, state, go_to, finish, emit_out, np):
    context = _FileInputContext(rate, block, queue, np, emit_out, go_to, finish)
    while gen == self._gen and not queue.closed:
        state['epoch'], seek = queue.take_seek()
        if seek is not None:  # a seek (or a pause): render from there
            go_to(seek)
            state['expect'] = None
        with self._lock:
            if _wait_file_pause(self, pause_ack):
                continue
        if state['ended']:  # the end is queued: nothing more to render until a seek or the stop
            queue.wait_flush(state['epoch'], 0.1)
            continue
        if not queue.wait_room(0.1):  # the buffer is full: the device has the rest
            continue
        with self._lock:
            if gen != self._gen:
                break
            bypass, envelope, loop = self.bypass, self.envelope, self.loop
            dry, until, mix = self.dry, self.until, self.mix
        settings = _FileInputSettings(envelope, mix, dry, bypass, loop)
        data, at = _read_file_render_input(self, state, settings, context, decoder, until)
        if data is None:
            continue
        _render_file_input(self, data, at, state, settings, context)




def _render_file_input(self, data, at, state, settings, context):
    envelope, mix, dry = settings.envelope, settings.mix, settings.dry
    bypass, loop = settings.bypass, settings.loop
    rate, block, queue = context.rate, context.block, context.queue
    np, emit_out, go_to = context.np, context.emit_out, context.go_to
    data = _mix_file_input(envelope, at, np, rate, data, state['along'], mix)
    n = data.shape[1]
    tick = time.perf_counter()
    resume = None
    if dry:
        sound = np.asarray(data, dtype=np.float32)  # the recording, as it was recorded
        queue.put(_Chunk(sound, before=sound, at=at, bypass=bypass), state['epoch'])
    else:
        # Bypass plays the dry signal but still runs the plugin, so its
        # state (envelopes, tails) stays warm for switching back.
        sent, skip, wet, state['delay'] = _process_file_input(self, data, rate, tick, state['since'], n, bypass)
        state['align'].feed(at, state['feed'], data, sent)
        resume = emit_out(wet, n if skip else wet.shape[1], bypass, loop)
    state['since'] = tick
    dt = time.perf_counter() - tick
    queue.note_render(dt, n)
    if dt > 0.5 * queue.target / rate:  # a block that slow may not be covered by the buffer next time
        queue.grow(int(2 * dt * rate) + block)
    state['written'] += n
    if resume is not None:  # it rendered on for a loop that has changed since: go where it goes now
        go_to(resume)


def _read_file_render_input(self, state, settings, context, decoder, until):
    mix, loop, dry, bypass = settings.mix, settings.loop, settings.dry, settings.bypass
    block, rate, queue, finish = context.block, context.rate, context.queue, context.finish
    if state['along'] is not None and mix is None:
        state['along'].close()  # dropped (recording again overwrites it)
        state['along'] = None
    data = decoder.read(block)
    at = state['base'] + state['written'] / rate  # the file time of this block's first frame
    _file_render_transport(self, rate, at)
    if loop:
        data, state['base'], state['written'], state['ended'], skip_block = _loop_file_input(data, at, settings, context, decoder, state)
        if skip_block:
            return None, at
    elif until and data is not None:
        data = _trim_file_selection(until, data, at, rate)
    if data is None:
        if dry:
            queue.put(_Chunk(end=True), state['epoch'])
        else:
            finish(bypass)
        state['ended'] = True
        return None, at
    return data, at


def _consume_file_chunk(self, chunk, out, silence, after_silence, queue, rate, tap, peak, gain, xruns, np, finished):
    heard = None
    if chunk is None:
        out.write(silence)  # priming, or the plugin fell behind: nothing to play yet
        after_silence = True
    elif chunk.end:
        finished = not queue.failed
        return "end", tap, after_silence, peak, xruns, heard, finished
    elif chunk.graph_tail:
        self.plugin.graph_consume_tail(chunk.graph_taps, rate)
        return "tail", tap, after_silence, peak, xruns, heard, finished
    else:
        tap, after_silence, peak, xruns, heard = _play_file_chunk(self, chunk, rate, tap, after_silence, peak, gain, out, xruns, np)
    return "audio", tap, after_silence, peak, xruns, heard, finished


def _resume_file_output(monitoring, running, out, queue):
    if monitoring:
        # Drop any paused-monitor audio still in the device before
        # refilling from the unchanged file playhead.
        if running:
            out.abort()
            running = False
        monitoring = False
    if not running:
        # Pausing also pauses rendering. Refill before restarting
        # the device, so resume begins at the held frame.
        if not queue.wait_ready(.1):
            return monitoring, running, False
        out.start()
        running = True
    return monitoring, running, True


def _queue_file_segment(self, gen, rate, at, k, loop, seg, wet, bypass, queue, epoch, eps):
    cut = int(round((loop[1] - at) * rate)) if loop and at + k / rate > loop[1] + eps else k
    sent = seg.sent[:, :cut]
    sound = self.gains.post(sent if bypass else wet[:, seg.o0:seg.o0 + cut], sent, rate,
                            balance=not bypass)
    _record_file_output(self, gen, rate, at, sound)
    graph_taps = getattr(self.plugin, 'graph_taps', None)
    if graph_taps is not None:
        graph_taps = tuple(None if x is None else x[:, seg.o0:seg.o0 + cut].copy() for x in graph_taps)
    queue.put(_Chunk(sound, before=seg.data[:, :cut], at=at, bypass=bypass, graph_taps=graph_taps), epoch)
    return cut


def _file_output_resume(expect, at, eps, loop):
    if expect is not None and abs(at - expect) > eps:
        wrap = loop and abs(expect - loop[1]) < 0.002 and abs(at - loop[0]) < 0.002
        if not wrap:
            return loop[0] if loop and expect >= loop[1] - eps else expect
    if loop and at >= loop[1] - eps:
        return loop[0]
    return None


def _report_capture_loaded(main_thread, plugin, fmt, chosen, started, anchor):
    if main_thread is not None:
        _editor.owner = plugin
    emit('loaded', name=getattr(plugin, 'name', ''), format=fmt, plugin_name=chosen,
         is_instrument=bool(getattr(plugin, 'is_instrument', False)), accepts_midi=False,
         load_s=round(time.monotonic()-started, 2), shell_reused=anchor is not None)


def _capture_editor_frame(screen, method, hwnd):
    if screen and method == "print":
        _hold.uncloak_all(bottom=True)
        method = "screen"
    width, height = _client_size(hwnd)
    if width <= 0 or height <= 0:
        return None, None, False, method, False
    image = _print_window(hwnd, width, height)
    signature = _picture_signature(image) if image is not None else None
    drew = signature is not None and signature[1][0] > 24 and signature[1][1] > 4
    return image, signature, drew, method, True


def _drain_file_latency(self, gen, queue, state, block, rate, np, emit_out, bypass):
    remainder = None
    for _ in range(int(state['delay'] / block) + 8):
        if state['align'].pending(state['delay']) <= 0 or queue.closed or gen != self._gen:
            break
        silent = np.zeros((2, block), dtype=np.float32)
        sent = self.gains.pre(silent)
        wet = self._process(sent, rate)
        state['delay'] = self._plugin_delay()
        state['align'].feed(None, state['feed'], silent, sent)
        if emit_out(wet, wet.shape[1], bypass, None) is not None:
            break
        taps = getattr(self.plugin, 'graph_taps', None)
        remainder = None
        if taps is not None and state['last_out_end'] < wet.shape[1]:
            remainder = tuple(None if x is None else x[:, state['last_out_end']:].copy() for x in taps)
    return remainder




def _pause_file_block(graph_monitor, self, gen, monitoring, pause_ack, running, out, queue, block, rate, tap, gain, np):
    if graph_monitor:
        monitoring, running, tap = _monitor_paused_file(self, gen, monitoring, pause_ack, running, out, queue, block, rate, tap, gain, np)
        return monitoring, running, tap
    running = _pause_file_output(self, running, out, queue, gen)
    return monitoring, running, tap


def _poll_capture_editor(elapsed, screen, method):
    hwnd = _editor.find()
    window_status = _capture_window_status(hwnd, elapsed)
    if window_status == "stop":
        return "stop", None, None, False, method
    if window_status == "wait":
        return "wait", None, None, False, method
    image, signature, drew, method, sized = _capture_editor_frame(screen, method, hwnd)
    if not sized:
        return "wait", None, None, False, method
    return "frame", image, signature, drew, method




def _wait_capture_frame(done, start, screen, previous, last_good, tries, method, blank_since, recent):
    while not done.wait(CAPTURE_POLL_S):
        elapsed = time.monotonic() - start
        window_status, image, signature, drew, method = _poll_capture_editor(elapsed, screen, method)
        if window_status == "stop":
            return False, last_good, tries, method
        if window_status == "wait":
            continue
        tries += 1
        if not drew:
            blank_since, method = _capture_blank_frame(blank_since, method, last_good)
            if elapsed > CAPTURE_WAIT_S:
                break
            continue
        blank_since = None
        last_good = image
        if _capture_is_steady(recent, signature, elapsed, previous):
            break
        previous = signature
        if elapsed > CAPTURE_WAIT_S:
            break  # still moving (meters, animations): the latest frame will do
    else:
        return False, last_good, tries, method  # stopped from outside
    return True, last_good, tries, method


if __name__ == "__main__":
    # Native helpers import app.host_worker after stdout is redirected; share this module so
    # their capture events use the worker's private JSON pipe, not the stderr duplicate.
    _worker_module = sys.modules[__name__]
    sys.modules["app.host_worker"] = _worker_module
    setattr(sys.modules["app"], "host_worker", _worker_module)
    sys.exit(main(*sys.argv[1:]))
