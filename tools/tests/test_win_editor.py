from pathlib import Path
import sys
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.hosting import win_editor as editor


def test_proc_resize_guards_close_and_destroy(monkeypatch):
    window = editor.EditorWindow.__new__(editor.EditorWindow)
    window._setting_size = False
    window.on_idle = Mock()
    window.on_resized = Mock(return_value=(200, 100))
    window.on_close = Mock()
    window.set_client_size = Mock()
    window.destroy = Mock()
    user = Mock()
    user.DefWindowProcW.return_value = 77
    monkeypatch.setattr(editor, 'user32', user)
    monkeypatch.setattr(editor, '_windows', {123: window})
    assert window._proc(123, editor.WM_TIMER, editor.IDLE_TIMER, 0) == 0
    window.on_idle.assert_called_once()
    window._proc(123, editor.WM_SIZE, 0, (50 << 16) | 100)
    window.set_client_size.assert_called_once_with(200, 100)
    assert window._proc(123, editor.WM_SIZE, editor.SIZE_MINIMIZED, 0) == 77
    window._proc(123, editor.WM_CLOSE, 0, 0)
    window.on_close.assert_called_once()
    window.on_close = None
    window._proc(123, editor.WM_CLOSE, 0, 0)
    window.destroy.assert_called_once()
    window._proc(123, editor.WM_DESTROY, 0, 0)
    assert window.closed and not editor._windows
    user.KillTimer.assert_called_once_with(123, editor.IDLE_TIMER)


def _make_window(monkeypatch, hidden, precloak):
    dwm = Mock()
    user = Mock()
    user.CreateWindowExW.return_value = 77
    user.GetWindowLongW.return_value = 0
    user.AdjustWindowRectEx.return_value = 1
    monkeypatch.setattr(editor, 'user32', user)
    monkeypatch.setattr(editor, 'kernel32', Mock())
    monkeypatch.setattr(editor, '_register', lambda *a, **k: None)
    monkeypatch.setattr(editor, '_windows', {})
    monkeypatch.setattr(editor, '_default_precloak', precloak)
    monkeypatch.delenv('VEXT_DEV_PRECLOAK', raising=False)
    monkeypatch.setattr(editor.ctypes, 'WinDLL', lambda name: dwm)
    editor.EditorWindow('p', 100, 100, False, hidden=hidden)
    return dwm


def test_hidden_editor_is_precloaked_by_default(monkeypatch):
    assert _make_window(monkeypatch, True, True).DwmSetWindowAttribute.call_count == 1


def test_hidden_editor_of_a_web_view_plugin_is_not_precloaked(monkeypatch):
    # Waves (Chromium) editors stay black when attached to a cloaked window; the hold cloaks at show time.
    assert _make_window(monkeypatch, True, False).DwmSetWindowAttribute.call_count == 0


def test_visible_editor_is_never_precloaked(monkeypatch):
    assert _make_window(monkeypatch, False, True).DwmSetWindowAttribute.call_count == 0
