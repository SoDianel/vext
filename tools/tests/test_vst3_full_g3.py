"""Tests for VST3 editor hosting (app/hosting/vst3_editor.py):
- Plugin-initiated resizeView: same size -> kResultTrue without onSize; different size -> window resize then one onSize;
  re-entrant resizeView during onSize ignored safely; spec return codes.
- Host-initiated resize: canResize true -> checkSizeConstraint -> onSize(adjusted) -> window sized to adjusted;
  canResize false -> keep plugin's getSize without onSize.
- DPI: setContentScaleFactor before attached, and again on DPI change while attached only when factor changes; on_dpi wired.
- Focus: onFocus(true/false) via on_focus hook; Space-key handling untouched.
- Lifecycle: isPlatformTypeSupported("HWND") & setFrame before attached; close order removed -> setFrame(None) -> release -> destroy
  before controller termination.
"""

import ctypes
import sys
import threading
from ctypes import POINTER, byref, c_char_p, c_double, c_float, c_int16, c_int32, c_uint32, c_uint8, c_void_p
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.hosting import vst3_editor, win_editor  # noqa: E402
from app.hosting.vst3_abi import (  # noqa: E402
    IID_FUnknown,
    IID_IEditController,
    IID_IPlugView,
    IID_IPlugViewContentScaleSupport,
    ViewRect,
    Vst3Error,
    _method,
    kInvalidArgument,
    kNoInterface,
    kNotImplemented,
    kPlatformTypeHWND,
    kResultFalse,
    kResultOk,
    kResultTrue,
)


def hr(value: int) -> int:
    return value & 0xFFFFFFFF


class _ComFake:
    """Builds a static per-class COM vtable (like C++ .rdata) dispatching via `this`."""

    _INSTANCES: dict[int, "_ComFake"] = {}
    _VTABLES: dict[tuple, tuple] = {}

    def __init__(self, iids: tuple[bytes, ...], slots: list[tuple], log: list):
        self._iids = {IID_FUnknown, *iids}
        self.log = log
        self.refcount = 1
        self._handlers = [self._qi, self._add_ref, self._release_ref] + [fn for _, _, fn in slots]
        key = (type(self), tuple((rt, at) for rt, at, _ in slots))
        vt = _ComFake._VTABLES.get(key)
        if vt is None:
            sig_base = [
                (c_int32, (c_void_p, POINTER(c_void_p))),
                (c_uint32, ()),
                (c_uint32, ()),
            ]
            sigs = sig_base + [(rt, at) for rt, at, _ in slots]
            cbs = []
            for idx, (rt, at) in enumerate(sigs):
                def make_trampoline(slot_idx: int):
                    return lambda this, *args: _ComFake._INSTANCES[this]._handlers[slot_idx](*args)

                cbs.append(ctypes.WINFUNCTYPE(rt, c_void_p, *at)(make_trampoline(idx)))
            vtable = (c_void_p * len(cbs))(*[ctypes.cast(cb, c_void_p) for cb in cbs])
            vt = (cbs, vtable)
            _ComFake._VTABLES[key] = vt
        self._vtable = vt[1]
        self._object = (c_void_p * 1)(ctypes.addressof(self._vtable))
        self.ptr = ctypes.addressof(self._object)
        _ComFake._INSTANCES[self.ptr] = self

    def _qi(self, iid, out):
        if iid and bytes(ctypes.string_at(iid, 16)) in self._iids:
            self.refcount += 1
            out[0] = self.ptr
            return kResultOk
        out[0] = None
        return kNoInterface

    def _add_ref(self):
        self.refcount += 1
        return self.refcount

    def _release_ref(self):
        self.refcount -= 1
        return max(0, self.refcount)


class FakeScaleSupport(_ComFake):
    def __init__(self, log: list):
        super().__init__((IID_IPlugViewContentScaleSupport,), [
            (c_int32, (c_float,), self._set_scale),
        ], log)

    def _release_ref(self):
        self.log.append(("scale.release",))
        return super()._release_ref()

    def _set_scale(self, factor: float) -> int:
        self.log.append(("setContentScaleFactor", round(float(factor), 6)))
        return kResultOk


class FakePlugView(_ComFake):
    def __init__(
        self,
        log: list,
        *,
        size=(640, 480),
        resizable=True,
        supports_hwnd=True,
        supports_scale=True,
        attached_result=kResultOk,
        removed_raises=False,
        constraint_fn=None,
        on_size_hook=None,
    ):
        self.size = size
        self.resizable = resizable
        self.supports_hwnd = supports_hwnd
        self.supports_scale = supports_scale
        self.attached_result = attached_result
        self.removed_raises = removed_raises
        self.constraint_fn = constraint_fn
        self.on_size_hook = on_size_hook
        self.frame_ptr = None
        self.scale_support = FakeScaleSupport(log)
        super().__init__((IID_IPlugView,), [
            (c_int32, (c_char_p,), self._is_platform_type_supported),     # 3
            (c_int32, (c_void_p, c_char_p), self._attached),               # 4
            (c_int32, (), self._removed),                                  # 5
            (c_int32, (c_float,), lambda _d: kNotImplemented),             # 6 onWheel
            (c_int32, (c_int16, c_int16, c_int16), lambda *_a: kNotImplemented),  # 7 onKeyDown
            (c_int32, (c_int16, c_int16, c_int16), lambda *_a: kNotImplemented),  # 8 onKeyUp
            (c_int32, (POINTER(ViewRect),), self._get_size),               # 9
            (c_int32, (POINTER(ViewRect),), self._on_size),                # 10
            (c_int32, (c_uint8,), self._on_focus),                        # 11
            (c_int32, (c_void_p,), self._set_frame),                       # 12
            (c_int32, (), self._can_resize),                               # 13
            (c_int32, (POINTER(ViewRect),), self._check_size_constraint),  # 14
        ], log)

    def _qi(self, iid, out):
        if iid and self.supports_scale and bytes(ctypes.string_at(iid, 16)) == IID_IPlugViewContentScaleSupport:
            self.scale_support.refcount += 1
            out[0] = self.scale_support.ptr
            return kResultOk
        return super()._qi(iid, out)

    def _release_ref(self):
        self.log.append(("view.release",))
        return super()._release_ref()

    def _is_platform_type_supported(self, kind) -> int:
        self.log.append(("isPlatformTypeSupported", kind))
        return kResultTrue if (self.supports_hwnd and kind == kPlatformTypeHWND) else kResultFalse

    def _attached(self, parent, kind) -> int:
        self.log.append(("attached", parent, kind))
        return self.attached_result

    def _removed(self) -> int:
        self.log.append(("removed",))
        return kResultFalse if self.removed_raises else kResultTrue

    def _get_size(self, rect) -> int:
        self.log.append(("getSize",))
        if not rect:
            return kInvalidArgument
        rect[0].left, rect[0].top, rect[0].right, rect[0].bottom = 0, 0, self.size[0], self.size[1]
        return kResultTrue

    def _on_size(self, rect) -> int:
        r = rect[0]
        self.log.append(("onSize", (r.left, r.top, r.right, r.bottom)))
        if self.on_size_hook is not None:
            self.on_size_hook(self)
        return kResultTrue

    def _on_focus(self, state: int) -> int:
        self.log.append(("onFocus", bool(state)))
        return kResultTrue

    def _set_frame(self, frame_ptr) -> int:
        self.frame_ptr = frame_ptr
        self.log.append(("setFrame", frame_ptr))
        return kResultTrue

    def _can_resize(self) -> int:
        self.log.append(("canResize",))
        return kResultTrue if self.resizable else kResultFalse

    def _check_size_constraint(self, rect) -> int:
        r = rect[0]
        self.log.append(("checkSizeConstraint", (r.left, r.top, r.right, r.bottom)))
        if self.constraint_fn is not None:
            w, h = self.constraint_fn(r.right - r.left, r.bottom - r.top)
            rect[0].left, rect[0].top, rect[0].right, rect[0].bottom = 0, 0, w, h
        return kResultTrue


class FakeEditController(_ComFake):
    def __init__(self, log: list, view: FakePlugView | None):
        self.view = view
        noop = (c_int32, (), lambda: kResultOk)
        super().__init__((IID_IEditController,), [
            (c_int32, (c_void_p,), lambda _ctx: kResultOk),               # 3 initialize
            (c_int32, (), self._terminate),                                # 4 terminate
            noop, noop, noop, noop, noop, noop, noop, noop, noop, noop,    # 5..14
            (c_int32, (c_uint32, c_double), self._set_param_norm),         # 15
            (c_int32, (c_void_p,), lambda _h: kResultOk),                  # 16 setComponentHandler
            (c_void_p, (c_char_p,), self._create_view),                    # 17 createView
        ], log)

    def _terminate(self) -> int:
        self.log.append(("controller.terminate",))
        return kResultOk

    def _set_param_norm(self, pid, val) -> int:
        self.log.append(("setParamNormalized", int(pid), float(val)))
        return kResultOk

    def _create_view(self, name) -> int | None:
        self.log.append(("createView", name))
        return self.view.ptr if self.view is not None else None


class StubMainThread:
    def __init__(self, log: list):
        self.log = log
        self.thread_id = threading.get_ident()
        self.posted: list = []

    def is_main(self) -> bool:
        return threading.get_ident() == self.thread_id

    def post(self, fn) -> None:
        self.posted.append(fn)

    def pump(self, keep_going) -> None:
        self.log.append(("pump",))
        while keep_going() and self.posted:
            self.posted.pop(0)()


class StubWindow:
    created: list["StubWindow"] = []

    def __init__(self, title, width, height, resizable, on_resized=None, on_idle=None,
                 on_close=None, on_dpi=None, on_focus=None):
        self.title = title
        self.width = width
        self.height = height
        self.resizable = resizable
        self.on_resized = on_resized
        self.on_idle = on_idle
        self.on_close = on_close
        self.on_dpi = on_dpi
        self.on_focus = on_focus
        self.hwnd = 0x123456
        self.closed = False
        self.scale = 1.0
        self.log: list = []
        StubWindow.created.append(self)

    def client_size(self) -> tuple[int, int]:
        return self.width, self.height

    def set_client_size(self, width: int, height: int) -> None:
        self.log.append(("window.set_client_size", width, height))
        self.width, self.height = width, height

    def dpi_scale(self) -> float:
        return self.scale

    def show(self) -> None:
        self.log.append(("window.show",))

    def destroy(self) -> None:
        self.log.append(("window.destroy",))
        self.closed = True

    def simulate_host_resize(self, width: int, height: int) -> None:
        self.width, self.height = width, height
        if self.on_resized:
            accepted = self.on_resized(width, height)
            if accepted and tuple(accepted) != (width, height):
                self.set_client_size(*accepted)

    def simulate_dpi_change(self, scale: float) -> None:
        self.scale = scale
        if self.on_dpi:
            self.on_dpi(self.dpi_scale())

    def simulate_focus(self, has_focus: bool) -> None:
        if self.on_focus:
            self.on_focus(has_focus)


class DummyHost(vst3_editor.Vst3EditorMixin):
    def __init__(self, controller, main, log: list):
        self.name = "TestPlugin"
        self._controller = controller
        self.main = main
        self._pending_out = {}
        self._pending_lock = threading.Lock()
        self.editor_hwnd = None
        self.log = log


def _patch_stub_window(monkeypatch, log: list, initial_scale: float = 1.0):
    StubWindow.created.clear()

    def factory(*args, **kwargs):
        win = StubWindow(*args, **kwargs)
        win.scale = initial_scale
        win.log = log
        return win

    monkeypatch.setattr(vst3_editor.win_editor, "EditorWindow", factory)


def _call_resize_view(frame_ptr: int, view_ptr: int | None, width: int, height: int) -> int:
    rect = ViewRect(0, 0, width, height)
    return _method(frame_ptr, 3, c_int32, c_void_p, POINTER(ViewRect))(view_ptr, byref(rect))


# ---------- 1. Plugin-initiated resizeView ----------

def test_plugin_resize_view_same_size_skips_onsize(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log)
    view = FakePlugView(log, size=(640, 480))
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)
    close_ev = threading.Event()

    def run_inside_pump():
        log.clear()
        res = _call_resize_view(view.frame_ptr, view.ptr, 640, 480)
        assert hr(res) == kResultTrue
        assert log == []
        close_ev.set()

    main.post(run_inside_pump)
    host.show_editor(close_ev)


def test_plugin_resize_view_different_size_resizes_window_then_one_onsize(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log)
    view = FakePlugView(log, size=(640, 480))
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)
    close_ev = threading.Event()

    def run_inside_pump():
        log.clear()
        res = _call_resize_view(view.frame_ptr, view.ptr, 800, 600)
        assert hr(res) == kResultTrue
        assert log == [
            ("window.set_client_size", 800, 600),
            ("onSize", (0, 0, 800, 600)),
        ]
        assert StubWindow.created[0].client_size() == (800, 600)
        close_ev.set()

    main.post(run_inside_pump)
    host.show_editor(close_ev)


def test_plugin_resize_view_reentrancy_during_onsize_ignored(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log)
    reentrant_results = []

    def on_size_hook(v):
        reentrant_results.append(hr(_call_resize_view(v.frame_ptr, v.ptr, 900, 700)))

    view = FakePlugView(log, size=(640, 480), on_size_hook=on_size_hook)
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)
    close_ev = threading.Event()

    def run_inside_pump():
        log.clear()
        reentrant_results.clear()  # the size sent right after the editor opens also reaches the hook
        res = _call_resize_view(view.frame_ptr, view.ptr, 800, 600)
        assert hr(res) == kResultTrue
        assert reentrant_results == [kResultTrue]
        assert log == [
            ("window.set_client_size", 800, 600),
            ("onSize", (0, 0, 800, 600)),
        ]
        assert StubWindow.created[0].client_size() == (800, 600)
        close_ev.set()

    main.post(run_inside_pump)
    host.show_editor(close_ev)


def test_plugin_resize_view_return_codes(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log)
    view = FakePlugView(log, size=(640, 480))
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)
    close_ev = threading.Event()
    captured_frame = []

    def run_inside_pump():
        captured_frame.append(view.frame_ptr)
        rect = ViewRect(0, 0, 700, 500)
        resize = _method(view.frame_ptr, 3, c_int32, c_void_p, POINTER(ViewRect))
        assert hr(resize(None, byref(rect))) == kInvalidArgument
        assert hr(resize(view.ptr, None)) == kInvalidArgument
        assert hr(_call_resize_view(view.frame_ptr, view.ptr, 0, 500)) == kInvalidArgument
        assert hr(_call_resize_view(view.frame_ptr, view.ptr, 500, -10)) == kInvalidArgument
        close_ev.set()

    main.post(run_inside_pump)
    host.show_editor(close_ev)
    # After close, calling resizeView returns kResultFalse
    assert hr(_call_resize_view(captured_frame[0], view.ptr, 700, 500)) == kResultFalse


def test_plugin_resize_view_off_thread_posts_to_main(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log)
    view = FakePlugView(log, size=(640, 480))
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)
    close_ev = threading.Event()
    off_thread_res = []

    def spawn_off_thread():
        log.clear()

        def worker():
            off_thread_res.append(hr(_call_resize_view(view.frame_ptr, view.ptr, 720, 540)))

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        # Not applied yet until main thread runs posted callback
        assert log == []
        assert len(main.posted) == 1
        main.posted.pop(0)()
        assert log == [
            ("window.set_client_size", 720, 540),
            ("onSize", (0, 0, 720, 540)),
        ]
        close_ev.set()

    main.post(spawn_off_thread)
    host.show_editor(close_ev)
    assert off_thread_res == [kResultTrue]


# ---------- 2. Host-initiated resize ----------

def test_host_resize_can_resize_true_constrains_onsize_and_adjusts_window(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log)
    view = FakePlugView(
        log,
        size=(640, 480),
        resizable=True,
        constraint_fn=lambda w, h: (min(w, 800), min(h, 600)),
    )
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)
    close_ev = threading.Event()

    def run_inside_pump():
        log.clear()
        win = StubWindow.created[0]
        win.simulate_host_resize(950, 700)
        assert log == [
            ("canResize",),
            ("checkSizeConstraint", (0, 0, 950, 700)),
            ("onSize", (0, 0, 800, 600)),
            ("window.set_client_size", 800, 600),
        ]
        assert win.client_size() == (800, 600)
        close_ev.set()

    main.post(run_inside_pump)
    host.show_editor(close_ev)


def test_host_resize_can_resize_false_keeps_getsize(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log)
    view = FakePlugView(log, size=(500, 350), resizable=False)
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)
    close_ev = threading.Event()

    def run_inside_pump():
        log.clear()
        win = StubWindow.created[0]
        assert win.on_resized is not None
        win.simulate_host_resize(800, 600)
        assert log == [
            ("canResize",),
            ("getSize",),
            ("window.set_client_size", 500, 350),
        ]
        assert win.client_size() == (500, 350)
        assert not any(entry[0] == "onSize" for entry in log)
        close_ev.set()

    main.post(run_inside_pump)
    host.show_editor(close_ev)


# ---------- 3. DPI ----------

def test_dpi_set_before_attached_and_only_on_change_while_attached(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log, initial_scale=1.25)
    view = FakePlugView(log, size=(640, 480), supports_scale=True)
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)
    close_ev = threading.Event()

    def run_inside_pump():
        # Initial scale applied before attached
        scale_idx = log.index(("setContentScaleFactor", 1.25))
        att_idx = next(i for i, e in enumerate(log) if e[0] == "attached")
        assert scale_idx < att_idx

        win = StubWindow.created[0]
        assert win.on_dpi is not None
        log.clear()

        # Unchanged DPI -> no call
        win.simulate_dpi_change(1.25)
        assert log == []

        # Changed DPI -> one call
        win.simulate_dpi_change(1.5)
        assert log == [("setContentScaleFactor", 1.5), ("scale.release",)]

        # Unchanged at new DPI -> no call
        log.clear()
        win.simulate_dpi_change(1.5)
        assert log == []

        # Changed again -> one call
        win.simulate_dpi_change(2.0)
        assert log == [("setContentScaleFactor", 2.0), ("scale.release",)]
        close_ev.set()

    main.post(run_inside_pump)
    host.show_editor(close_ev)


def test_dpi_without_content_scale_support_is_safe(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log, initial_scale=1.5)
    view = FakePlugView(log, supports_scale=False)
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)
    close_ev = threading.Event()

    def run_inside_pump():
        StubWindow.created[0].simulate_dpi_change(2.0)
        close_ev.set()

    main.post(run_inside_pump)
    host.show_editor(close_ev)
    assert not any(e[0] == "setContentScaleFactor" for e in log)


# ---------- 4. Focus ----------

def test_focus_forwarded_via_on_focus(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log)
    view = FakePlugView(log)
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)
    close_ev = threading.Event()

    def run_inside_pump():
        win = StubWindow.created[0]
        assert win.on_focus is not None
        log.clear()
        win.simulate_focus(True)
        win.simulate_focus(False)
        assert log == [("onFocus", True), ("onFocus", False)]
        close_ev.set()

    main.post(run_inside_pump)
    host.show_editor(close_ev)


# ---------- 5. Lifecycle & Close order ----------

def test_lifecycle_order_open_and_close_before_controller_terminate(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log, initial_scale=1.0)
    view = FakePlugView(log, size=(640, 480))
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)
    close_ev = threading.Event()
    main.post(close_ev.set)

    host.show_editor(close_ev)
    # Simulate controller termination happening right after editor closes
    _method(ctrl.ptr, 4, c_int32)()

    names = [e[0] for e in log]
    assert names == [
        "createView",
        "isPlatformTypeSupported",
        "getSize",
        "canResize",
        "setFrame",
        "setContentScaleFactor",
        "scale.release",
        "attached",
        "window.show",
        "getSize",  # the editor is told its size once it is shown
        "onSize",
        "pump",
        "removed",
        "setFrame",
        "view.release",
        "window.destroy",
        "controller.terminate",
    ]
    # Verify setFrame(frame_ptr) before attached, and setFrame(None) after removed
    set_frames = [e for e in log if e[0] == "setFrame"]
    assert set_frames[0][1] == host._frame.ptr and set_frames[0][1] is not None
    assert set_frames[1][1] is None


def test_platform_not_supported_releases_view_without_attached(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log)
    view = FakePlugView(log, supports_hwnd=False)
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)

    with pytest.raises(Vst3Error, match="Windows"):
        host.show_editor(threading.Event())

    assert [e[0] for e in log] == ["createView", "isPlatformTypeSupported", "view.release"]


def test_attached_failure_skips_removed_but_unframes_releases_and_destroys(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log)
    view = FakePlugView(log, attached_result=kResultFalse)
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)

    with pytest.raises(Vst3Error, match="embed"):
        host.show_editor(threading.Event())

    assert [e[0] for e in log] == [
        "createView",
        "isPlatformTypeSupported",
        "getSize",
        "canResize",
        "setFrame",
        "setContentScaleFactor",
        "scale.release",
        "attached",
        "setFrame",
        "view.release",
        "window.destroy",
    ]
    assert log[-3][1] is None


def test_removed_failure_still_unframes_releases_and_destroys(monkeypatch):
    log = []
    _patch_stub_window(monkeypatch, log)
    view = FakePlugView(log, removed_raises=True)
    ctrl = FakeEditController(log, view)
    main = StubMainThread(log)
    host = DummyHost(ctrl.ptr, main, log)
    close_ev = threading.Event()
    main.post(close_ev.set)

    host.show_editor(close_ev)
    pump_idx = log.index(("pump",))
    assert log[pump_idx + 1:] == [
        ("removed",),
        ("setFrame", None),
        ("view.release",),
        ("window.destroy",),
    ]


def test_real_editor_window_lifecycle_smoke():
    """Smoke test using the real win_editor.MainThread and win_editor.EditorWindow."""
    log = []
    view = FakePlugView(log, size=(320, 240), resizable=True)
    ctrl = FakeEditController(log, view)
    main = win_editor.MainThread()
    host = DummyHost(ctrl.ptr, main, log)
    close_ev = threading.Event()
    main.post(close_ev.set)

    host.show_editor(close_ev)
    assert host.editor_hwnd is None
    names = [e[0] for e in log]
    assert "attached" in names and "removed" in names
    assert names.index("removed") < names.index("view.release")
    set_frames = [e for e in log if e[0] == "setFrame"]
    assert len(set_frames) == 2
    assert set_frames[1][1] is None


# ---------- 6. win_editor.EditorWindow focus & DPI rect adjustment ----------

def _bare_editor_window(hwnd=100, on_focus=None):
    w = win_editor.EditorWindow.__new__(win_editor.EditorWindow)
    w.hwnd = hwnd
    w.closed = False
    w._setting_size = False
    w.on_idle = None
    w.on_resized = None
    w.on_close = None
    w.on_dpi = None
    w.on_focus = on_focus
    return w


def test_win_editor_notice_activate_and_killfocus_child_filter(monkeypatch):
    from types import SimpleNamespace

    focus_events = []
    win = _bare_editor_window(hwnd=100, on_focus=focus_events.append)
    child_hwnd, other_hwnd = 200, 300
    is_child_calls = []

    stub_user32 = SimpleNamespace(
        DefWindowProcW=lambda h, m, wp, lp: 0,
        IsChild=lambda parent, target: is_child_calls.append((parent, target)) or (target == child_hwnd),
    )
    monkeypatch.setattr(win_editor, "user32", stub_user32)

    # Top-level activation (WA_ACTIVE=1, WA_CLICKACTIVE=2) and deactivation (WA_INACTIVE=0)
    win._proc(100, win_editor.WM_ACTIVATE, 1, 0)
    win._proc(100, win_editor.WM_ACTIVATE, 2, 0)
    win._proc(100, win_editor.WM_ACTIVATE, win_editor.WA_INACTIVE, 0)
    assert focus_events == [True, True, False]

    # Clicking into embedded plugin child window sends WM_KILLFOCUS with wparam=child_hwnd -> ignored
    focus_events.clear()
    win._proc(100, win_editor.WM_KILLFOCUS, child_hwnd, 0)
    assert focus_events == []
    assert is_child_calls == [(100, child_hwnd)]

    # Focus moving to a non-child window or NULL -> forwards on_focus(False)
    win._proc(100, win_editor.WM_KILLFOCUS, other_hwnd, 0)
    win._proc(100, win_editor.WM_KILLFOCUS, 0, 0)
    win._proc(100, win_editor.WM_SETFOCUS, 0, 0)
    assert focus_events == [False, False, True]


def test_win_editor_set_client_size_uses_adjust_window_rect_ex_for_dpi(monkeypatch):
    from ctypes import wintypes
    from types import SimpleNamespace

    win = _bare_editor_window(hwnd=100)
    calls = []

    def get_dpi(hwnd):
        calls.append(("GetDpiForWindow", hwnd))
        return 144

    def adjust_dpi(rect_ptr, style, menu, ex_style, dpi):
        r = ctypes.cast(rect_ptr, POINTER(wintypes.RECT)).contents
        r.left -= 8
        r.top -= 30
        r.right += 8
        r.bottom += 8
        calls.append(("AdjustWindowRectExForDpi", style, menu, ex_style, dpi))
        return 1

    def adjust_fallback(rect_ptr, style, menu, ex_style):
        calls.append(("AdjustWindowRectEx", style, menu, ex_style))
        return 1

    def set_pos(hwnd, after, x, y, cx, cy, flags):
        calls.append(("SetWindowPos", hwnd, cx, cy))
        return 1

    stub_user32 = SimpleNamespace(
        GetWindowLongW=lambda hwnd, idx: 0x10CF0000 if idx == win_editor.GWL_STYLE else 0x00000100,
        GetDpiForWindow=get_dpi,
        AdjustWindowRectExForDpi=adjust_dpi,
        AdjustWindowRectEx=adjust_fallback,
        SetWindowPos=set_pos,
    )
    monkeypatch.setattr(win_editor, "user32", stub_user32)

    win.set_client_size(400, 300)
    assert calls == [
        ("GetDpiForWindow", 100),
        ("AdjustWindowRectExForDpi", 0x10CF0000, False, 0x00000100, 144),
        ("SetWindowPos", 100, 416, 338),
    ]


def test_win_editor_set_client_size_falls_back_to_adjust_window_rect_ex(monkeypatch):
    from ctypes import wintypes
    from types import SimpleNamespace

    win = _bare_editor_window(hwnd=100)
    calls = []

    def adjust_fallback(rect_ptr, style, menu, ex_style):
        r = ctypes.cast(rect_ptr, POINTER(wintypes.RECT)).contents
        r.left -= 4
        r.top -= 20
        r.right += 4
        r.bottom += 4
        calls.append(("AdjustWindowRectEx", style, menu, ex_style))
        return 1

    # Case 1: AdjustWindowRectExForDpi missing (pre-Win10 1607)
    stub_pre_1607 = SimpleNamespace(
        GetWindowLongW=lambda hwnd, idx: 0x00CF0000 if idx == win_editor.GWL_STYLE else 0,
        AdjustWindowRectEx=adjust_fallback,
        SetWindowPos=lambda hwnd, after, x, y, cx, cy, flags: calls.append(("SetWindowPos", cx, cy)) or 1,
    )
    monkeypatch.setattr(win_editor, "user32", stub_pre_1607)
    win.set_client_size(320, 240)
    assert calls == [("AdjustWindowRectEx", 0x00CF0000, False, 0), ("SetWindowPos", 328, 264)]

    # Case 2: AdjustWindowRectExForDpi returns 0 -> falls back to AdjustWindowRectEx
    calls.clear()
    stub_dpi_fails = SimpleNamespace(
        GetWindowLongW=lambda hwnd, idx: 0x00CF0000 if idx == win_editor.GWL_STYLE else 0,
        GetDpiForWindow=lambda hwnd: 96,
        AdjustWindowRectExForDpi=lambda *a: calls.append(("AdjustWindowRectExForDpi",)) or 0,
        AdjustWindowRectEx=adjust_fallback,
        SetWindowPos=lambda hwnd, after, x, y, cx, cy, flags: calls.append(("SetWindowPos", cx, cy)) or 1,
    )
    monkeypatch.setattr(win_editor, "user32", stub_dpi_fails)
    win.set_client_size(320, 240)
    assert calls == [
        ("AdjustWindowRectExForDpi",),
        ("AdjustWindowRectEx", 0x00CF0000, False, 0),
        ("SetWindowPos", 328, 264),
    ]

