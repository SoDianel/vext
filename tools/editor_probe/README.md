# Editor input and render probe (VEXT's own VST3 host)

Checks whether a VST3 editor, hosted the way VEXT hosts it (app/hosting/vst3.py,
app/hosting/vst3_editor.py, app/hosting/win_editor.py), reacts to mouse and keyboard
messages and presents anything on screen. The desktop shell (Tauri) is not involved.

## Run

```
set VEXT_ROOT=   (not needed: the probe sets a temporary data root itself)
.venv-native\Scripts\python.exe tools\editor_probe\probe_editor.py --all
.venv-native\Scripts\python.exe tools\editor_probe\probe_editor.py "<plugin.vst3>" --window hidden
.venv-native\Scripts\python.exe tools\editor_probe\probe_editor.py "<plugin.vst3>" --window offscreen
```

`--all` runs the default plugin list (Cymatics Fan, Nova FX, Syntax, Flame, Hotline, Mythos, and
the non-JUCE control Blue Cat Free Amp) in both window states, one subprocess each (120 s, killed
as a tree on timeout, reported as TIMEOUT), writes `out/<timestamp>.json` (raw, git-ignored) and
prints a markdown table. Nothing is shown on screen; no window is activated; no SendInput.

Tests (pure helpers only): `tools\tests\test_editor_probe.py` (run with a temporary VEXT_ROOT).

## What one run does

1. Loads the plugin with `Vst3Plugin`, opens the editor with `show_editor` (the app's code)
   and `EditorWindow(hidden=True)` for the `hidden` state.
2. Dumps the window tree (class, rect, decoded WS_/WS_EX_ styles, enabled, visible, thread,
   region) and the foreground / active / focus / capture windows (GetGUIThreadInfo).
3. Renders: samples the editor and the deepest visible child (the "peer") for 3 s at 10 Hz with
   PrintWindow(PW_RENDERFULLCONTENT) and BitBlt from the window DC. Each frame is hashed and the share
   of non-black pixels is measured. `static` = all frames identical, `animating` = frames differ,
   `unknown` = capture failed or black. Sampled before the interaction and after the mouse gestures.
4. Keyboard, three passes over A S D F G H J K L W E T Y U: posted without a focus attempt,
   posted after focus attempts, and sent (SendMessageTimeout) without a focus attempt. Instruments
   render 8 blocks of 512 silent samples while each key is held and report the output peak.
5. Focus attempts: posts WM_SETFOCUS and WM_ACTIVATE(WA_ACTIVE) to the editor and the child, then
   SetFocus(child) on the plugin's thread; GetFocus is recorded before and after.
6. Mouse, 44 gestures (6x6 clicks, 4 horizontal and 4 vertical drags) to the child and to the editor
   window (coordinates converted through screen coordinates), posted and sent. Each gesture is
   followed by `plugin._handler.take_edits()`.
7. Final state: the window tree, focus, top-level windows created by the plugin (license dialogs
   etc. are logged, never clicked), thread count.

Edit counting: `ComponentHandler._perform_edit` is wrapped before the handler is built, so
`performEdit` counts every parameter edit the UI makes (not deduplicated).
Delivery: a transparent window-procedure subclass (`MessageTap`) counts the messages each window
receives and forwards them unchanged, so "delivered" is measured, not assumed.

Graphics: loaded modules (d3d11, dxgi, d2d1, dcomp, d3d12, d3d10warp) are read before the probe
loads dxgi itself; GPU adapters come from DXGI EnumAdapters1 (index 0 is the default D3D adapter);
WARP loaded = software rendering in the process. Monitor refresh from EnumDisplaySettings for the
monitor nearest the window; DWMWA_CLOAKED from DwmGetWindowAttribute.

## Window states

- `hidden`: `EditorWindow(hidden=True)`: off-screen (x=-32000) and DWM-cloaked. What the app does.
- `offscreen`: `hidden=False`, moved to x=-32000 as a tool window, not cloaked. No pixel is on screen,
  but the window is not cloaked; comparing the two shows whether cloaking changes what the plugin draws.

## Deviations from the app (on purpose)

- `EditorWindow.show` is replaced with `ShowWindow(SW_SHOWNOACTIVATE)`. The app uses `SW_SHOW`, which
  activates the window; the probe must not take focus. Keyboard results therefore reflect a window that
  was never activated by the OS.
- The process is made per-monitor DPI aware (`SetProcessDpiAwareness(2)`), as in app/host_worker.py.
- Nothing under app/ or desktop/ is changed.

## Reading the results

- `mouse_edits` (performEdit) with `delivered_to_window_proc` > 0 means the messages reached the
  plugin's window; edits 0 means the plugin did not react to them. Synthetic messages carry no cursor
  movement: a plugin that reads the cursor position (GetCursorPos) rather than lParam will not react.
- `keys_make_sound` needs output peak > 1e-5 from an instrument; `KEYDOWN` in the table counts how many
  of 14 WM_KEYDOWN reached the window procedure.
- Renders: `static` with nonblack share > 0 means the plugin paints the same picture in every frame during
  the sample (for the peer, the deepest child).
