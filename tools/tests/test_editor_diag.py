"""Editor render diagnostics (win_editor.diagnose_editor, host_worker._editor_diag_pass / _schedule_editor_diag).

Everything Win32 is replaced by one in-memory fake, so no real window, DC or module is touched.
"""

import ctypes
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app import host_worker as hw  # noqa: E402
from app.hosting import win_editor  # noqa: E402

DC_BASE, DIB_BASE, MOD_BASE = 0x100000, 0x700000, 0x1000
CHILD_STYLE = 0x50000000  # WS_CHILD | WS_VISIBLE
ROOT_STYLE = 0x16CF0000


class FakeWin:
    """Stands in for win_editor's user32, gdi32, dwmapi, psapi and kernel32 objects."""

    def __init__(self):
        self.windows = {}  # hwnd -> dict(cls, parent, vis, style, ex, size, cloaked, pw, blt)
        self.module_names = []
        self.print_ok = True
        self.created_dcs, self.deleted_dcs = [], []
        self.created_dibs, self.deleted_dibs = [], []
        self.released = []
        self._selected = {}  # memory dc -> dib handle
        self._dibs = {}  # dib handle -> (buffer, width, height)

    def add(self, hwnd, *, parent=0, cls="JuceWindow", vis=True, style=None, ex=0, size=(400, 300),
            cloaked=0, pw=(0, 0, 0), blt=(0, 0, 0)):
        if style is None:
            style = CHILD_STYLE if parent else ROOT_STYLE
        self.windows[hwnd] = dict(cls=cls, parent=parent, vis=vis, style=style, ex=ex, size=size,
                                  cloaked=cloaked, pw=pw, blt=blt)

    def _descendants(self, root):
        out, stack = [], [root]
        while stack:
            cur = stack.pop(0)
            kids = [h for h, w in self.windows.items() if w["parent"] == cur]
            out.extend(kids)
            stack.extend(kids)
        return out

    # user32
    def IsWindow(self, h):
        return int(h) in self.windows

    def IsWindowVisible(self, h):
        return bool(self.windows.get(int(h), {}).get("vis"))

    def IsWindowEnabled(self, h):
        return True

    def EnumChildWindows(self, root, cb, lparam):
        for h in self._descendants(int(root)):
            if not cb(h, lparam):
                break
        return True

    def GetParent(self, h):
        return self.windows.get(int(h), {}).get("parent", 0)

    def GetClassNameW(self, h, buf, n):
        buf.value = self.windows[int(h)]["cls"]
        return len(buf.value)

    def GetClientRect(self, h, ptr):
        w, h_ = self.windows[int(h)]["size"]
        rect = ptr.contents
        rect.left, rect.top, rect.right, rect.bottom = 0, 0, w, h_
        return True

    def GetWindowLongW(self, h, index):
        win = self.windows[int(h)]
        return win["style"] if index == -16 else win["ex"]

    def GetDC(self, h):
        return int(h) + DC_BASE

    def ReleaseDC(self, h, dc):
        self.released.append(dc)
        return 1

    def PrintWindow(self, h, mem_dc, flags):
        if not self.print_ok:
            return 0
        self._fill(mem_dc, self.windows[int(h)]["pw"])
        return 1

    def _fill(self, mem_dc, rgb):
        dib = self._selected.get(mem_dc)
        buf, width, height = self._dibs[dib]
        buf.raw = bytes([rgb[2], rgb[1], rgb[0], 0]) * (width * height)

    # gdi32
    def CreateCompatibleDC(self, dc):
        handle = 0x500000 + len(self.created_dcs)
        self.created_dcs.append(handle)
        return handle

    def CreateDIBSection(self, dc, info_ptr, usage, bits_ptr, section, offset):
        header = info_ptr.contents.bmiHeader
        width, height = header.biWidth, -header.biHeight
        buf = ctypes.create_string_buffer(width * height * 4)
        bits_ptr.contents.value = ctypes.addressof(buf)
        handle = DIB_BASE + len(self.created_dibs)
        self.created_dibs.append(handle)
        self._dibs[handle] = (buf, width, height)
        return handle

    def SelectObject(self, mem_dc, handle):
        self._selected[mem_dc] = handle
        return 0

    def BitBlt(self, dst, x, y, w, h, src, sx, sy, rop):
        self._fill(dst, self.windows[src - DC_BASE]["blt"])
        return 1

    def DeleteObject(self, handle):
        self.deleted_dibs.append(handle)
        return 1

    def DeleteDC(self, dc):
        self.deleted_dcs.append(dc)
        return 1

    # dwmapi
    def DwmGetWindowAttribute(self, h, attr, ptr, size):
        if attr != 14:
            return -1
        ptr.contents.value = self.windows[int(h)]["cloaked"]
        return 0

    # psapi / kernel32
    def GetCurrentProcess(self):
        return -1

    def EnumProcessModules(self, process, arr, size, needed_ptr):
        for i in range(len(self.module_names)):
            arr[i] = MOD_BASE + i
        needed_ptr.contents.value = len(self.module_names) * ctypes.sizeof(ctypes.c_void_p)
        return 1

    def GetModuleBaseNameW(self, process, mod, buf, size):
        name = self.module_names[mod - MOD_BASE]
        buf.value = name
        return len(name)


def _install(monkeypatch, fake):
    for name in ("user32", "gdi32", "dwmapi", "psapi", "kernel32"):
        monkeypatch.setattr(win_editor, name, fake)


def _window_lines(lines):
    return [line for line in lines if line.startswith("[editor] diag win depth=")]


def test_report_covers_tree_modules_pixels_and_verdict(monkeypatch):
    fake = FakeWin()
    fake.add(0x10, size=(400, 300), cls="VEXTPluginEditor", style=ROOT_STYLE, cloaked=0)
    fake.add(0x20, parent=0x10, cls="JUCE_Window", vis=True)
    fake.add(0x30, parent=0x10, cls="Hidden", vis=False)
    fake.add(0x40, parent=0x20, cls="Surface", ex=0x00200000 | 0x80000)
    fake.module_names = ["d3d11.dll", "KERNELBASE.dll", "Qt5Gui.dll"]
    _install(monkeypatch, fake)

    lines = win_editor.diagnose_editor(0x10)

    assert lines and all(line.startswith("[editor] ") for line in lines)
    win = _window_lines(lines)
    assert len(win) == 4
    assert "depth=0 cls=VEXTPluginEditor vis=1" in win[0] and "cloaked=0" in win[0]
    assert "depth=1 cls=JUCE_Window vis=1" in win[1] and "cloaked=n/a" in win[1]
    assert "depth=1 cls=Hidden vis=0" in win[2]
    assert "depth=2 cls=Surface" in win[3] and "flags=noredirection,layered" in win[3]
    assert "style=0x16cf0000" in win[0] and "ex=0x00000000" in win[0]
    assert "size=400x300" in win[0]
    modules = [line for line in lines if "diag modules:" in line][0]
    assert "d3d11.dll" in modules and "Qt5Gui.dll" in modules and "KERNELBASE" not in modules
    pixels = [line for line in lines if "diag pixels" in line][0]
    assert pixels == ("[editor] diag pixels printwindow nonblack=0.0% dom=#000000 | "
                      "bitblt nonblack=0.0% dom=#000000 size=400x300")
    # the "Surface" child is a no-redirection-bitmap (DirectComposition-style) window: the probe can't be trusted
    assert lines[-1] == "[editor] diag verdict: pixel probe unreliable (DirectComposition/Chromium surface)"


def test_black_window_without_visible_child_is_no_render_surface(monkeypatch):
    fake = FakeWin()
    fake.add(0x10, size=(200, 100))
    _install(monkeypatch, fake)
    lines = win_editor.diagnose_editor(0x10)
    assert lines[-1] == "[editor] diag verdict: no render surface"


def test_printwindow_content_is_reported_as_composition_difference(monkeypatch):
    fake = FakeWin()
    fake.add(0x10, size=(200, 100), pw=(200, 30, 30), blt=(0, 0, 0))
    fake.add(0x20, parent=0x10)
    _install(monkeypatch, fake)
    lines = win_editor.diagnose_editor(0x10)
    pixels = [line for line in lines if "diag pixels" in line][0]
    assert "printwindow nonblack=100.0% dom=#c81e1e" in pixels
    assert lines[-1] == ("[editor] diag verdict: plugin paints but composition differs "
                         "(printwindow has content)")


def test_chromium_surface_verdict_says_the_probe_is_unreliable(monkeypatch):
    fake = FakeWin()
    fake.add(0x10, size=(200, 100), cls="VEXTPluginEditor")
    fake.add(0x20, parent=0x10, cls="Chrome_WidgetWin_1", ex=0x00200000)
    _install(monkeypatch, fake)
    lines = win_editor.diagnose_editor(0x10)
    assert lines[-1] == "[editor] diag verdict: pixel probe unreliable (DirectComposition/Chromium surface)"


def test_no_web_surface_keeps_the_black_verdict():
    assert win_editor._verdict(1, (0.0, "#000000"), (0.0, "#000000")) == "plugin paints black (printwindow black)"
    assert win_editor._verdict(1, (0.0, "#000000"), (0.0, "#000000"), True).startswith("pixel probe unreliable")


def test_window_lines_are_capped_at_forty(monkeypatch):
    fake = FakeWin()
    fake.add(0x10, size=(50, 50))
    for i in range(59):
        fake.add(0x100 + i, parent=0x10, size=(10, 10))
    _install(monkeypatch, fake)
    lines = win_editor.diagnose_editor(0x10)
    assert len(_window_lines(lines)) == win_editor.DIAG_MAX_WINDOWS == 40
    assert any("capped: 20 more not shown" in line for line in lines)


def test_pixel_probe_is_capped_and_frees_its_gdi_objects(monkeypatch):
    fake = FakeWin()
    fake.add(0x10, size=(5000, 3000))
    _install(monkeypatch, fake)
    lines = win_editor.diagnose_editor(0x10)
    pixels = [line for line in lines if "diag pixels" in line][0]
    assert pixels.endswith("size=2000x2000")
    assert len(fake.created_dcs) == 2 and sorted(fake.deleted_dcs) == sorted(fake.created_dcs)
    assert len(fake.created_dibs) == 2 and sorted(fake.deleted_dibs) == sorted(fake.created_dibs)
    assert len(fake.released) == 2


def test_failures_are_tolerated_and_reported(monkeypatch):
    fake = FakeWin()
    fake.add(0x10, size=(120, 80))
    fake.add(0x20, parent=0x10)
    fake.print_ok = False
    _install(monkeypatch, fake)

    def boom(*args):
        raise OSError("enum broke")

    monkeypatch.setattr(fake, "EnumChildWindows", boom)
    monkeypatch.setattr(fake, "EnumProcessModules", lambda *a: 0)
    lines = win_editor.diagnose_editor(0x10)  # must not raise
    text = "\n".join(lines)
    assert "window tree failed" in text
    assert "diag modules failed" in text
    assert "printwindow nonblack=n/a dom=n/a" in text
    assert "diag verdict: inconclusive" in text


def test_a_failing_gdi_call_only_costs_that_probe(monkeypatch):
    fake = FakeWin()
    fake.add(0x10, size=(120, 80))
    _install(monkeypatch, fake)

    def no_dc(h):
        raise OSError("no dc")

    monkeypatch.setattr(fake, "GetDC", no_dc)
    lines = win_editor.diagnose_editor(0x10)
    text = "\n".join(lines)
    assert "printwindow nonblack=n/a dom=n/a | bitblt nonblack=n/a dom=n/a" in text
    assert "window tree" not in text
    assert lines[-1].startswith("[editor] diag verdict: inconclusive")


def test_missing_or_gone_window_is_one_line(monkeypatch):
    fake = FakeWin()
    _install(monkeypatch, fake)
    assert win_editor.diagnose_editor(0) == ["[editor] diag: no editor window"]
    assert win_editor.diagnose_editor(0x99) == ["[editor] diag: editor window is gone"]


def test_analyse_counts_non_black_pixels_and_dominant_colour():
    # four 32 bpp BGRA pixels: three black-ish (a channel of 8 still counts as black), one red
    data = bytes([0, 0, 0, 0, 8, 8, 8, 0, 0, 0, 0, 0, 0, 0, 255, 0])
    pct, dom = win_editor._analyse(data, 4, 1)
    assert pct == 25.0
    assert dom == "#000000"


def test_verdict_for_missing_probe_is_inconclusive():
    assert win_editor._verdict(1, None, (0.0, "#000000")).startswith("inconclusive")


def test_pass_prints_tagged_lines_to_stderr(monkeypatch, capsys):
    monkeypatch.setattr(hw, "_user32", SimpleNamespace(IsWindow=lambda h: True))
    monkeypatch.setattr(win_editor, "diagnose_editor", lambda h: ["[editor] diag verdict: x"])
    hw._editor_diag_pass(0x10, "1.5s")
    err = capsys.readouterr().err.splitlines()
    assert err == ["[editor] diag pass 1.5s", "[editor] diag verdict: x"]


def test_pass_skips_a_gone_window(monkeypatch, capsys):
    monkeypatch.setattr(hw, "_user32", SimpleNamespace(IsWindow=lambda h: False))
    called = []
    monkeypatch.setattr(win_editor, "diagnose_editor", lambda h: called.append(h) or [])
    hw._editor_diag_pass(0x10, "4s")
    assert called == [] and capsys.readouterr().err == ""


def test_pass_never_raises(monkeypatch, capsys):
    monkeypatch.setattr(hw, "_user32", SimpleNamespace(IsWindow=lambda h: True))

    def broken(h):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(win_editor, "diagnose_editor", broken)
    hw._editor_diag_pass(0x10, "4s")  # must not raise
    assert "diag pass failed" in capsys.readouterr().err


def test_schedule_starts_two_daemon_timers_after_the_reveal(monkeypatch):
    started = []

    class FakeTimer:
        def __init__(self, delay, fn, args):
            self.delay, self.fn, self.args, self.daemon = delay, fn, args, False

        def start(self):
            started.append(self)

    monkeypatch.setattr(hw.threading, "Timer", FakeTimer)
    hw._schedule_editor_diag(0x10)
    assert [t.delay for t in started] == [1.5, 4.0]
    assert [t.args for t in started] == [(0x10, "1.5s"), (0x10, "4s")]
    assert all(t.daemon and t.fn is hw._editor_diag_pass for t in started)
