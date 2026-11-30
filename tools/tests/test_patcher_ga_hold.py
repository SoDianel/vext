"""Tests for GA editor hold/reveal machinery in host_worker, win_editor, and vst3_editor."""

import ctypes
import sys
import threading
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app import host_worker as hw  # noqa: E402
from app.hosting import vst3_abi, vst3_editor, win_editor  # noqa: E402


class FakeWin32:
    """In-memory stub for user32 + dwmapi calls used by _Hold / _Editor."""

    def __init__(self):
        self.hooks = {}
        self.next_hook = 1000
        self.unhooked = []
        self.posted = []
        self.windows = {}  # hwnd -> {owner, parent, hwnd_parent, rect, valid, wndproc}
        self.cloaked = {}  # hwnd -> bool
        self.cloak_calls = []  # [(hwnd, bool)]
        self.pos_calls = []  # [(hwnd, x, y, cx, cy, flags)]
        self.work_area = (0, 0, 1920, 1040)

    def add_window(self, hwnd: int, *, owner: int = 0, parent: int = 0, hwnd_parent: int = 0,
                   rect=(0, 0, 400, 300), wndproc: int = 0xBEEF, ex_style: int = 0):
        self.windows[hwnd] = {
            "owner": owner,
            "parent": parent,
            "hwnd_parent": hwnd_parent,
            "rect": list(rect),
            "valid": True,
            "wndproc": wndproc,
            "ex_style": ex_style,
        }

    def SetWindowsHookExW(self, hook_id, proc, hmod, tid):
        self.next_hook += 1
        self.hooks[self.next_hook] = (hook_id, proc, tid)
        return self.next_hook

    def UnhookWindowsHookEx(self, hook):
        self.unhooked.append(hook)
        self.hooks.pop(hook, None)
        return True

    def CallNextHookEx(self, hook, code, wp, lp):
        return 0

    def IsWindow(self, hwnd):
        w = self.windows.get(int(hwnd or 0))
        return bool(w and w["valid"])

    def GetWindow(self, hwnd, cmd):
        w = self.windows.get(int(hwnd or 0))
        if not w or cmd != hw.GW_OWNER:
            return 0
        return w["owner"]

    def GetParent(self, hwnd):
        w = self.windows.get(int(hwnd or 0))
        return w["parent"] if w else 0

    def GetWindowLongPtrW(self, hwnd, idx):
        w = self.windows.get(int(hwnd or 0))
        if not w:
            return 0
        if idx == hw.GWLP_HWNDPARENT:
            return w["hwnd_parent"]
        if idx == hw.GWLP_WNDPROC:
            return w["wndproc"]
        if idx == hw.GWL_EXSTYLE:
            return w["ex_style"]
        return 0

    def SetWindowLongPtrW(self, hwnd, idx, val):
        w = self.windows.get(int(hwnd or 0))
        if not w:
            return 0
        if idx == hw.GWLP_WNDPROC:
            old = w["wndproc"]
            w["wndproc"] = val.value if isinstance(val, ctypes.c_void_p) else int(val)
            return old
        if idx == hw.GWLP_HWNDPARENT:
            old = w["hwnd_parent"]
            w["hwnd_parent"] = int(val or 0)
            return old
        if idx == hw.GWL_EXSTYLE:
            old = w["ex_style"]
            w["ex_style"] = val.value if isinstance(val, ctypes.c_void_p) else int(val or 0)
            return old
        return 0

    GetWindowLongW = GetWindowLongPtrW
    SetWindowLongW = SetWindowLongPtrW

    def CallWindowProcW(self, original, hwnd, msg, wp, lp):
        return 0

    def DefWindowProcW(self, hwnd, msg, wp, lp):
        return 0

    def PostMessageW(self, hwnd, msg, wp, lp):
        self.posted.append((int(hwnd), int(msg), int(wp), int(lp)))
        return True

    def SystemParametersInfoW(self, action, param, ptr, flags):
        if action != hw.SPI_GETWORKAREA:
            return False
        rect = ctypes.cast(ptr, ctypes.POINTER(wintypes.RECT)).contents
        rect.left, rect.top, rect.right, rect.bottom = self.work_area
        return True

    def GetWindowRect(self, hwnd, ptr):
        w = self.windows.get(int(hwnd or 0))
        if not w:
            return False
        rect = ctypes.cast(ptr, ctypes.POINTER(wintypes.RECT)).contents
        rect.left, rect.top, rect.right, rect.bottom = w["rect"]
        return True

    def SetWindowPos(self, hwnd, insert_after, x, y, cx, cy, flags):
        self.pos_calls.append((int(hwnd), x, y, cx, cy, flags))
        w = self.windows.get(int(hwnd or 0))
        if w and not (flags & hw.SWP_NOMOVE):
            old_w = w["rect"][2] - w["rect"][0]
            old_h = w["rect"][3] - w["rect"][1]
            w["rect"] = [x, y, x + old_w, y + old_h]
        return True

    def EnumWindows(self, cb, lparam):
        return True

    def GetWindowThreadProcessId(self, hwnd, pid_ptr):
        return 0

    def cloak(self, hwnd, on: bool) -> bool:
        h = int(hwnd)
        self.cloaked[h] = bool(on)
        self.cloak_calls.append((h, bool(on)))
        return True


@pytest.fixture
def rig(monkeypatch):
    fake = FakeWin32()
    events = []
    editor = hw._Editor()
    hold = hw._Hold()
    monkeypatch.setattr(hw, "_user32", fake)
    monkeypatch.setattr(hw, "_get_window_long", fake.GetWindowLongPtrW)
    monkeypatch.setattr(hw, "_set_window_long", fake.SetWindowLongPtrW)
    monkeypatch.setattr(hw, "_cloak", fake.cloak)
    monkeypatch.setattr(hw, "_editor", editor)
    monkeypatch.setattr(hw, "_hold", hold)
    monkeypatch.setattr(hw, "emit", lambda event, **fields: events.append((event, fields)))
    return SimpleNamespace(win=fake, editor=editor, hold=hold, events=events)


def _create_and_show(rig, hwnd: int, *, owner: int = 0, rect=(-32000, -32000, -31600, -31700), is_editor: bool = True):
    rig.win.add_window(hwnd, owner=owner, rect=rect)
    with rig.hold._lock:
        rig.hold._held.add(hwnd)
    rig.editor.subclass(hwnd)
    if is_editor:
        rig.editor.hwnd = hwnd
    rig.hold.on_show(hwnd)


def test_reveal_before_editor_exists_stays_cloaked_until_owner_set(rig):
    rig.hold.start()
    assert rig.hold.active

    # Early reveal (not frameless) before editor window exists: intent recorded, hold stays active.
    rig.hold.request_reveal("command", frameless=False)
    assert rig.hold.active
    assert rig.hold._intent == "command"
    assert rig.events == []

    # Editor created and shown: STILL cloaked (not revealed because owner == 0).
    _create_and_show(rig, 101, owner=0)
    assert rig.hold.cloaked(101)
    assert rig.win.cloaked[101] is True
    assert rig.hold.active

    # Sending REVEAL_MESSAGE while unowned keeps it cloaked.
    rig.editor._window_proc(101, hw.REVEAL_MESSAGE, 0, 0)
    assert rig.hold.cloaked(101)
    assert rig.hold.active
    assert rig.events == []

    # Frame adopts the editor (GW_OWNER or GWLP_HWNDPARENT set); idle timer detects adoption and uncloaks.
    rig.win.windows[101]["hwnd_parent"] = 999
    rig.editor._window_proc(101, hw.WM_TIMER, 1, 0)

    assert not rig.hold.active
    assert not rig.hold.cloaked(101)
    assert rig.win.cloaked[101] is False
    assert rig.events == [("revealed", {"how": "frame", "kicked": 0})]
    assert rig.win.unhooked == [1001]


def test_frameless_reveal_uncloaks_without_owner_and_centres(rig):
    rig.hold.start()
    rig.hold.request_reveal("command", frameless=True)
    assert rig.hold.active and rig.hold._frameless is True

    _create_and_show(rig, 202, owner=0, rect=(-32000, -32000, -31500, -31700))
    assert rig.hold.cloaked(202)
    # _create_and_show called on_show which posted REVEAL_MESSAGE because frameless=True.
    assert rig.win.posted[-1] == (202, hw.REVEAL_MESSAGE, 1, 1)

    rig.editor._window_proc(202, hw.REVEAL_MESSAGE, 1, 1)
    assert not rig.hold.active
    assert rig.win.cloaked[202] is False
    # Centred on (0, 0, 1920, 1040) for a 500x300 window: x=710, y=370
    assert rig.win.pos_calls[-1][:3] == (202, 710, 370)
    assert rig.events == [("revealed", {"how": "command", "kicked": 0})]


def test_hold_after_reveal_recloaks_and_rearms(rig):
    rig.hold.start()
    _create_and_show(rig, 303, owner=777, rect=(100, 100, 500, 400))
    rig.editor._window_proc(303, hw.REVEAL_MESSAGE, 0, 0)
    assert not rig.hold.active
    assert rig.win.cloaked[303] is False
    assert rig.hold.revealed.is_set()

    # Re-hold via stdin command posts HOLD_MESSAGE to the subclassed editor.
    assert hw._editor_command("hold", {}, None, None) is False
    assert rig.win.posted[-1] == (303, hw.HOLD_MESSAGE, 0, 0)

    rig.editor._window_proc(303, hw.HOLD_MESSAGE, 0, 0)
    assert rig.hold.active
    assert rig.hold.cloaked(303)
    assert rig.win.cloaked[303] is True
    assert not rig.hold.revealed.is_set()
    assert len(rig.win.hooks) == 1

    # Re-reveal works again on the re-opened frame.
    rig.editor._window_proc(303, hw.REVEAL_MESSAGE, 0, 0)
    assert not rig.hold.active
    assert rig.win.cloaked[303] is False
    assert rig.events == [("revealed", {"how": "frame", "kicked": 0}), ("revealed", {"how": "frame", "kicked": 0})]


def test_reveal_touches_only_editor_and_owned_windows(rig):
    rig.hold.start()
    _create_and_show(rig, 400, owner=888, rect=(50, 50, 450, 350), is_editor=True)
    _create_and_show(rig, 401, owner=400, rect=(60, 60, 260, 160), is_editor=False)   # owned by editor
    _create_and_show(rig, 402, owner=401, rect=(70, 70, 170, 120), is_editor=False)   # owned transitively
    _create_and_show(rig, 403, owner=0, rect=(0, 0, 100, 100), is_editor=False)       # unrelated top-level

    rig.editor.hwnd = 400
    rig.editor._window_proc(400, hw.REVEAL_MESSAGE, 0, 0)

    assert rig.win.cloaked[400] is False
    assert rig.win.cloaked[401] is False
    assert rig.win.cloaked[402] is False
    # Unrelated window 403 was NEVER uncloaked.
    assert rig.win.cloaked[403] is True
    assert (403, False) not in rig.win.cloak_calls


def test_fallback_owned_does_not_uncloak_unowned_centres_and_uncloaks(rig):
    rig.hold.start()
    _create_and_show(rig, 500, owner=999, rect=(10, 10, 410, 310))

    # Fallback with an owner: must NOT uncloak or move.
    rig.hold.reveal("timeout")
    assert rig.hold.active
    assert rig.win.cloaked[500] is True
    assert rig.win.pos_calls == []
    assert rig.events == []

    # Without an owner: centres on primary work area, then uncloaks and emits fallback=True.
    rig.win.windows[500]["owner"] = 0
    rig.win.windows[500]["rect"] = [-32000, -32000, -31600, -31700]
    rig.hold.reveal("timeout")
    assert not rig.hold.active
    assert rig.win.cloaked[500] is False
    # 1920x1040 work area, 400x300 window -> (760, 370)
    assert rig.win.pos_calls[-1][:3] == (500, 760, 370)
    uncloak_idx = rig.win.cloak_calls.index((500, False))
    assert rig.win.pos_calls[-1] is not None and uncloak_idx > 0
    assert rig.events == [("revealed", {"how": "fallback", "fallback": True, "kicked": 0})]


@pytest.mark.parametrize("kicked, note", [
    (2, None),
    (0, "[editor] reveal: no direct child presenter found (editor may not repaint)"),
])
def test_reveal_logs_child_presenter_kick_and_repaint(rig, monkeypatch, capsys, kicked, note):
    rig.hold.start()
    _create_and_show(rig, 700, owner=0, rect=(-32000, -32000, -31600, -31700))
    monkeypatch.setattr(win_editor, "restart_child_presenters", lambda hwnd: kicked)
    redraws = []
    monkeypatch.setattr(rig.win, "RedrawWindow", lambda hwnd, rect, rgn, flags: redraws.append((hwnd, flags)) or 1,
                        raising=False)

    rig.hold._uncloak_editor(700, False, "frame")

    err = capsys.readouterr().err
    assert f"[editor] reveal: kicked {kicked} child presenter(s), redrawn" in err
    assert (note is None) or (note in err)
    assert (note is None) == (kicked > 0)
    assert redraws == [(700, hw.RDW_INVALIDATE | hw.RDW_ALLCHILDREN | hw.RDW_UPDATENOW)]
    assert rig.events[-1] == ("revealed", {"how": "frame", "kicked": kicked})


def test_graph_mode_emits_warning_after_15s_unowned(rig, monkeypatch):
    rig.hold.start()
    _create_and_show(rig, 600, owner=0, rect=(-32000, -32000, -31600, -31700))
    now = [100.0]
    waits = iter([False, False, True])
    monkeypatch.setattr(hw.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(hw, "_client_size", lambda hwnd: (400, 300))

    def wait_step(_t):
        now[0] += 16.0
        return next(waits)

    stop = SimpleNamespace(wait=wait_step)
    hw._watch_editor(stop, graph=True)

    warnings = [e for e in rig.events if e[0] == "warning"]
    assert len(warnings) == 1
    assert warnings[0][1]["hwnd"] == 600
    assert rig.hold.active  # no fallback uncloak in graph mode
    assert rig.win.cloaked[600] is True


def test_held_graph_window_hides_from_taskbar_and_restores_on_frameless_reveal(rig):
    rig.hold.start(forever=False)
    rig.win.add_window(700, owner=0, ex_style=hw.WS_EX_APPWINDOW)
    with rig.hold._lock:
        rig.hold._held.add(700)
    rig.editor.subclass(700)
    rig.editor.hwnd = 700
    rig.hold.on_show(700)

    ex = rig.win.windows[700]["ex_style"]
    assert ex & hw.WS_EX_TOOLWINDOW
    assert not (ex & hw.WS_EX_APPWINDOW)

    # Frameless unowned reveal restores normal taskbar eligibility
    rig.hold.request_reveal("command", frameless=True)
    rig.editor._window_proc(700, hw.REVEAL_MESSAGE, 1, 1)
    ex_after = rig.win.windows[700]["ex_style"]
    assert not (ex_after & hw.WS_EX_TOOLWINDOW)

    # Re-holding while unowned hides from taskbar again even if JUCE re-added WS_EX_APPWINDOW
    rig.win.windows[700]["ex_style"] = hw.WS_EX_APPWINDOW
    rig.hold.hold()
    ex_reheld = rig.win.windows[700]["ex_style"]
    assert ex_reheld & hw.WS_EX_TOOLWINDOW
    assert not (ex_reheld & hw.WS_EX_APPWINDOW)


def test_editor_window_created_offscreen_and_without_ws_visible(monkeypatch):
    created = []
    fake_user32 = SimpleNamespace(
        RegisterClassExW=lambda _wc: 1,
        LoadCursorW=lambda _h, _c: 1,
        CreateWindowExW=lambda ex, cls, title, style, x, y, w, h, parent, menu, inst, lp: (
            created.append((style, x, y, w, h)) or 777
        ),
        AdjustWindowRectEx=lambda rect, style, menu, ex: True,
        SetTimer=lambda hwnd, tid, ms, fn: 1,
    )
    fake_kernel32 = SimpleNamespace(GetModuleHandleW=lambda _n: 1)
    monkeypatch.setattr(win_editor, "user32", fake_user32)
    monkeypatch.setattr(win_editor, "kernel32", fake_kernel32)
    monkeypatch.setattr(win_editor, "_classes", {})
    monkeypatch.setattr(win_editor, "_windows", {})

    win = win_editor.EditorWindow("Test", 500, 318, resizable=False, hidden=True)
    assert win.hwnd == 777
    style, x, y, w, h = created[0]
    assert not (style & win_editor.WS_VISIBLE)
    assert (x, y) == (-32000, -32000)
    assert (w, h) == (500, 318)


def test_vst3_editor_passes_hidden_and_uses_get_size(monkeypatch):
    captured = []

    class FakeWin:
        def __init__(self, title, width, height, resizable, **kwargs):
            captured.append((title, width, height, resizable, kwargs))
            self.hwnd = 888
            self.closed = False

        def dpi_scale(self):
            return 1.0

        def show(self):
            pass

        def destroy(self):
            self.closed = True

    monkeypatch.setattr(vst3_editor.win_editor, "EditorWindow", FakeWin)
    monkeypatch.setattr(vst3_editor, "_ok", lambda r: True)
    monkeypatch.setattr(vst3_editor, "_query", lambda v, iid: 0)
    monkeypatch.setattr(vst3_editor, "_release", lambda ptr: None)

    def fake_method(ptr, slot, *types):
        def call(*args):
            if slot == vst3_abi.SLOT_IEditController_createView:
                return 1234
            if slot == vst3_abi.SLOT_IPlugView_getSize:
                rect = ctypes.cast(args[0], ctypes.POINTER(vst3_abi.ViewRect)).contents
                rect.left, rect.top, rect.right, rect.bottom = 0, 0, 500, 318
            return vst3_abi.kResultOk
        return call

    monkeypatch.setattr(vst3_editor, "_method", fake_method)

    host = vst3_editor.Vst3EditorMixin()
    host._controller = 1
    host.name = "L1 limiter Mono"
    host.hidden_editor = True
    host.editor_hwnd = None
    host._pending_out = {}
    host._pending_lock = threading.Lock()
    host._frame = SimpleNamespace(ptr=99)
    host.main = SimpleNamespace(pump=lambda fn: None)

    host.show_editor(threading.Event())
    assert len(captured) == 1
    title, w, h, _res, kwargs = captured[0]
    assert (title, w, h) == ("L1 limiter Mono", 500, 318)
    assert kwargs["hidden"] is True


def test_windowposchanged_triggers_check_reveal_and_request_hold_posts_to_main_thread(rig):
    rig.hold.start()
    _create_and_show(rig, 700, owner=0, rect=(-32000, -32000, -31600, -31700))
    rig.hold.request_reveal("frame")
    rig.editor._window_proc(700, hw.REVEAL_MESSAGE, 0, 0)
    assert rig.hold.cloaked(700)

    # Frame adopts and sends WM_WINDOWPOSCHANGED without SWP_HIDEWINDOW -> check_reveal() uncloaks.
    rig.win.windows[700]["owner"] = 900
    pos = hw._WINDOWPOS(hwnd=700, insert_after=0, x=10, y=10, cx=400, cy=300, flags=0)
    rig.editor._window_proc(700, hw.WM_WINDOWPOSCHANGED, 0, ctypes.addressof(pos))
    assert not rig.hold.active
    assert rig.win.cloaked[700] is False
    assert rig.events == [("revealed", {"how": "frame", "kicked": 0})]

    # When editor is not in _original, request_hold(main_thread=...) posts hold() to main_thread.
    rig.editor._original.clear()
    posted = []
    rig.hold.request_hold(main_thread=SimpleNamespace(post=posted.append))
    assert len(posted) == 1
    posted[0]()
    assert rig.hold.active and rig.hold.cloaked(700)

