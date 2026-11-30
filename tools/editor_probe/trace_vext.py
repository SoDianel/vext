"""Trace VEXT's VST3 conversation with one plugin editor, and run host-side experiments on it.

Nothing under app/ is edited: everything is monkeypatched in this process before the plugin loads.

usage: .venv-native\\Scripts\\python.exe tools\\editor_probe\\trace_vext.py <binary.vst3> <seconds> [out.json]
env:
  EXP=a,b,...   experiments (see EXPERIMENTS below), applied at EXP_AT seconds (default 4) unless marked pre-attach
  EXP_AT=4      when timed experiments run
  TL_AUDIO=sine run process() blocks in real time on a separate thread (as the audio thread would)
  TL_SLEEP=0.2  capture period

Records: every _method call (plugin vtable call: object, slot, args, result, thread), every QueryInterface the plugin
makes against host objects, IPlugInterfaceSupport answers, PlugFrame.resizeView, the window messages the pump
dispatches (per 1 s bucket, by window class and message), the message-only windows of the process with their threads,
the COM apartment of the UI thread, OutputDebugString text (DBWIN listener), and a frame timeline of the editor window
(PrintWindow PW_RENDERFULLCONTENT, hashed).
"""
import collections
import ctypes
import json
import os
import sys
import tempfile
import threading
import time
from ctypes import wintypes

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.dirname(__file__))
os.environ["VEXT_ROOT"] = tempfile.mkdtemp(prefix="vext-trace-")

import probe_editor as p  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
ole32 = ctypes.WinDLL("ole32")
HWND = wintypes.HWND
user32.FindWindowExW.argtypes = [HWND, HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowExW.restype = HWND
user32.GetClassNameW.argtypes = [HWND, ctypes.c_wchar_p, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.PostMessageW.argtypes = [HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.argtypes = [HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = ctypes.c_ssize_t
user32.GetWindow.argtypes = [HWND, wintypes.UINT]
user32.GetWindow.restype = HWND
user32.GetWindowLongW.argtypes = [HWND, ctypes.c_int]
user32.GetWindowLongW.restype = wintypes.LONG
user32.SetWindowLongW.argtypes = [HWND, ctypes.c_int, wintypes.LONG]
user32.SetLayeredWindowAttributes.argtypes = [HWND, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD]
user32.SetWindowPos.argtypes = [HWND, HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), HWND, wintypes.UINT, wintypes.UINT]
user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = ctypes.c_ssize_t
user32.SetTimer.argtypes = [HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
user32.SetTimer.restype = ctypes.c_size_t
user32.KillTimer.argtypes = [HWND, ctypes.c_size_t]
user32.GetQueueStatus.argtypes = [wintypes.UINT]
user32.GetQueueStatus.restype = wintypes.DWORD
user32.MsgWaitForMultipleObjectsEx.argtypes = [wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                               wintypes.DWORD]
user32.MsgWaitForMultipleObjectsEx.restype = wintypes.DWORD

T0 = time.perf_counter()
LOG: list = []           # detailed records
COUNTS = collections.Counter()
PROCESS_TIMES: list = []  # perf_counter of each process() call
LOCK = threading.Lock()
MSGS = collections.defaultdict(collections.Counter)  # second -> Counter[(class, msg)]
DBG: list = []
SWAP_EVENTS: list = []  # dispatch times of JUCE's swapchainReadyMessageID (WM_USER+124) on the peer
NAMES: dict = {}  # pointer -> role
EXP = [e for e in os.environ.get("EXP", "").split(",") if e]
WIN = os.environ.get("TL_WIN", "offscreen")  # offscreen | hidden (the app's cloaked hold) | ghost (on a monitor)
EXP_AT = float(os.environ.get("EXP_AT", "4"))
# extra stages: EXP2=a,b EXP2_AT=10, EXP3=... EXP3_AT=...
STAGES = [{"exp": [e for e in os.environ[f"EXP{i}"].split(",") if e], "at": float(os.environ.get(f"EXP{i}_AT", "10")),
           "done": False} for i in range(2, 6) if os.environ.get(f"EXP{i}")]
DETAIL_PER_KEY = 40


def now() -> float:
    return round(time.perf_counter() - T0, 4)


def tid() -> int:
    return kernel32.GetCurrentThreadId()


def rec(kind: str, **kw) -> None:
    with LOCK:
        LOG.append({"t": now(), "tid": tid(), "thread": threading.current_thread().name, "kind": kind, **kw})


def iid_names() -> dict:
    from app.hosting import vst3_abi as abi

    out = {getattr(abi, n): n[4:] for n in dir(abi) if n.startswith("IID_")}
    import uuid

    extra = {  # Steinberg SDK INLINE_UID (l1, l2, l3, l4) -> COM GUID text
        "IComponentHandler2": (0xF040B4B3, 0xA36045EC, 0xABCDC045, 0xB4D5A2CC),
        "IComponentHandler3": (0x69F11617, 0xD26B400D, 0xA4B6B964, 0x7B7A7D1A),
        "IComponentHandlerBusActivation": (0x067D02C1, 0x5B4E274D, 0xA92D90FD, 0x6EAF7240),
        "IRunLoop": (0x18C35366, 0x97764F1A, 0x9C5B8385, 0x7A871389),
        "IProgress": (0x00C9DC5B, 0x9D904254, 0x91A388C8, 0xB4E91B69),
        "IUnitHandler": (0x4B5147F8, 0x4654486B, 0x8DAB30BA, 0x163A3C56),
        "IUnitHandler2": (0xF89F8CDF, 0x699E4BA5, 0x96AAC9A4, 0x81452B01),
        "IContextMenuTarget": (0x3CDF2E75, 0x85D34144, 0xBF86D36B, 0xD7C4894D),
        "IPlugFrame": (0x367FAF01, 0xAFA94693, 0x8D4DA2A0, 0xED0882A3),
        "IParameterFinder": (0x0F618302, 0x215D4587, 0xA512073C, 0x77B9D383),
        "INoteExpressionController": (0xB7F8F859, 0x41234872, 0x91169581, 0x4F3721A3),
        "IVst3ToVst2Wrapper": (0x29633AEC, 0x1D1C47E2, 0xBB85B97B, 0xD36EAC61),
        "IVst3ToAUWrapper": (0xA3B8C6C5, 0xC0954688, 0xB0916F0B, 0xB697AA44),
        "IVst3ToAAXWrapper": (0x6D319DC6, 0x60C56242, 0xB32C951B, 0x93BEF4C6),
        "IVst3WrapperMPESupport": (0x44149067, 0x42CF4BF9, 0x8800B750, 0xF7359FE3),
        "IPlugViewContentScaleSupport": (0x65ED9690, 0x8AC44525, 0x8AADEF7A, 0x72EA703F),
        "IEditController2": (0x7F4EFE59, 0xF3204967, 0xAC27A3AE, 0xAFB63038),
        "IMidiLearn": (0x6B2449CC, 0x419740B5, 0xAB3C79DA, 0xC5FE5C86),
        "IInfoListener": (0x0F194781, 0x8D984ADA, 0xBBA0C1EF, 0xC011D8D0),
        "IComponentHandlerSystemTime": (0xF9E53056, 0xD1554CD5, 0xB7695E1B, 0x7B0F7745),
        "IPlugInterfaceSupport": (0x4FB58B9E, 0x9EAA4E0F, 0xAB361C1C, 0xCCB56FEA),
        "IHostApplication": (0x58E595CC, 0xDB2D4969, 0x8B6AAF8C, 0x36A664E5),
        "IAttributeList": (0x1E5F0AEB, 0xCC7F4533, 0xA2544011, 0x38AD5EE4),
        "IMessage": (0x936F033B, 0xC6C047DB, 0xBB0882F8, 0x13C1E613),
        "IStreamAttributes": (0xD6CE2FFC, 0xEFAF4B8C, 0x9E74F1BB, 0x12DA44B4),
        "IPlugViewContentScaleSupport?": (0, 0, 0, 0),
    }
    for name, (a, b, c, d) in extra.items():
        text = f"{a:08X}-{b >> 16:04X}-{b & 0xFFFF:04X}-{c >> 16:04X}-{c & 0xFFFF:04X}{d:08X}"
        out.setdefault(uuid.UUID(text).bytes_le, name)
    return out


def iid_text(raw: bytes) -> str:
    import uuid

    return str(uuid.UUID(bytes_le=raw)).upper()


# ---------------------------------------------------------------- plugin-side calls (host -> plugin)
SLOT_HINT = {
    3: "QI-derived slot 3 (initialize/connect/isPlatformTypeSupported/setBusArr/setContentScale)",
}


def fmt_arg(a):
    if a is None:
        return None
    if isinstance(a, (int, float, str)):
        return a
    if isinstance(a, bytes):
        return a.decode("latin1")
    obj = getattr(a, "_obj", None)
    if obj is not None:
        if hasattr(obj, "_fields_"):
            return {f[0]: fmt_val(getattr(obj, f[0])) for f in obj._fields_[:12]}
        return repr(obj)[:80]
    return repr(a)[:80]


def fmt_val(v):
    if isinstance(v, (int, float, str, type(None))):
        return v
    if isinstance(v, bytes):
        return v[:40].hex()
    return repr(v)[:60]


def install_method_tracer() -> None:
    from app.hosting import vst3, vst3_abi, vst3_editor

    orig = vst3_abi._method

    def traced(obj, index, restype, *argtypes):
        fn = orig(obj, index, restype, *argtypes)

        def call(*args):
            key = (int(obj or 0), index)
            t = time.perf_counter()
            r = fn(*args)
            dt = time.perf_counter() - t
            with LOCK:
                COUNTS[key] += 1
                n = COUNTS[key]
            if NAMES.get(int(obj or 0)) == "processor" and index == 9:
                PROCESS_TIMES.append(t)
                if n > 3:
                    return r
            if n <= DETAIL_PER_KEY:
                rec("call", obj=int(obj or 0), slot=index, args=[fmt_arg(a) for a in args],
                    result=(r & 0xFFFFFFFF) if isinstance(r, int) else fmt_val(r), ms=round(dt * 1000, 2))
            return r

        return call

    for mod in (vst3, vst3_editor):
        mod._method = traced
    oq = vst3_abi._query

    def traced_query(obj, iid):
        r = oq(obj, iid)
        rec("plugin_qi", obj=int(obj or 0), iid=NAMES_IID.get(iid, iid_text(iid)), got=bool(r))
        return r

    for mod in (vst3, vst3_editor):
        if hasattr(mod, "_query"):
            mod._query = traced_query


# ---------------------------------------------------------------- host objects (plugin -> host)
def install_host_tracer() -> None:
    from app.hosting import vst3_objects as vo

    tls = threading.local()

    def wrap_qi(cls):
        orig = cls._qi

        def _qi(self, this, iid, out):
            depth = getattr(tls, "d", 0)
            tls.d = depth + 1
            try:
                r = orig(self, this, iid, out)
            finally:
                tls.d = depth
            if depth == 0 and iid:
                raw = bytes(ctypes.string_at(iid, 16))
                rec("host_qi", on=type(self).__name__, iid=NAMES_IID.get(raw, iid_text(raw)),
                    answer="ok" if (r & 0xFFFFFFFF) == 0 else f"{r & 0xFFFFFFFF:#x}")
            return r

        cls._qi = _qi

    for cls in (vo.ComObject, vo.HostApplication, vo.PlugInterfaceSupport):
        wrap_qi(cls)
    o_sup = vo.PlugInterfaceSupport._supported

    def _supported(self, t, iid):
        r = o_sup(self, t, iid)
        raw = bytes(ctypes.string_at(iid, 16)) if iid else b""
        rec("isPlugInterfaceSupported", iid=NAMES_IID.get(raw, iid_text(raw) if raw else None), answer=r)
        return r

    vo.PlugInterfaceSupport._supported = _supported
    o_name = vo.HostApplication._name

    def _name(t, out):
        rec("IHostApplication.getName")
        return o_name(t, out)

    vo.HostApplication._name = staticmethod(_name)
    o_create = vo.HostApplication._create

    def _create(self, t, cid, iid, out):
        r = o_create(self, t, cid, iid, out)
        COUNTS[("host", "createInstance")] += 1
        if COUNTS[("host", "createInstance")] <= 10:
            rec("IHostApplication.createInstance", cid=iid_text(bytes(ctypes.string_at(cid, 16))) if cid else None,
                result=r)
        return r

    vo.HostApplication._create = _create
    for meth in ("_begin_edit", "_perform_edit", "_end_edit", "_restart"):
        o = getattr(vo.ComponentHandler, meth)

        def make(o=o, meth=meth):
            def f(self, t, *a):
                COUNTS[("handler", meth)] += 1
                if COUNTS[("handler", meth)] <= 10:
                    rec("IComponentHandler" + meth, args=[fmt_val(x) for x in a])
                return o(self, t, *a)
            return f

        setattr(vo.ComponentHandler, meth, make())
    from app.hosting import vst3_editor as ve

    o_resize = ve._EditorPlugFrame._resize

    def _resize(self, t, view, rect):
        r = rect[0] if rect else None
        res = o_resize(self, t, view, rect)
        rec("IPlugFrame.resizeView", rect=[r.left, r.top, r.right, r.bottom] if r else None, result=res)
        return res

    ve._EditorPlugFrame._resize = _resize


# ---------------------------------------------------------------- the message pump
def class_of(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(hwnd, buf, 128)
    return buf.value


def message_windows() -> list:
    """Message-only windows (HWND_MESSAGE children) of this process, with class and thread."""
    out, h = [], None
    pid = os.getpid()
    while True:
        h = user32.FindWindowExW(HWND(-3), h, None, None)
        if not h:
            break
        wp = wintypes.DWORD()
        th = user32.GetWindowThreadProcessId(h, ctypes.byref(wp))
        if wp.value == pid:
            out.append({"hwnd": int(h), "class": class_of(h), "thread": th})
    return out


def apartment() -> dict:
    t, q = ctypes.c_int(), ctypes.c_int()
    hr = ole32.CoGetApartmentType(ctypes.byref(t), ctypes.byref(q)) & 0xFFFFFFFF
    names = {0: "STA", 1: "MTA", 2: "NA", 3: "MAINSTA", -1: "CURRENT"}
    return {"hr": f"{hr:#x}", "type": names.get(t.value, t.value), "qualifier": q.value}


PUMP_HOOKS: list = []  # callables run on the main thread after every dispatched message (experiments)


def install_pump_tracer() -> None:
    from app.hosting import win_editor as we

    cls_cache: dict = {}

    def pump(self, keep_going):
        tick = user32.SetTimer(self.hwnd, we.IDLE_TIMER, we.IDLE_MS, None)
        msg = wintypes.MSG()
        rec("pump_start", apartment=apartment())
        try:
            while keep_going():
                got = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if got == 0 or got == -1:
                    rec("pump_exit", got=got)
                    break
                h = int(msg.hWnd or 0)
                c = cls_cache.get(h)
                if c is None:
                    c = cls_cache[h] = class_of(msg.hWnd) if h else "<thread>"
                MSGS[int(time.perf_counter() - T0)][f"{c}|{msg.message:#06x}"] += 1
                if msg.message == 0x047C and len(SWAP_EVENTS) < 200000:
                    SWAP_EVENTS.append(now())
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
                self.run_pending()
                for hook in PUMP_HOOKS:
                    hook()
        finally:
            if tick:
                user32.KillTimer(self.hwnd, we.IDLE_TIMER)

    we.MainThread.pump = pump


# ---------------------------------------------------------------- OutputDebugString listener (DBWIN)
def start_dbwin() -> None:
    k = kernel32
    k.CreateEventW.restype = wintypes.HANDLE
    k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    k.CreateFileMappingW.restype = wintypes.HANDLE
    k.CreateFileMappingW.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.LPCWSTR]
    k.MapViewOfFile.restype = ctypes.c_void_p
    k.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.SetEvent.argtypes = [wintypes.HANDLE]
    ready = k.CreateEventW(None, False, True, "DBWIN_BUFFER_READY")
    data = k.CreateEventW(None, False, False, "DBWIN_DATA_READY")
    already = ctypes.get_last_error() == 183
    mapping = k.CreateFileMappingW(wintypes.HANDLE(-1), None, 4, 0, 4096, "DBWIN_BUFFER")
    view = k.MapViewOfFile(mapping, 4, 0, 0, 4096)
    if not (ready and data and view):
        DBG.append({"t": now(), "text": "<DBWIN listener unavailable>"})
        return
    if already:
        DBG.append({"t": now(), "text": "<another debug listener exists; capture may be shared>"})
    me = os.getpid()

    def run():
        while True:
            if k.WaitForSingleObject(data, 500) == 0:
                pid = ctypes.c_uint32.from_address(view).value
                text = ctypes.string_at(view + 4).decode("latin1", "replace")
                if pid == me and len(DBG) < 2000:
                    DBG.append({"t": now(), "text": text.rstrip()})
                k.SetEvent(ready)

    threading.Thread(target=run, name="dbwin", daemon=True).start()


# ---------------------------------------------------------------- experiments
def juce_window(probe):
    for w in message_windows():
        if w["class"].startswith("JUCE"):
            return w
    return None


def exp_post_juce(probe):
    """Post JUCE's customMessageID (WM_USER+123) to its message window every 100 ms (unjams a lost post)."""
    w = juce_window(probe)
    rec("exp", name="post_juce", window=w)
    if not w:
        return
    stop = threading.Event()

    def run():
        while not probe.close_event.is_set():
            user32.PostMessageW(HWND(w["hwnd"]), 0x0400 + 123, 0, 0)
            time.sleep(0.1)

    threading.Thread(target=run, daemon=True).start()


def exp_post_juce_once(probe):
    w = juce_window(probe)
    rec("exp", name="post_juce_once", window=w)
    if w:
        user32.PostMessageW(HWND(w["hwnd"]), 0x0400 + 123, 0, 0)


def exp_onfocus(probe):
    from app.hosting.vst3_abi import SLOT_IPlugView_onFocus
    from app.hosting import vst3_editor as ve

    probe.on_main(lambda: ve._method(probe.plugin._view, SLOT_IPlugView_onFocus, ctypes.c_int32, ctypes.c_uint8)(1))


def exp_nudge(probe):
    w = probe.plugin._window

    def go():
        cw, ch = w.client_size()
        probe.plugin._on_resized(cw, ch)
        w.set_client_size(cw + 1, ch)
        w.set_client_size(cw, ch)
    probe.on_main(go)


def exp_showcycle(probe):
    def go():
        user32.ShowWindow(HWND(probe.top), 0)
        user32.ShowWindow(HWND(probe.top), 4)
    probe.on_main(go)


def exp_scale(probe):
    probe.on_main(lambda: probe.plugin._set_content_scale(probe.plugin._view, 1.0))


def exp_peek(probe):
    """Pump hook: after each message, drain the queue with PeekMessage/Dispatch too (no change expected)."""
    m = wintypes.MSG()

    def hook():
        while user32.PeekMessageW(ctypes.byref(m), None, 0, 0, 1):
            user32.TranslateMessage(ctypes.byref(m))
            user32.DispatchMessageW(ctypes.byref(m))
    PUMP_HOOKS.append(hook)


def ghost(hwnd, alpha: int = 1) -> None:
    """On a monitor (x=0, y=0) but practically invisible: layered alpha 1/255, click-through, bottom of the z-order,
    never activated. DWM still composes it, unlike a window at x=-32000 or a cloaked one."""
    ex = user32.GetWindowLongW(HWND(hwnd), -20) & 0xFFFFFFFF
    user32.SetWindowLongW(HWND(hwnd), -20, ex | 0x80000 | 0x20 | 0x80 | 0x08000000)
    user32.SetLayeredWindowAttributes(HWND(hwnd), 0, alpha, 2)
    user32.SetWindowPos(HWND(hwnd), HWND(1), 0, 0, 0, 0, 0x0001 | 0x0010)  # HWND_BOTTOM, NOSIZE|NOACTIVATE
    val = wintypes.BOOL(False)
    ctypes.WinDLL("dwmapi").DwmSetWindowAttribute(HWND(hwnd), wintypes.DWORD(13), ctypes.byref(val), 4)


def exp_reveal(probe):
    """What the desktop shell does after adoption, in probe form: uncloak and put the window on a monitor."""
    probe.on_main(lambda: ghost(probe.top))


def exp_offscreen(probe):
    probe.on_main(lambda: user32.SetWindowPos(HWND(probe.top), None, -32000, -32000, 0, 0, 0x0001 | 0x0004 | 0x0010))


def _view_call(probe, slot, restype, *argtypes):
    from app.hosting import vst3_editor as ve
    return ve._method(probe.plugin._view, slot, restype, *argtypes)


def exp_resize(probe):
    """Plugin-facing resize nudge: host window +1 px with onSize, then back (IPlugView::onSize both times)."""
    pl = probe.plugin

    def go():
        w, h = pl._window.client_size()
        pl._apply_plugin_resize(w + 1, h)
        pl._apply_plugin_resize(w, h)
    probe.on_main(go)


def exp_childshow(probe):
    """SW_HIDE / SW_SHOWNA on the plugin's own child window (WM_SHOWWINDOW -> JUCE handleShowWindow)."""
    child = user32.GetWindow(HWND(probe.top), 5)

    def go():
        user32.ShowWindow(child, 0)
        user32.ShowWindow(child, 8)
    probe.on_main(go)


def exp_reattach(probe):
    """IPlugView::removed() then attached(hwnd) again on the now-composed window (JUCE builds a new peer)."""
    from app.hosting.vst3_abi import SLOT_IPlugView_attached, SLOT_IPlugView_removed

    def go():
        _view_call(probe, SLOT_IPlugView_removed, ctypes.c_int32)()
        r = _view_call(probe, SLOT_IPlugView_attached, ctypes.c_int32, ctypes.c_void_p, ctypes.c_char_p)(
            probe.top, b"HWND")
        rec("exp_reattach", attached=r)
    probe.on_main(go)


def exp_opaque(probe):
    """End a ghost hold: alpha 255, layered/transparent styles removed (what a reveal would do)."""
    def go():
        h = HWND(probe.top)
        ex = user32.GetWindowLongW(h, -20) & 0xFFFFFFFF
        user32.SetWindowLongW(h, -20, ex & ~(0x80000 | 0x20))
        user32.SetWindowPos(h, None, -32000, -32000, 0, 0, 0x0001 | 0x0004 | 0x0010 | 0x0020)
    probe.on_main(go)


def exp_minimize(probe):
    probe.on_main(lambda: user32.ShowWindow(HWND(probe.top), 7))  # SW_SHOWMINNOACTIVE


def exp_restore(probe):
    probe.on_main(lambda: user32.ShowWindow(HWND(probe.top), 4))  # SW_SHOWNOACTIVATE (restores)


def exp_cloak(probe):
    val = wintypes.BOOL(True)
    probe.on_main(lambda: ctypes.WinDLL("dwmapi").DwmSetWindowAttribute(HWND(probe.top), wintypes.DWORD(13),
                                                                          ctypes.byref(val), 4))


def exp_childshow_async(probe):
    """The proposed patch, from a non-UI thread: ShowWindowAsync(SW_HIDE) then (SW_SHOWNA) on every direct child
    of the editor window, right after the reveal."""
    user32.ShowWindowAsync.argtypes = [HWND, ctypes.c_int]
    child = user32.GetWindow(HWND(probe.top), 5)  # GW_CHILD
    while child:
        user32.ShowWindowAsync(child, 0)
        user32.ShowWindowAsync(child, 8)
        child = user32.GetWindow(child, 2)  # GW_HWNDNEXT


EXPERIMENTS = {"childshow_async": exp_childshow_async, "minimize": exp_minimize, "restore": exp_restore, "cloak": exp_cloak, "resize": exp_resize, "childshow": exp_childshow, "reattach": exp_reattach, "opaque": exp_opaque,
               "reveal": exp_reveal, "offscreen": exp_offscreen, "post_juce": exp_post_juce, "post_juce_once": exp_post_juce_once, "onfocus": exp_onfocus,
               "nudge": exp_nudge, "showcycle": exp_showcycle, "scale": exp_scale, "peek": exp_peek}

# ---------------------------------------------------------------- drive
TIMELINE: list = []
STATE: dict = {}


def drive(probe, secs: float):
    if not p.wait_for_editor(probe):
        probe.result["error"] = "no editor"
        return
    time.sleep(0.2)
    probe.top = probe.plugin.editor_hwnd
    pl = probe.plugin
    for role in ("_component", "_processor", "_controller", "_view", "_factory", "_midi_map"):
        v = getattr(pl, role, None)
        if v:
            NAMES[int(v)] = role.strip("_")
    a, b = pl._connections
    if a:
        NAMES[int(a)] = "component.IConnectionPoint"
    if b:
        NAMES[int(b)] = "controller.IConnectionPoint"
    STATE["message_windows_open"] = probe.on_main(message_windows)
    STATE["ui_thread"] = probe.main.thread_id
    STATE["ui_apartment"] = probe.on_main(apartment)
    attached = probe.on_main(lambda: p.attached_state(probe))
    STATE["tree"] = attached["tree"]
    probe.peer = p.choose_peer(attached["tree"])
    stop_audio = threading.Event()
    if os.environ.get("TL_AUDIO"):
        import numpy as np

        def audio():
            n = 0
            t_next = time.perf_counter()
            while not stop_audio.is_set():
                ph = (np.arange(p.BLOCK) + n * p.BLOCK) / p.RATE
                buf = np.tile((0.3 * np.sin(2 * np.pi * 220 * ph)).astype(np.float32), (2, 1))
                pl(buf, p.RATE)
                n += 1
                t_next += p.BLOCK / p.RATE
                time.sleep(max(0, t_next - time.perf_counter()))

        threading.Thread(target=audio, name="audio", daemon=True).start()
    g = p.FrameGrabber(probe.top)
    t0 = time.monotonic()
    done = False
    try:
        while time.monotonic() - t0 < secs:
            t = time.monotonic() - t0
            for stage in STAGES:
                if not stage["done"] and t >= stage["at"]:
                    stage["done"] = True
                    for e in stage["exp"]:
                        try:
                            EXPERIMENTS[e](probe)
                            TIMELINE.append((round(t, 1), "EXP:" + e))
                        except Exception as exc:  # noqa: BLE001
                            TIMELINE.append((round(t, 1), f"EXP-FAIL:{e}:{exc!r}"))
            if not done and t >= EXP_AT and EXP:
                done = True
                for e in EXP:
                    try:
                        EXPERIMENTS[e](probe)
                        TIMELINE.append((round(t, 1), "EXP:" + e))
                    except Exception as exc:  # noqa: BLE001
                        TIMELINE.append((round(t, 1), f"EXP-FAIL:{e}:{exc!r}"))
            ok, raw = g.grab("printwindow")
            d, share = p.frame_stats(raw, g.width, g.height)
            TIMELINE.append((round(t, 2), d))
            time.sleep(float(os.environ.get("TL_SLEEP", "0.2")))
        STATE["message_windows_end"] = probe.on_main(message_windows)
        STATE["queue_status_end"] = probe.on_main(lambda: f"{user32.GetQueueStatus(0x04FF):#010x}")
    finally:
        stop_audio.set()
        g.close()


def summarize_timeline():
    prev, changes, buckets, events = None, [], {}, []
    for t, d in TIMELINE:
        if str(d).startswith("EXP"):
            events.append((t, d))
            continue
        buckets.setdefault(int(t // 2) * 2, set()).add(d)
        if prev is not None and d != prev:
            changes.append(t)
        prev = d
    return {"events": events, "distinct_per_2s": {k: len(v) for k, v in sorted(buckets.items())},
            "last_change_s": changes[-1] if changes else None, "changes": len(changes),
            "changes_after_5s": sum(1 for c in changes if c > 5)}


def main():
    path, secs = sys.argv[1], float(sys.argv[2])
    out = sys.argv[3] if len(sys.argv) > 3 else None
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        pass
    global NAMES_IID
    p.load_host()
    NAMES_IID = iid_names()
    install_method_tracer()
    install_host_tracer()
    install_pump_tracer()
    start_dbwin()
    p.drive = lambda probe: drive(probe, secs)
    o_iso = p.install_show_override

    def iso():
        o_iso()
        from app.hosting import win_editor as we
        o_show = we.EditorWindow.show

        def show(self):
            rec("EditorWindow.show(start)", mode=WIN)
            o_show(self)
            if WIN == "ghost":
                ghost(self.hwnd, int(os.environ.get("TL_ALPHA", "1")))
            rec("EditorWindow.show(done)")
        we.EditorWindow.show = show
    p.install_show_override = iso
    STATE["main_thread_before_load"] = tid()
    STATE["apartment_before_load"] = apartment()
    res = p.probe_plugin(path, "hidden" if WIN == "hidden" else "offscreen")
    STATE["apartment_after"] = apartment()
    for r in LOG:
        if "obj" in r:
            r["role"] = NAMES.get(r["obj"], hex(r["obj"]))
    pt = PROCESS_TIMES
    cadence = None
    if len(pt) > 2:
        gaps = [b - a for a, b in zip(pt, pt[1:])]
        cadence = {"calls": len(pt), "mean_ms": round(1000 * sum(gaps) / len(gaps), 2),
                   "max_ms": round(1000 * max(gaps), 2)}
    report = {"plugin": path, "secs": secs, "exp": EXP, "status": res.get("status"), "errors": res.get("errors"),
              "state": STATE, "timeline": summarize_timeline(), "process_cadence": cadence,
              "call_counts": {f"{NAMES.get(k[0], k[0]) if isinstance(k[0], int) else k[0]}:{k[1]}": v
                              for k, v in COUNTS.items()},
              "messages_per_s": {s: dict(c.most_common(12)) for s, c in sorted(MSGS.items())},
              "debug_output": DBG[:300], "swap_events": SWAP_EVENTS[:400],
              "swap_events_n": len(SWAP_EVENTS), "swap_last": SWAP_EVENTS[-1] if SWAP_EVENTS else None, "log": LOG}
    text = json.dumps(report, indent=1, default=str)
    if out:
        with open(out, "w", encoding="utf-8") as f:
            f.write(text)
    print(json.dumps({k: report[k] for k in ("status", "errors", "timeline", "process_cadence", "swap_events_n",
                                             "swap_last")}, default=str))
    sb = collections.Counter(int(x // 5) * 5 for x in SWAP_EVENTS)
    print("swap events per 5s:", dict(sorted(sb.items())))
    print("ui", STATE.get("ui_thread"), STATE.get("ui_apartment"), "msgwin", STATE.get("message_windows_open"))
    os._exit(0)


NAMES_IID: dict = {}
if __name__ == "__main__":
    main()
