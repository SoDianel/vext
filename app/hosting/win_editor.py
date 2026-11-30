"""Win32 plumbing for the plugin formats VEXT hosts itself (VST2, CLAP; see
app/hosting/vst2.py and app/hosting/clap.py): a main-thread dispatcher and the
editor window the plugin's GUI is embedded in.

Only used inside the host worker process (app/host_worker.py), on the thread
that loaded the plugin: that thread is the plugin's "main thread" (GUI and
setup calls), and runs the Windows message loop while the editor is open.

The editor window is an ordinary top-level window of the worker process, as
for every format, so the desktop shell adopts it the same way
(plugin_frame.rs: owner set to the frame, caption stripped, moved/hidden from
outside). The window is ours, so hiding it never closes the plugin.
"""

import collections
import ctypes
import os
import sys
import threading
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON), ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HICON)]


user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                   wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.IsWindow.argtypes = [wintypes.HWND]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
user32.SetTimer.restype = ctypes.c_size_t
user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
user32.AdjustWindowRectEx.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = wintypes.LONG
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                wintypes.UINT]
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.IsChild.argtypes = [wintypes.HWND, wintypes.HWND]
user32.IsChild.restype = wintypes.BOOL
user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
user32.LoadCursorW.restype = wintypes.HANDLE
user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
try:
    user32.GetDpiForWindow.argtypes = [wintypes.HWND]
    user32.GetDpiForWindow.restype = wintypes.UINT
    user32.AdjustWindowRectExForDpi.argtypes = [
        ctypes.POINTER(wintypes.RECT), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD, wintypes.UINT,
    ]
    user32.AdjustWindowRectExForDpi.restype = wintypes.BOOL
except AttributeError:  # before Windows 10 1607
    pass
user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.IsWindowVisible.argtypes = [wintypes.HWND]
SW_HIDE, SW_SHOWNA, GW_CHILD, GW_HWNDNEXT = 0, 8, 5, 2

WM_DESTROY, WM_SIZE, WM_CLOSE, WM_TIMER = 0x0002, 0x0005, 0x0010, 0x0113
WM_ACTIVATE, WM_SETFOCUS, WM_KILLFOCUS, WM_DPICHANGED = 0x0006, 0x0007, 0x0008, 0x02E0
WA_INACTIVE = 0
WM_APP = 0x8000
WM_RUN = WM_APP + 1  # the dispatcher's "run the queued calls"
WS_OVERLAPPED, WS_CAPTION, WS_SYSMENU, WS_THICKFRAME = 0x0, 0x00C00000, 0x00080000, 0x00040000
WS_MINIMIZEBOX, WS_MAXIMIZEBOX, WS_CLIPCHILDREN = 0x00020000, 0x00010000, 0x02000000
GWL_STYLE, GWL_EXSTYLE = -16, -20
WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = 0x80, 0x40000
SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE = 0x0002, 0x0004, 0x0010
CW_USEDEFAULT = -0x80000000
OFFSCREEN_POS = -32000
WS_VISIBLE = 0x10000000
HWND_MESSAGE = wintypes.HWND(-3)
SW_SHOW = 5
IDC_ARROW = 32512
COLOR_BTNFACE = 15
SIZE_MINIMIZED = 2
_default_hidden = False
# Cloak a hidden editor window as soon as it exists (before the plugin attaches). Off for plugins whose GUI is a
# Chromium/DirectComposition web view (Waves, e.g. Sync Vx): attached to a cloaked window it never presents and
# stays black; the hold then cloaks it when it is first shown instead (after the attach), which is harmless.
_default_precloak = True


def _precloak_enabled() -> bool:
    override = os.environ.get("VEXT_DEV_PRECLOAK")  # dev switch (tools/dev/editor_probe.py) only
    if override in ("0", "1"):
        return override == "1"
    return _default_precloak

IDLE_TIMER = 1  # the editor's idle tick (VST2 effEditIdle; also checks for close)
IDLE_MS = 20
PLUGIN_TIMER_BASE = 0x1000  # CLAP timer-support ids are offset by this


def _log(msg: str) -> None:
    try:
        sys.stderr.write(f"[win_editor] {msg}\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass


def restart_child_presenters(hwnd) -> int:
    """Hide and re-show (no activation) every visible direct child of an editor window, asynchronously.
    A JUCE 8 Direct2D editor attached while its window was not composed by DWM (VEXT's cloaked hold) presents its
    first frames into a swap chain whose frame-latency waitable then never signals again: the editor stays frozen
    after the reveal. The hide/show makes DWM release it and JUCE's paint loop resumes. Harmless for other plugins.
    Returns the number of children kicked."""
    count = 0
    child = user32.GetWindow(hwnd, GW_CHILD)
    while child:
        if user32.IsWindowVisible(child):
            user32.ShowWindowAsync(child, SW_HIDE)
            user32.ShowWindowAsync(child, SW_SHOWNA)
            count += 1
        child = user32.GetWindow(child, GW_HWNDNEXT)
    return count


_classes: dict[str, WNDPROC] = {}


def _register(name: str, proc) -> None:
    if name in _classes:
        return
    wndproc = WNDPROC(proc)
    wc = WNDCLASSEXW(cbSize=ctypes.sizeof(WNDCLASSEXW), lpfnWndProc=wndproc,
                     hInstance=kernel32.GetModuleHandleW(None), lpszClassName=name,
                     hCursor=user32.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW)),
                     hbrBackground=wintypes.HBRUSH(COLOR_BTNFACE + 1))
    if not user32.RegisterClassExW(ctypes.byref(wc)):
        raise OSError(f"RegisterClassExW failed ({ctypes.get_last_error()})")
    _classes[name] = wndproc  # kept alive for the life of the process


class MainThread:
    """Runs calls on the thread that created it (the plugin's main thread), from
    any thread: they are queued and a message wakes that thread's message loop.
    Calls made while the main thread is busy (loading) run once it pumps
    messages. Also owns timers: `add_timer(ms, fn)`."""

    _CLASS = "VEXTHostDispatcher"

    def __init__(self):
        self.thread_id = kernel32.GetCurrentThreadId()
        self._queue: collections.deque = collections.deque()
        self._lock = threading.Lock()
        self._timers: dict[int, object] = {}
        self._handlers = {}  # window procedures of the editor windows, by hwnd
        _register(self._CLASS, self._proc)
        self.hwnd = user32.CreateWindowExW(0, self._CLASS, "VEXT host", 0, 0, 0, 0, 0, HWND_MESSAGE, None,
                                           kernel32.GetModuleHandleW(None), None)
        if not self.hwnd:
            raise OSError(f"couldn't create the host's message window ({ctypes.get_last_error()})")

    def is_main(self) -> bool:
        return kernel32.GetCurrentThreadId() == self.thread_id

    def post(self, fn) -> None:
        """Runs `fn()` on the main thread soon (never inline)."""
        with self._lock:
            self._queue.append(fn)
        user32.PostMessageW(self.hwnd, WM_RUN, 0, 0)

    def call(self, fn, timeout: float = 10.0):
        """Runs `fn()` on the main thread and returns its result (inline when
        already there). Raises what it raised, or TimeoutError."""
        if self.is_main():
            return fn()
        done, box = threading.Event(), {}

        def run():
            try:
                box["value"] = fn()
            except BaseException as e:  # noqa: BLE001 - handed to the caller
                box["error"] = e
            finally:
                done.set()

        self.post(run)
        if not done.wait(timeout):
            raise TimeoutError("the plugin's main thread didn't answer")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def run_pending(self) -> None:
        while True:
            with self._lock:
                if not self._queue:
                    return
                fn = self._queue.popleft()
            try:
                fn()
            except Exception as e:  # noqa: BLE001 - one failing call must not stop the others
                _log(f"main-thread call failed: {e!r}")

    def add_timer(self, timer_id: int, period_ms: int, fn) -> bool:
        """Calls `fn()` every `period_ms` on the main thread (main thread only)."""
        self._timers[timer_id] = fn
        return bool(user32.SetTimer(self.hwnd, PLUGIN_TIMER_BASE + timer_id, max(1, int(period_ms)), None))

    def remove_timer(self, timer_id: int) -> bool:
        self._timers.pop(timer_id, None)
        return bool(user32.KillTimer(self.hwnd, PLUGIN_TIMER_BASE + timer_id))

    def _proc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_RUN:
                self.run_pending()
                return 0
            if msg == WM_TIMER and wparam >= PLUGIN_TIMER_BASE:
                fn = self._timers.get(wparam - PLUGIN_TIMER_BASE)
                if fn:
                    fn()
                return 0
        except Exception as e:  # noqa: BLE001 - never let an exception unwind into Windows
            _log(f"dispatcher message {msg:#x} failed: {e!r}")
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def pump(self, keep_going) -> None:
        """Runs the message loop while `keep_going()` is true. An idle timer on
        the message window wakes the loop at least every IDLE_MS, so a stop
        requested from another thread is noticed quickly."""
        tick = user32.SetTimer(self.hwnd, IDLE_TIMER, IDLE_MS, None)
        msg = wintypes.MSG()
        try:
            while keep_going():
                got = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if got == 0 or got == -1:  # WM_QUIT, or an error
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
                self.run_pending()
        finally:
            if tick:
                user32.KillTimer(self.hwnd, IDLE_TIMER)


class EditorWindow:
    """The top-level window a plugin GUI is embedded in, sized by its client
    area. `on_resized(w, h)` (resizable plugins only) is called when someone
    else (the user, the desktop shell's full screen) changed the size; it
    returns the size the plugin accepted, and the window snaps to it.
    `on_idle()` runs every IDLE_MS while the window exists. `on_dpi(scale)` runs when the window moves to a
    monitor with another DPI, `on_focus(has_focus)` when the window gains or loses the keyboard focus."""

    _CLASS = "VEXTPluginEditor"

    def __init__(self, title: str, width: int, height: int, resizable: bool, on_resized=None, on_idle=None,
                 on_close=None, on_dpi=None, on_focus=None, hidden: bool | None = None):
        _register(self._CLASS, EditorWindow._proc_entry)
        self.on_resized, self.on_idle, self.on_close = on_resized, on_idle, on_close
        self.on_dpi, self.on_focus = on_dpi, on_focus
        self.closed = False
        self._setting_size = False
        self.hidden = _default_hidden if hidden is None else bool(hidden)
        self.style = WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX | WS_CLIPCHILDREN
        if resizable:
            self.style |= WS_THICKFRAME | WS_MAXIMIZEBOX
        self.style &= ~WS_VISIBLE
        w, h = self._outer(width, height)
        x = y = OFFSCREEN_POS if self.hidden else CW_USEDEFAULT
        self.hwnd = user32.CreateWindowExW(0, self._CLASS, title or "Plugin", self.style, x, y, w, h, None,
                                           None, kernel32.GetModuleHandleW(None), None)
        if not self.hwnd:
            raise OSError(f"couldn't create the editor window ({ctypes.get_last_error()})")
        if self.hidden:
            if hasattr(user32, "GetWindowLongW") and hasattr(user32, "SetWindowLongW"):
                ex = user32.GetWindowLongW(self.hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
                user32.SetWindowLongW(self.hwnd, GWL_EXSTYLE, (ex | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW)
            if _precloak_enabled():
                self._precloak()
        _windows[int(self.hwnd)] = self
        user32.SetTimer(self.hwnd, IDLE_TIMER, IDLE_MS, None)

    def _precloak(self) -> None:
        try:
            dwm = ctypes.WinDLL("dwmapi")
            val = wintypes.BOOL(True)
            dwm.DwmSetWindowAttribute(wintypes.HWND(self.hwnd), wintypes.DWORD(13), ctypes.byref(val),
                                      wintypes.DWORD(ctypes.sizeof(val)))
        except Exception:  # noqa: BLE001 - best-effort pre-cloak before plugin attachment
            pass

    def _outer(self, width: int, height: int) -> tuple[int, int]:
        rect = wintypes.RECT(0, 0, int(width), int(height))
        user32.AdjustWindowRectEx(ctypes.byref(rect), self.style, False, 0)
        return rect.right - rect.left, rect.bottom - rect.top

    def dpi_scale(self) -> float:
        try:
            return (user32.GetDpiForWindow(self.hwnd) or 96) / 96.0
        except AttributeError:
            return 1.0

    def client_size(self) -> tuple[int, int]:
        rect = wintypes.RECT()
        user32.GetClientRect(self.hwnd, ctypes.byref(rect))
        return rect.right - rect.left, rect.bottom - rect.top

    def _adjust_rect(self, rect: wintypes.RECT, style: int, ex_style: int) -> None:
        try:
            dpi = user32.GetDpiForWindow(self.hwnd)
            if dpi and user32.AdjustWindowRectExForDpi(ctypes.byref(rect), style, False, ex_style, dpi) != 0:
                return
        except AttributeError:
            pass
        user32.AdjustWindowRectEx(ctypes.byref(rect), style, False, ex_style)

    def set_client_size(self, width: int, height: int) -> None:
        """Resizes the window so its client area is width x height. The style is
        read back: the desktop shell changes it (no min/max boxes) once it adopted it."""
        if self.closed or width <= 0 or height <= 0:
            return
        style = user32.GetWindowLongW(self.hwnd, GWL_STYLE) & 0xFFFFFFFF
        ex_style = user32.GetWindowLongW(self.hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
        rect = wintypes.RECT(0, 0, int(width), int(height))
        self._adjust_rect(rect, style, ex_style)
        self._setting_size = True
        try:
            user32.SetWindowPos(self.hwnd, None, 0, 0, rect.right - rect.left, rect.bottom - rect.top,
                                SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE)
        finally:
            self._setting_size = False

    def show(self) -> None:
        user32.ShowWindow(self.hwnd, SW_SHOW)

    def destroy(self) -> None:
        if not self.closed and user32.IsWindow(self.hwnd):
            user32.DestroyWindow(self.hwnd)
        self.closed = True

    @staticmethod
    def _proc_entry(hwnd, msg, wparam, lparam):
        window = _windows.get(int(hwnd or 0))
        if window is None:
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        try:
            return window._proc(hwnd, msg, wparam, lparam)
        except Exception as e:  # noqa: BLE001 - never let an exception unwind into Windows
            _log(f"editor message {msg:#x} failed: {e!r}")
            return 0

    def _notify_client_resize(self, lparam: int) -> None:
        width, height = lparam & 0xFFFF, (lparam >> 16) & 0xFFFF
        if width and height:
            accepted = self.on_resized(width, height)
            if accepted and tuple(accepted) != (width, height):
                self.set_client_size(*accepted)

    def _notice(self, msg: int, wparam: int = 0) -> None:
        """DPI and focus changes are passed on; the message still reaches DefWindowProc."""
        if msg == WM_DPICHANGED and getattr(self, "on_dpi", None):
            self.on_dpi(self.dpi_scale())
        elif getattr(self, "on_focus", None):
            self._notice_focus(msg, wparam)

    def _notice_focus(self, msg: int, wparam: int) -> None:
        if msg == WM_ACTIVATE:
            self.on_focus((wparam & 0xFFFF) != WA_INACTIVE)
        elif msg == WM_SETFOCUS:
            self.on_focus(True)
        elif msg == WM_KILLFOCUS:
            hwnd = getattr(self, "hwnd", None)
            if wparam and hwnd and user32.IsChild(hwnd, wparam):
                return
            self.on_focus(False)

    def _proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_TIMER and wparam == IDLE_TIMER:
            if self.on_idle:
                self.on_idle()
            return 0
        if msg == WM_SIZE and wparam != SIZE_MINIMIZED and not self._setting_size and self.on_resized:
            self._notify_client_resize(lparam)
            return 0
        self._notice(msg, wparam)
        if msg == WM_CLOSE:
            # The user closed it (its own caption, before the shell adopted it):
            # the plugin's GUI goes first, then the window (see on_close).
            if self.on_close:
                self.on_close()
            else:
                self.destroy()
            return 0
        if msg == WM_DESTROY:
            self.closed = True
            user32.KillTimer(hwnd, IDLE_TIMER)
            _windows.pop(int(hwnd), None)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


_windows: dict[int, EditorWindow] = {}


# ---------- render diagnostics (log only; see diagnose_editor) ----------
# Private library objects for the diagnostic, so none of its argtypes touch the rest of the module.

gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)
kernel32.GetCurrentProcess.restype = wintypes.HANDLE

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
user32.GetParent.argtypes = [wintypes.HWND]
user32.GetParent.restype = wintypes.HWND
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.IsWindowEnabled.argtypes = [wintypes.HWND]
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


class _BitmapInfo(ctypes.Structure):
    _fields_ = [("bmiHeader", _BitmapInfoHeader)]  # 32 bpp needs no colour table


gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.POINTER(_BitmapInfo), wintypes.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
gdi32.CreateDIBSection.restype = wintypes.HANDLE
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
gdi32.SelectObject.restype = wintypes.HANDLE
gdi32.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
gdi32.BitBlt.restype = wintypes.BOOL
gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
gdi32.DeleteDC.argtypes = [wintypes.HDC]
dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                         wintypes.DWORD]
psapi.EnumProcessModules.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.HMODULE), wintypes.DWORD,
                                     ctypes.POINTER(wintypes.DWORD)]
psapi.GetModuleBaseNameW.argtypes = [wintypes.HANDLE, wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]

DWMWA_CLOAKED = 14
WS_CHILD = 0x40000000
WS_EX_NOREDIRECTIONBITMAP, WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x00200000, 0x00080000, 0x00000020
PW_RENDERFULLCONTENT, SRCCOPY, DIB_RGB_COLORS, BI_RGB = 2, 0x00CC0020, 0, 0
DIAG_MAX_WINDOWS = 40  # window lines per pass
DIAG_MAX_EDGE = 2000  # the pixel probe covers at most this many pixels per side
DIAG_MAX_MODULES = 1024
DIAG_BLACK_CHANNEL = 8  # a pixel counts as non-black when any channel is above this
DIAG_BLACK_PCT = 0.5  # "~0%" for the verdict
DIAG_CONTENT_PCT = 2.0  # PrintWindow content above this means the plugin paints
DIAG_MODULE_TOKENS = ("d3d11", "d3d12", "dxgi", "d2d1", "dcomp", "opengl32", "vulkan-1", "libegl", "libglesv2",
                      "qt5", "qt6", "cef", "webview2", "embeddedbrowserwebview", "chrome_elf", "skia", "juce")


def diagnose_editor(hwnd) -> list[str]:
    """Render diagnostics for the editor window, as '[editor] ...' log lines. Never raises: each part
    (window tree, loaded render modules, pixel probes) fails on its own and says so in its line.
    Log only: it reads the window state and pixels, and changes nothing."""
    root = int(hwnd or 0)
    if not root:
        return ["[editor] diag: no editor window"]
    try:
        if not user32.IsWindow(root):
            return ["[editor] diag: editor window is gone"]
    except Exception as exc:  # noqa: BLE001
        return [f"[editor] diag: window check failed: {exc!r}"]
    lines: list[str] = []
    visible_children: int | None = None
    web_surface = False
    try:
        tree, visible_children = _tree_lines(root)
        lines += tree
        web_surface = any(_is_web_surface_line(line) for line in tree)
    except Exception as exc:  # noqa: BLE001
        lines.append(f"[editor] diag window tree failed: {exc!r}")
    try:
        lines.append(_modules_line())
    except Exception as exc:  # noqa: BLE001
        lines.append(f"[editor] diag modules failed: {exc!r}")
    pw = bb = None
    try:
        pixel, pw, bb = _pixel_line(root)
        lines.append(pixel)
    except Exception as exc:  # noqa: BLE001
        lines.append(f"[editor] diag pixels failed: {exc!r}")
    lines.append(f"[editor] diag verdict: {_verdict(visible_children, pw, bb, web_surface)}")
    return lines


def _tree_lines(root: int) -> tuple[list[str], int]:
    """Lines for the editor and its descendants (capped), and the count of visible child windows."""
    found: list[int] = []

    @WNDENUMPROC
    def collect(hwnd, _lparam):
        found.append(int(hwnd or 0))
        return True

    user32.EnumChildWindows(root, collect, 0)
    found = [h for h in found if h]
    visible_children = sum(1 for h in found if user32.IsWindowVisible(h))
    windows = [root] + found
    lines = [_window_line(h, root) for h in windows[:DIAG_MAX_WINDOWS]]
    if len(windows) > DIAG_MAX_WINDOWS:
        lines.append(f"[editor] diag win list capped: {len(windows) - DIAG_MAX_WINDOWS} more not shown")
    return lines, visible_children


def _window_line(hwnd: int, root: int) -> str:
    depth = 0 if hwnd == root else _depth(hwnd, root)
    rect = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.pointer(rect))
    style = user32.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
    ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
    flags = [name for bit, name in ((WS_EX_NOREDIRECTIONBITMAP, "noredirection"), (WS_EX_LAYERED, "layered"),
                                    (WS_EX_TRANSPARENT, "transparent")) if ex_style & bit]
    cloaked = "n/a" if style & WS_CHILD else _cloaked(hwnd)
    line = (f"[editor] diag win depth={depth} cls={_class_name(hwnd)} "
            f"vis={int(bool(user32.IsWindowVisible(hwnd)))} en={int(bool(user32.IsWindowEnabled(hwnd)))} "
            f"size={rect.right - rect.left}x{rect.bottom - rect.top} style=0x{style:08x} "
            f"ex=0x{ex_style:08x} cloaked={cloaked}")
    if flags:
        line += " flags=" + ",".join(flags)
    return line


def _depth(hwnd: int, root: int) -> int:
    depth, parent = 1, int(user32.GetParent(hwnd) or 0)
    while parent and parent != root and depth < 64:
        parent = int(user32.GetParent(parent) or 0)
        depth += 1
    return depth


def _class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    return buf.value if user32.GetClassNameW(hwnd, buf, 256) else "?"


def _cloaked(hwnd: int) -> str:
    value = wintypes.DWORD(0)
    hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.pointer(value), ctypes.sizeof(value))
    return str(value.value) if hr == 0 else f"err{hr & 0xFFFFFFFF:x}"


def _modules_line() -> str:
    """The render-related modules loaded in this (worker) process, by base name."""
    modules = (wintypes.HMODULE * DIAG_MAX_MODULES)()
    needed = wintypes.DWORD(0)
    process = kernel32.GetCurrentProcess()
    if not psapi.EnumProcessModules(process, modules, ctypes.sizeof(modules), ctypes.pointer(needed)):
        raise OSError(f"EnumProcessModules failed ({ctypes.get_last_error()})")
    count = min(needed.value // ctypes.sizeof(wintypes.HMODULE), DIAG_MAX_MODULES)
    name = ctypes.create_unicode_buffer(260)
    found: set[str] = set()
    for i in range(count):
        if not modules[i]:
            continue
        if psapi.GetModuleBaseNameW(process, modules[i], name, 260):
            if any(token in name.value.lower() for token in DIAG_MODULE_TOKENS):
                found.add(name.value)
    return "[editor] diag modules: " + (", ".join(sorted(found, key=str.lower)) or "none")


def _analyse(data: bytes, width: int, height: int) -> tuple[float, str]:
    """(percent of non-black samples, dominant colour as #rrggbb) of top-down 32 bpp BGRA rows.
    Samples at most about 250 000 pixels, so the pass stays cheap."""
    step = max(1, max(width, height) // 500)
    row_bytes = width * 4
    total = nonblack = 0
    colours: collections.Counter = collections.Counter()
    for y in range(0, height, step):
        row = data[y * row_bytes:(y + 1) * row_bytes]
        for b, g, r in zip(row[0::4][::step], row[1::4][::step], row[2::4][::step]):
            total += 1
            if r > DIAG_BLACK_CHANNEL or g > DIAG_BLACK_CHANNEL or b > DIAG_BLACK_CHANNEL:
                nonblack += 1
            colours[(r, g, b)] += 1
    if not total:
        return 0.0, "#000000"
    (r, g, b), _ = colours.most_common(1)[0]
    return 100.0 * nonblack / total, f"#{r:02x}{g:02x}{b:02x}"


def _grab(hwnd: int, width: int, height: int, via_print: bool) -> tuple[float, str] | None:
    """Captures the window's client pixels (PrintWindow, or BitBlt from its window DC) into a DIB and
    analyses them. None when the capture fails. Every GDI object created here is freed."""
    win_dc = user32.GetDC(hwnd)
    if not win_dc:
        return None
    mem_dc = dib = None
    try:
        mem_dc = gdi32.CreateCompatibleDC(win_dc)
        if not mem_dc:
            return None
        info = _BitmapInfo()
        header = info.bmiHeader
        header.biSize = ctypes.sizeof(_BitmapInfoHeader)
        header.biWidth, header.biHeight = width, -height  # negative height: top-down rows
        header.biPlanes, header.biBitCount, header.biCompression = 1, 32, BI_RGB
        bits = ctypes.c_void_p()
        dib = gdi32.CreateDIBSection(win_dc, ctypes.pointer(info), DIB_RGB_COLORS, ctypes.pointer(bits), None, 0)
        if not dib or not bits.value:
            return None
        gdi32.SelectObject(mem_dc, dib)
        if via_print:
            if not user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT):
                return None
        elif not gdi32.BitBlt(mem_dc, 0, 0, width, height, win_dc, 0, 0, SRCCOPY):
            return None
        return _analyse(ctypes.string_at(bits.value, width * height * 4), width, height)
    finally:
        if mem_dc:
            gdi32.DeleteDC(mem_dc)  # first: a DIB still selected into a DC cannot be deleted
        if dib:
            gdi32.DeleteObject(dib)
        user32.ReleaseDC(hwnd, win_dc)


def _safe_grab(hwnd: int, width: int, height: int, via_print: bool) -> tuple[float, str] | None:
    try:
        return _grab(hwnd, width, height, via_print)
    except Exception:  # noqa: BLE001 - a failed probe is reported as n/a
        return None


def _probe_text(result: tuple[float, str] | None) -> str:
    if result is None:
        return "nonblack=n/a dom=n/a"
    pct, dom = result
    return f"nonblack={pct:.1f}% dom={dom}"


def _pixel_line(root: int):
    """(line, printwindow result, bitblt result) for the editor's client area (capped at DIAG_MAX_EDGE)."""
    rect = wintypes.RECT()
    user32.GetClientRect(root, ctypes.pointer(rect))
    width = min(rect.right - rect.left, DIAG_MAX_EDGE)
    height = min(rect.bottom - rect.top, DIAG_MAX_EDGE)
    if width <= 0 or height <= 0:
        return (f"[editor] diag pixels printwindow nonblack=n/a dom=n/a | bitblt nonblack=n/a dom=n/a "
                f"size={max(width, 0)}x{max(height, 0)}"), None, None
    pw = _safe_grab(root, width, height, True)
    bb = _safe_grab(root, width, height, False)
    line = (f"[editor] diag pixels printwindow {_probe_text(pw)} | bitblt {_probe_text(bb)} "
            f"size={width}x{height}")
    return line, pw, bb


def _is_web_surface_line(line: str) -> bool:
    """A window line of a Chromium / DirectComposition surface (a web-view GUI): PrintWindow and BitBlt cannot
    see what such a window shows on the screen."""
    return "cls=Chrome_WidgetWin" in line or "flags=noredirection" in line or ",noredirection" in line


def _verdict(visible_children: int | None, pw, bb, web_surface: bool = False) -> str:
    if web_surface:
        return "pixel probe unreliable (DirectComposition/Chromium surface)"
    if pw is None or bb is None:
        return "inconclusive (a pixel probe failed)"
    if pw[0] > DIAG_CONTENT_PCT:
        return "plugin paints but composition differs (printwindow has content)"
    if pw[0] <= DIAG_BLACK_PCT and bb[0] <= DIAG_BLACK_PCT:
        if visible_children == 0:
            return "no render surface"
        return "plugin paints black (printwindow black)"
    return f"inconclusive (printwindow {pw[0]:.1f}% non-black, bitblt {bb[0]:.1f}%)"
