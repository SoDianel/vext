"""Plugin dialogs (login/registration windows, alerts, popups, file choosers) must stay
visible and above the editor: _Hold's reveal-time uncloak of stray held windows, and the
lightweight post-reveal CBT hook that makes the editor the owner of new unowned top-levels."""

import ctypes
import json
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app import host_worker as hw  # noqa: E402

ED, STRAY, HIDDEN, DEAD, CHILD_STRAY = 101, 202, 203, 204, 205


class FakeUser32:
    """The user32 calls _Hold's reveal-time cleanup and create hook make."""

    def __init__(self):
        self.visible = {}
        self.owner = {}
        self.style = {}
        self.message_only = set()
        self.hooks = {}
        self.unhooked = []
        self.thread = 77
        self.procs = {}
        self.called = []

    def IsWindow(self, hwnd):
        return int(hwnd) in self.visible or int(hwnd) == ED

    def IsWindowVisible(self, hwnd):
        return self.visible.get(int(hwnd), False)

    def GetParent(self, hwnd):
        return hw.HWND_MESSAGE if int(hwnd) in self.message_only else 0

    def GetWindow(self, hwnd, cmd):
        return self.owner.get(int(hwnd), 0)

    def GetWindowThreadProcessId(self, hwnd, pid_ptr):
        return self.thread

    def SetWindowsHookExW(self, kind, proc, hmod, tid):
        self.hooks[tid] = proc
        return 4242

    def UnhookWindowsHookEx(self, hook):
        self.unhooked.append(hook)
        return True

    def CallNextHookEx(self, *args):
        return 0

    def CallWindowProcW(self, original, hwnd, msg, wparam, lparam):
        self.called.append((original, int(hwnd), msg))
        return 0

    def DefWindowProcW(self, *args):
        return 0


@pytest.fixture
def stub(monkeypatch):
    fake = FakeUser32()
    cloaks = []
    monkeypatch.setattr(hw, "_user32", fake)
    monkeypatch.setattr(hw, "_cloak", lambda h, on: cloaks.append((int(h), bool(on))) or True)
    monkeypatch.setattr(hw, "_get_window_long", lambda h, idx: (
        fake.style.get(int(h), 0) if idx == hw.GWL_STYLE else fake.procs.get(int(h), 0xBEEF) if idx == hw.GWLP_WNDPROC else 0))

    def set_long(h, idx, val):
        if idx == hw.GWLP_HWNDPARENT:
            fake.owner[int(h)] = int(val)
        elif idx == hw.GWLP_WNDPROC:
            fake.procs[int(h)] = val.value if isinstance(val, ctypes.c_void_p) else int(val)
        return 0
    monkeypatch.setattr(hw, "_set_window_long", set_long)
    monkeypatch.setattr(hw, "_window_owner", lambda h: fake.owner.get(int(h), 0))
    hold = hw._Hold()
    monkeypatch.setattr(hw, "_hold", hold)
    monkeypatch.setattr(hw, "_editor", SimpleNamespace(hwnd=ED, owner=None, unsubclass_others=lambda: None))
    monkeypatch.setattr(hw, "emit", lambda *a, **k: None)
    return SimpleNamespace(win=fake, hold=hold, cloaks=cloaks)


# (a) reveal-time uncloak ---------------------------------------------------------------------

def _hold_windows(stub, *hwnds):
    stub.hold.active = True
    for h in hwnds:
        stub.hold._held.add(h)
        stub.hold._cloaked.add(h)


def test_reveal_uncloaks_visible_unowned_stray_and_makes_editor_its_owner(stub):
    stub.win.visible.update({ED: True, STRAY: True})
    _hold_windows(stub, ED, STRAY)
    stub.hold._uncloak_editor(ED, False, "frame")
    assert stub.win.owner[STRAY] == ED
    assert (STRAY, False) in stub.cloaks and (ED, False) in stub.cloaks
    assert not stub.hold._cloaked
    assert stub.hold.revealed.is_set()


def test_reveal_keeps_explicit_owner_and_skips_children(stub):
    stub.win.visible.update({ED: True, STRAY: True, CHILD_STRAY: True})
    stub.win.owner[STRAY] = 999  # a window that already has an owner
    stub.win.style[CHILD_STRAY] = hw.WS_CHILD
    _hold_windows(stub, ED, STRAY, CHILD_STRAY)
    stub.hold._uncloak_editor(ED, False, "frame")
    assert stub.win.owner[STRAY] == 999
    assert CHILD_STRAY not in stub.win.owner
    assert not stub.hold._cloaked
    assert (STRAY, False) in stub.cloaks and (CHILD_STRAY, False) in stub.cloaks


def test_reveal_uncloaks_and_forgets_hidden_and_destroyed_windows(stub):
    stub.win.visible.update({ED: True, HIDDEN: False})
    _hold_windows(stub, ED, HIDDEN, DEAD)
    stub.hold._uncloak_editor(ED, False, "frame")
    assert (HIDDEN, False) in stub.cloaks
    assert HIDDEN not in stub.win.owner  # hidden: no owner change
    assert not stub.hold._cloaked
    assert HIDDEN not in stub.hold._held and DEAD not in stub.hold._held


def test_reveal_leaves_message_only_window_unowned(stub):
    stub.win.visible[STRAY] = True
    stub.win.message_only.add(STRAY)
    _hold_windows(stub, STRAY)
    stub.hold._release_strays(ED)
    assert STRAY not in stub.win.owner
    assert not stub.hold._cloaked


def test_reveal_installs_lightweight_hook_on_the_editor_thread(stub):
    stub.win.visible[ED] = True
    _hold_windows(stub, ED)
    stub.hold._uncloak_editor(ED, False, "frame")
    assert stub.hold._own_hook == 4242 and 77 in stub.win.hooks
    stub.hold.stop_own_hook()
    assert stub.win.unhooked == [4242] and stub.hold._own_hook is None


def test_capture_mode_gets_no_lightweight_hook_and_keeps_cloaks(stub):
    stub.win.visible[ED] = True
    _hold_windows(stub, ED)
    stub.hold.forever = True
    stub.hold._uncloak_editor(ED, False, "frame")  # returns early, as before
    stub.hold._start_own_hook(ED)
    assert stub.hold._own_hook is None and not stub.win.hooks
    assert stub.hold._cloaked == {ED}
    assert not stub.cloaks


# (b) create-hook logic -----------------------------------------------------------------------

def _cs(style=0, parent=0, cls="JUCE_abc"):
    return SimpleNamespace(style=style, hwndParent=parent, lpszClass=cls)


def _ours(stub):
    return ctypes.cast(stub.hold._own_wp, ctypes.c_void_p).value


def test_create_hook_flags_unowned_top_level_and_first_message_sets_the_owner(stub):
    assert stub.hold._own_new_window(_cs(), 300)
    assert stub.win.procs[300] == _ours(stub) and stub.hold._own_pending == {300: 0xBEEF}
    stub.hold._own_window_proc(300, 0x81, 0, 0)
    assert stub.win.owner[300] == ED
    assert stub.win.procs[300] == 0xBEEF and not stub.hold._own_pending  # taken out again
    assert stub.win.called == [(0xBEEF, 300, 0x81)]


def test_first_message_keeps_a_procedure_the_plugin_installed_meanwhile(stub):
    stub.hold._own_new_window(_cs(), 300)
    stub.win.procs[300] = 0xCAFE
    stub.hold._own_window_proc(300, 0x81, 0, 0)
    assert stub.win.procs[300] == 0xCAFE and stub.win.owner[300] == ED


def test_first_message_does_not_override_an_owner_set_in_between(stub):
    stub.hold._own_new_window(_cs(), 300)
    stub.win.owner[300] = 555
    stub.hold._own_window_proc(300, 0x81, 0, 0)
    assert stub.win.owner[300] == 555


def test_create_hook_owns_menus_and_atom_classes(stub):
    for n, cls in enumerate(("#32768", 0x8000)):
        assert stub.hold._own_new_window(_cs(cls=cls), 300 + n)


@pytest.mark.parametrize("cs", [
    _cs(style=hw.WS_CHILD, parent=ED),
    _cs(style=hw.WS_CHILD),
    _cs(parent=hw.HWND_MESSAGE),
    _cs(parent=555),
    _cs(cls="tooltips_class32"),
], ids=["child-of-editor", "child", "message-only", "explicit-owner", "tooltip"])
def test_create_hook_leaves_other_windows_alone(stub, cs):
    assert not stub.hold._own_new_window(cs, 300)
    assert 300 not in stub.win.procs and not stub.hold._own_pending


def test_create_hook_ignores_the_editor_itself_and_a_gone_editor(stub):
    assert not stub.hold._own_new_window(_cs(), ED)
    stub.hold._editor_hwnd = lambda: 9999  # no such window
    assert not stub.hold._own_new_window(_cs(), 300)


def test_create_hook_is_off_in_capture_mode(stub):
    stub.hold.forever = True
    ptr = ctypes.pointer(hw._CREATESTRUCTW())
    wnd = hw._CbtCreateWndW(ptr, None)
    stub.hold._on_own_cbt(hw.HCBT_CREATEWND, 300, ctypes.addressof(wnd))
    assert 300 not in stub.win.procs


def test_create_hook_callback_reads_the_real_struct(stub):
    ptr = ctypes.pointer(hw._CREATESTRUCTW())
    wnd = hw._CbtCreateWndW(ptr, None)
    stub.hold._on_own_cbt(hw.HCBT_CREATEWND, 300, ctypes.addressof(wnd))
    assert stub.win.procs[300] == _ours(stub)


def test_create_hook_callback_handles_intatom_lpszclass_without_crash(stub):
    # Regression for IK Multimedia / Bass One 0xc000041d in _ctypes.pyd: Win32 passes
    # MAKEINTATOM (<= 0xFFFF, e.g. 0x8000 for popup menus) in CREATESTRUCTW.lpszClass.
    raw = hw._CREATESTRUCTW(lpszClass=0x8000, lpszName=0xFFFF)
    ptr = ctypes.pointer(raw)
    wnd = hw._CbtCreateWndW(ptr, None)
    stub.hold._on_own_cbt(hw.HCBT_CREATEWND, 301, ctypes.addressof(wnd))
    assert stub.win.procs[301] == _ours(stub)


# (c) real Win32, off-screen, in a subprocess ---------------------------------------------------

REAL_SCRIPT = textwrap.dedent(r'''
    import ctypes, json, queue, sys, threading
    from ctypes import wintypes
    sys.path.insert(0, sys.argv[1])
    from app import host_worker as hw
    hw.emit = lambda *a, **k: None
    u = ctypes.WinDLL("user32", use_last_error=True)
    dwm = ctypes.WinDLL("dwmapi")
    u.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU,
        wintypes.HINSTANCE, wintypes.LPVOID]
    u.CreateWindowExW.restype = wintypes.HWND
    u.DestroyWindow.argtypes = [wintypes.HWND]
    u.IsWindow.argtypes = [wintypes.HWND]
    u.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    u.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u.PeekMessageW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
    dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    WS_POPUP, WS_CHILD, WS_OVERLAPPED, SW_SHOWNA = 0x80000000, 0x40000000, 0xCF0000, 8
    HWND_MESSAGE = wintypes.HWND(-3)
    OFF = -32000

    jobs = queue.Queue()
    stop = threading.Event()
    def loop():
        msg = wintypes.MSG()
        while not stop.is_set():
            while u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                u.TranslateMessage(ctypes.byref(msg)); u.DispatchMessageW(ctypes.byref(msg))
            try:
                fn, box = jobs.get(timeout=0.005)
            except queue.Empty:
                continue
            try:
                box.append(("ok", fn()))
            except BaseException as exc:
                box.append(("err", repr(exc)))
            box.append(None)
    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    def call(fn):
        box = []
        jobs.put((fn, box))
        while not box or box[-1] is not None:
            threading.Event().wait(0.005)
        kind, value = box[0]
        if kind == "err":
            raise RuntimeError(value)
        return value

    made = []
    def make(style, owner=None, cls="STATIC", show=False):
        h = u.CreateWindowExW(0x80, cls, "t", style, OFF, OFF, 200, 100, owner, None, None, None)
        assert h, ctypes.get_last_error()
        made.append(h)
        if show:
            u.ShowWindow(h, SW_SHOWNA)
        return h
    def owner(h):
        return u.GetWindow(h, 4) or 0
    def cloaked(h):
        v = wintypes.DWORD(0)
        assert dwm.DwmGetWindowAttribute(h, 14, ctypes.byref(v), 4) == 0
        return v.value

    out = {}
    hw._editor = hw._Editor()
    hw._hold = hold = hw._Hold()

    # Phase 1 (A): hold active, an unowned popup shown while holding gets cloaked; the reveal frees it.
    call(hold.start)
    assert hold.active
    frame = call(lambda: make(WS_POPUP))          # created while holding, never shown: the frame stand-in
    ed = call(lambda: make(WS_OVERLAPPED, owner=frame, show=True))
    hw._editor.hwnd = ed
    popup = call(lambda: make(WS_POPUP, show=True))
    assert hold.cloaked(ed) and hold.cloaked(popup)
    assert cloaked(ed) != 0 and cloaked(popup) != 0
    call(lambda: hold.reveal("frame"))
    assert hold.revealed.is_set() and not hold.active
    assert cloaked(ed) == 0 and cloaked(popup) == 0, (cloaked(ed), cloaked(popup))
    assert owner(popup) == ed, (owner(popup), ed)
    assert not hold._cloaked

    # Phase 2 (B): the lightweight hook is on the editor's thread now.
    assert hold._own_hook
    p2 = call(lambda: make(WS_POPUP))
    assert owner(p2) == ed and cloaked(p2) == 0, (owner(p2), ed)
    assert u.GetWindowLongPtrW(p2, -4) != ctypes.cast(hold._own_wp, ctypes.c_void_p).value  # took itself out
    child = call(lambda: make(WS_CHILD, owner=ed))
    assert owner(child) == 0 and u.GetParent(child) == ed
    explicit = call(lambda: make(WS_POPUP, owner=frame))
    assert owner(explicit) == frame
    msgonly = call(lambda: make(WS_POPUP, owner=HWND_MESSAGE))
    assert owner(msgonly) == 0
    tip = call(lambda: make(WS_POPUP, cls="tooltips_class32"))
    assert owner(tip) == 0  # tooltips are left alone
    # Real Win32 integer atom class (0x8000 = #32768 popup menu) must not crash _ctypes!
    atom_win = call(lambda: u.CreateWindowExW(
        0x08000000, ctypes.cast(0x8000, wintypes.LPCWSTR), None, WS_POPUP, OFF, OFF, 80, 60, None, None, None, None))
    assert atom_win
    made.append(atom_win)
    call(hold.stop_own_hook)
    p3 = call(lambda: make(WS_POPUP))
    assert owner(p3) == 0

    # Phase 3: the hook straight on a plain editor, no hold at all.
    hw._hold = h2 = hw._Hold()
    ed2 = call(lambda: make(WS_OVERLAPPED))
    hw._editor.hwnd = ed2
    call(lambda: h2._start_own_hook(ed2))
    p4 = call(lambda: make(WS_POPUP))
    assert owner(p4) == ed2
    call(h2.stop_own_hook)

    # Phase 4: capture mode (forever) gets no lightweight hook.
    hw._hold = h3 = hw._Hold()
    call(lambda: h3.start(forever=True))
    call(lambda: h3._start_own_hook(ed2))
    assert h3._own_hook is None
    call(lambda: u.UnhookWindowsHookEx(h3._hook))
    h3._hook = None

    def cleanup():
        for h in reversed(made):
            if u.IsWindow(h):
                u.DestroyWindow(h)
    call(cleanup)
    stop.set()
    out["ok"] = True
    print("RESULT" + json.dumps(out))
''')


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 only")
def test_real_windows_cloaked_stray_is_freed_and_new_popups_are_owned(tmp_path):
    script = tmp_path / "real_dialogs.py"
    script.write_text(REAL_SCRIPT, encoding="utf-8")
    done = subprocess.run([sys.executable, str(script), str(ROOT)], capture_output=True, text=True, timeout=90)
    assert done.returncode == 0, done.stdout + done.stderr
    line = next(ln for ln in done.stdout.splitlines() if ln.startswith("RESULT"))
    assert json.loads(line[6:])["ok"]
