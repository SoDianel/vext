"""The VST3 editor for VEXT's native VST3 host (app/hosting/vst3.py): the plugin's
IPlugView embedded in a VEXT window (win_editor.EditorWindow), with DPI content
scale, resize handling, and a 20 ms idle tick that pushes the plugin's output
parameter changes (meters) into its controller.

Call sequence follows Steinberg's IPlugView / IPlugFrame workflow:
isPlatformTypeSupported("HWND"), getSize, canResize, setFrame(frame),
setContentScaleFactor, attached, pump, then removed, setFrame(None), release, destroy.

Threading: everything here runs on the worker's main thread (the thread that
loaded the plugin and runs the message loop), except `_request_size`, which
may be called from any thread and posts to the main thread when needed.
"""

import sys
import threading
from ctypes import POINTER, byref, c_char_p, c_double, c_float, c_int32, c_uint8, c_uint32, c_void_p

from app.hosting import win_editor
from app.hosting.vst3_abi import (
    IID_IPlugViewContentScaleSupport,
    SLOT_IEditController_createView,
    SLOT_IEditController_setParamNormalized,
    SLOT_IPlugViewContentScaleSupport_setContentScaleFactor,
    SLOT_IPlugView_attached,
    SLOT_IPlugView_canResize,
    SLOT_IPlugView_checkSizeConstraint,
    SLOT_IPlugView_getSize,
    SLOT_IPlugView_isPlatformTypeSupported,
    SLOT_IPlugView_onFocus,
    SLOT_IPlugView_onSize,
    SLOT_IPlugView_removed,
    SLOT_IPlugView_setFrame,
    ViewRect,
    Vst3Error,
    _method,
    _query,
    _release,
    kInvalidArgument,
    kPlatformTypeHWND,
    kResultFalse,
    kResultOk,
    kResultTrue,
)
from app.hosting.vst3_objects import PlugFrame


def _ok(result: int) -> bool:
    return (result & 0xFFFFFFFF) == kResultOk


class _EditorPlugFrame(PlugFrame):
    """IPlugFrame that validates resizeView arguments and forwards the handler's tresult."""

    def _resize(self, _t, view, rect) -> int:
        if not view or not rect:
            return kInvalidArgument
        r = rect[0]
        width, height = int(r.right - r.left), int(r.bottom - r.top)
        if width <= 0 or height <= 0:
            return kInvalidArgument
        result = self._on_resize(width, height)
        return kResultTrue if result is None else int(result)


class Vst3EditorMixin:
    """Editor methods for the native VST3 plugin class (Chunk C1).

    Required on `self`, supplied by the class that uses this mixin (not defined here):
      main (win_editor.MainThread), name (str), _controller (IEditController pointer or None),
      _pending_out (dict {param_id: normalized value}), _pending_lock (threading.Lock),
      editor_hwnd (int or None).
    `show_editor` sets `_window`, `_view` and `_frame` itself; they are read with getattr
    so the using class need not initialise them.

    Vienna Ensemble-class plugins may block in `getSize` / `createView`: the plugin starts
    its own server process and waits for it on a socket. This code intentionally does NOT
    add a timeout around those calls. While it is in progress the worker's own frame and
    UI already show an editor window that has not been revealed yet, so the user sees
    progress rather than a silent failure.
    """

    # ---- editor ----

    def _request_size(self, width: int, height: int) -> int:
        """Handles IPlugFrame::resizeView on the main thread (posts when called off-thread)."""
        window = getattr(self, "_window", None)
        view = getattr(self, "_view", None)
        if window is None or view is None or getattr(window, "closed", False):
            return kResultFalse
        if width <= 0 or height <= 0:
            return kInvalidArgument

        def apply() -> int:
            return self._apply_plugin_resize(int(width), int(height))

        if self.main.is_main():
            return apply()
        self.main.post(apply)
        return kResultTrue

    def _apply_plugin_resize(self, width: int, height: int) -> int:
        """Resizes the host window first, then notifies the view via onSize exactly once."""
        window = getattr(self, "_window", None)
        view = getattr(self, "_view", None)
        if window is None or view is None or getattr(window, "closed", False):
            return kResultFalse
        if getattr(self, "_resizing", False):
            return kResultTrue  # ignore re-entrant resizeView emitted during onSize
        if window.client_size() == (width, height):
            return kResultTrue
        self._resizing = True
        try:
            window.set_client_size(width, height)
            rect = ViewRect(0, 0, width, height)
            _method(view, SLOT_IPlugView_onSize, c_int32, POINTER(ViewRect))(byref(rect))
            return kResultTrue
        finally:
            self._resizing = False

    def _create_plug_view(self) -> tuple[int, int, int, bool]:
        """Creates the IPlugView, verifies HWND support, and reads initial size and resizability."""
        view = _method(self._controller, SLOT_IEditController_createView, c_void_p, c_char_p)(b"editor")
        if not view:
            raise Vst3Error("the plugin couldn't create its editor")
        try:
            if not _ok(_method(view, SLOT_IPlugView_isPlatformTypeSupported, c_int32, c_char_p)(kPlatformTypeHWND)):
                raise Vst3Error("the plugin's editor doesn't support Windows windows")
            rect = ViewRect()
            width, height = 640, 480
            if _ok(_method(view, SLOT_IPlugView_getSize, c_int32, POINTER(ViewRect))(byref(rect))):
                w, h = rect.right - rect.left, rect.bottom - rect.top
                if w > 0 and h > 0:
                    width, height = w, h
            resizable = _ok(_method(view, SLOT_IPlugView_canResize, c_int32)())
            return view, width, height, resizable
        except Exception:
            _release(view)
            raise

    def show_editor(self, close_event: threading.Event) -> None:
        """Opens the editor embedded in a VEXT window and runs the message loop
        (main thread) until `close_event` is set or the window is closed."""
        if not self._controller:
            raise Vst3Error("this plugin has no editor")
        view, width, height, resizable = self._create_plug_view()
        self._view = view
        self._attached = False
        self._frame_set = False
        self._content_scale = None
        self._resizing = False
        self._fallback_size = (width, height)
        try:
            # Always hook on_resized so non-resizable views also snap back to getSize if the shell resizes them.
            extra = {"hidden": True} if getattr(self, "hidden_editor", False) else {}
            window = win_editor.EditorWindow(
                self.name, width, height, resizable,
                on_resized=self._on_resized,
                on_idle=self._editor_idle,
                on_close=close_event.set,
                on_dpi=self._on_dpi_changed,
                on_focus=self._on_focus,
                **extra,
            )
            self._window = window
            if getattr(self, "_frame", None) is None:
                self._frame = _EditorPlugFrame(self._request_size)
            _method(view, SLOT_IPlugView_setFrame, c_int32, c_void_p)(self._frame.ptr)
            self._frame_set = True
            self._apply_content_scale(view, window)
            if not _ok(_method(view, SLOT_IPlugView_attached, c_int32, c_void_p, c_char_p)(
                    window.hwnd, kPlatformTypeHWND)):
                raise Vst3Error("the plugin couldn't embed its editor")
            self._attached = True
            window.show()
            self._send_initial_size(view, width, height)
            self.editor_hwnd = int(window.hwnd)
            self.main.pump(lambda: not close_event.is_set() and not window.closed)
        finally:
            self.editor_hwnd = None
            self._teardown_view()

    def _send_initial_size(self, view, width: int, height: int) -> None:
        """Once attached and shown, tells the view its size with one IPlugView::onSize (the view's
        getSize, else the size the window was made at). Some editors stay black until they hear it.
        Never early-returns on an unchanged size and never fails the open: a refusal is only logged."""
        name = getattr(self, "name", "?")
        try:
            rect = ViewRect()
            if _ok(_method(view, SLOT_IPlugView_getSize, c_int32, POINTER(ViewRect))(byref(rect))):
                w, h = rect.right - rect.left, rect.bottom - rect.top
                if w > 0 and h > 0:
                    width, height = w, h
            rect = ViewRect(0, 0, int(width), int(height))
            self._resizing = True
            try:
                result = _method(view, SLOT_IPlugView_onSize, c_int32, POINTER(ViewRect))(byref(rect))
            finally:
                self._resizing = False
            if not _ok(result):
                print(f"[vst3] initial onSize for {name}: {int(result) & 0xFFFFFFFF:#x}", file=sys.stderr, flush=True)
        except Exception as exc:  # noqa: BLE001 - a plugin that rejects the size must not fail the open
            print(f"[vst3] initial onSize for {name}: {exc!r}", file=sys.stderr, flush=True)

    @staticmethod
    def _best_effort(fn) -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001 - teardown must complete all steps
            pass

    def _teardown_view(self) -> None:
        """Detaches, detaches frame, releases the IPlugView, and destroys the host window in spec order."""
        view = getattr(self, "_view", None)
        window = getattr(self, "_window", None)
        if view is not None:
            if getattr(self, "_attached", False):
                self._best_effort(lambda: _method(view, SLOT_IPlugView_removed, c_int32)())
                self._attached = False
            if getattr(self, "_frame_set", False):
                self._best_effort(lambda: _method(view, SLOT_IPlugView_setFrame, c_int32, c_void_p)(None))
                self._frame_set = False
            self._best_effort(lambda: _release(view))
            self._view = None
        self._content_scale = None
        self._resizing = False
        if window is not None:
            self._best_effort(window.destroy)
            self._window = None

    def _on_dpi_changed(self, scale: float) -> None:
        """The window moved to a monitor with another DPI while attached: tell the view if the factor changed."""
        view = getattr(self, "_view", None)
        if view is None or not getattr(self, "_attached", True):
            return
        factor = float(scale)
        if factor <= 0.0 or factor == getattr(self, "_content_scale", None):
            return
        self._set_content_scale(view, factor)
        self._content_scale = factor

    def _on_focus(self, has_focus: bool) -> None:
        """IPlugView::onFocus, so the plugin gets its keyboard commands without stealing Space."""
        view = getattr(self, "_view", None)
        if view is None or not getattr(self, "_attached", True):
            return
        try:
            _method(view, SLOT_IPlugView_onFocus, c_int32, c_uint8)(1 if has_focus else 0)
        except Exception:  # noqa: BLE001 - a focus notice is never worth an error
            pass

    def _apply_content_scale(self, view, window) -> None:
        """Before `attached`: if the view supports IPlugViewContentScaleSupport, tell it the
        window's DPI scale (the worker is per-monitor DPI aware, set in host_worker._prepare)."""
        factor = float(window.dpi_scale())
        if factor <= 0.0:
            factor = 1.0
        self._set_content_scale(view, factor)
        self._content_scale = factor

    @staticmethod
    def _set_content_scale(view, factor: float) -> None:
        scale = _query(view, IID_IPlugViewContentScaleSupport)
        if not scale:
            return
        try:
            _method(scale, SLOT_IPlugViewContentScaleSupport_setContentScaleFactor, c_int32, c_float)(float(factor))
        finally:
            _release(scale)

    def _on_resized(self, width: int, height: int) -> tuple[int, int]:
        """Host-initiated resize: constrain and notify when resizable, else keep getSize."""
        view = getattr(self, "_view", None)
        if view is None or not getattr(self, "_attached", True) or getattr(self, "_resizing", False):
            return width, height
        if not _ok(_method(view, SLOT_IPlugView_canResize, c_int32)()):
            return self._fixed_view_size(view, width, height)
        rect = ViewRect(0, 0, int(width), int(height))
        _method(view, SLOT_IPlugView_checkSizeConstraint, c_int32, POINTER(ViewRect))(byref(rect))
        adj_w, adj_h = rect.right - rect.left, rect.bottom - rect.top
        if adj_w <= 0 or adj_h <= 0:
            adj_w, adj_h = int(width), int(height)
        adjusted = ViewRect(0, 0, adj_w, adj_h)
        self._resizing = True
        try:
            _method(view, SLOT_IPlugView_onSize, c_int32, POINTER(ViewRect))(byref(adjusted))
        finally:
            self._resizing = False
        return adj_w, adj_h

    def _fixed_view_size(self, view, width: int, height: int) -> tuple[int, int]:
        """Returns the plugin's getSize when canResize is false, so EditorWindow snaps back."""
        rect = ViewRect()
        if _ok(_method(view, SLOT_IPlugView_getSize, c_int32, POINTER(ViewRect))(byref(rect))):
            w, h = rect.right - rect.left, rect.bottom - rect.top
            if w > 0 and h > 0:
                return w, h
        return getattr(self, "_fallback_size", (width, height))

    def _editor_idle(self) -> None:
        """The editor's 20 ms idle tick (main thread). Flushes the plugin's output parameter
        changes (`_pending_out`, filled by the render thread) into the controller with
        IEditController::setParamNormalized (slot 15)."""
        controller = self._controller
        if not controller:
            return
        with self._pending_lock:
            if not self._pending_out:
                return
            items = list(self._pending_out.items())
            self._pending_out.clear()
        set_param = _method(controller, SLOT_IEditController_setParamNormalized, c_int32, c_uint32, c_double)
        for param_id, value in items:
            set_param(int(param_id), float(value))
