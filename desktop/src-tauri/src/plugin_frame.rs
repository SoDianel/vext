// The plugin frame: VEXT's container for an open plugin's editor.
//
// The editor is a real window of the plugin's worker process (pedalboard /
// JUCE, see app/host_worker.py). It can't become a child of a VEXT window:
// reparenting it (SetParent, WS_CHILD) makes pedalboard close it. So the frame
// is a small top-level window of its own, "plugin-frame", owned by the main
// window, and the editor becomes an owned window of the frame
// (GWLP_HWNDPARENT). An owned window always stays above its owner and hides
// with it, so the z-order is main < frame < editor and the whole chain
// follows the main window. The editor keeps its own caption and borders; a
// window region shows only its client area, which is what gets placed on the
// frame (see Editor::adopt for why the caption isn't stripped). The frame's page
// (app/static/plugin-frame.html) draws the title bar (name, Capture menu,
// minimize, close) at the top, the dark body the editor sits on,
// and the control bar at the bottom (IN / OUT knobs, Auto-Balance, Bypass);
// this file keeps the editor on that body, between the two bars, and the frame
// inside the main window.
//
// Geometry is in physical pixels throughout (VEXT and the worker are both
// per-monitor DPI aware). Only the two bars' heights (and the narrowest width)
// are logical: the page's CSS sizes times the frame's DPI scale.
//
// All window work runs on the main (UI) thread: the commands hop over with
// on_main, window events already run there. A worker thread moving the frame
// would send its messages to the UI thread and wait, and the UI thread could
// be waiting for the state lock: a deadlock. The state lock is never held
// while windows are moved (moving them can dispatch window events).
//
// Commands that create or move windows MUST be async: a sync command runs on
// the UI thread, and building a window waits for that same thread.
//
// No flash (2026-10-15): the Playground opens plugins with framed=true, so the
// worker keeps the editor DWM-cloaked (on no screen) until this file has put it
// in the frame and shown the frame; relayout then posts REVEAL_MESSAGE to the
// editor and the worker uncloaks it (host_worker._Hold; a window can only be
// cloaked by its own process). Before, the editor showed at the screen's
// top-left for ~0.2 s, then jumped into the frame.
//
// Resizing (2026-10-15): a resizable editor (sizing border) makes the frame
// resizable: dragging the frame's edges resizes the editor, and WM_SIZING
// (frame_subclass) snaps the drag to the size the plugin accepted (JUCE
// constrains in WM_WINDOWPOSCHANGING, VEXT's own editor window in WM_SIZE), so
// the frame never shows a gap. A plugin that resizes its own window (an
// in-editor resize corner) is followed within one POLL. Both stay inside the
// main window's client area.
//
// Scrolling (2026-10-15): an editor bigger than the room the main window
// leaves (a fixed-size editor taller or wider than its client area minus the
// bars) keeps its size; the frame stops at the main window's client area, both
// bars stay visible, and the body becomes a viewport with scroll bars that the
// page draws in gutters beside it (plugin-frame.css, SCROLLBAR wide). Scrolling
// moves the editor window behind the viewport and its window region shows only
// the part inside it (clip); the bypass overlay covers that visible part.
// PrintWindow still renders the whole editor (captures are the full editor).
use std::collections::HashMap;
use std::sync::atomic::{AtomicIsize, AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use serde::Serialize;
use tauri::webview::PageLoadEvent;
use tauri::{
    AppHandle, Emitter, Manager, Url, Webview, WebviewUrl, WebviewWindow, WebviewWindowBuilder,
    Window, WindowEvent,
};
use windows::core::w;
use windows::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, POINT, RECT, WPARAM};
use windows::Win32::Graphics::Dwm::{
    DwmFlush, DwmGetWindowAttribute, DwmSetWindowAttribute, DWMNCRENDERINGPOLICY,
    DWMNCRP_DISABLED, DWMNCRP_USEWINDOWSTYLE, DWMWA_CLOAKED, DWMWA_NCRENDERING_POLICY,
};
use windows::Win32::Graphics::Gdi::{
    BeginPaint, ClientToScreen, CreateFontW, CreateRectRgn, CreateSolidBrush, DeleteObject,
    DrawTextW, EndPaint, FillRect, GetWindowRgnBox, InvalidateRect, RedrawWindow, SelectObject,
    SetBkMode, SetTextColor, SetWindowRgn, CLEARTYPE_QUALITY, CLIP_DEFAULT_PRECIS, DEFAULT_CHARSET,
    DT_CENTER, DT_SINGLELINE, DT_VCENTER, HGDIOBJ, OUT_DEFAULT_PRECIS, PAINTSTRUCT, RDW_ALLCHILDREN,
    RDW_FRAME, RDW_INVALIDATE, RDW_UPDATENOW, SIMPLEREGION, TRANSPARENT,
};
use windows::Win32::UI::HiDpi::GetDpiForWindow;
use windows::Win32::UI::Shell::{DefSubclassProc, SetWindowSubclass};
use windows::Win32::UI::WindowsAndMessaging::{
    AllowSetForegroundWindow, BeginDeferWindowPos, CreateWindowExW, DefWindowProcW, DeferWindowPos, DestroyWindow,
    EndDeferWindowPos, GetAncestor, GetClientRect, GetParent, GetWindow, GetWindowLongPtrW,
    GetWindowRect, GetWindowThreadProcessId, IsHungAppWindow, IsIconic, IsWindow, IsWindowVisible,
    LoadCursorW, PostMessageW, RegisterClassW, RegisterWindowMessageW, SendMessageTimeoutW,
    SetCursor, SetLayeredWindowAttributes, SetWindowLongPtrW, SetWindowPos, ShowWindow, GA_ROOT,
    GWLP_HWNDPARENT, GWL_EXSTYLE, GWL_STYLE, GW_HWNDPREV, GW_OWNER, HWND_TOP, IDC_ARROW, LWA_ALPHA,
    MA_NOACTIVATEANDEAT, SMTO_ABORTIFHUNG, SMTO_NORMAL, SWP_FRAMECHANGED, SWP_NOACTIVATE,
    SWP_NOMOVE, SWP_NOOWNERZORDER, SWP_NOSIZE, SWP_NOZORDER, SWP_SHOWWINDOW, SW_HIDE, SW_RESTORE,
    WMSZ_BOTTOMLEFT, WMSZ_LEFT, WMSZ_TOP, WMSZ_TOPLEFT, WMSZ_TOPRIGHT, WM_ACTIVATE,
    WM_ERASEBKGND, WM_MOUSEACTIVATE, WM_PAINT, WM_SETCURSOR, WM_SIZE, WM_SIZING, WNDCLASSW, WS_EX_APPWINDOW,
    WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_MAXIMIZEBOX, WS_MINIMIZEBOX, WS_POPUP,
    WS_THICKFRAME, WS_VISIBLE,
};

pub const LABEL: &str = "plugin-frame";
const PAGE: &str = "static/plugin-frame.html";
// Default container body size when no editor dimensions are known yet (never bars-only).
const DEFAULT_WIDTH: i32 = 640;
const DEFAULT_HEIGHT: i32 = 400;
// The page's title bar (top) and control bar (bottom) heights, in logical px.
// The page takes them from plugin_frame_info (titleHeight, controlsHeight), so
// this is the only place they're set.
const TITLE_HEIGHT: f64 = 34.0;
const CONTROLS_HEIGHT: f64 = 36.0;
// Narrowest frame, logical px. Small enough for the smallest editors (bx_meter
// is 211 px wide); the page's compact layout fits both bars in it (a Capture
// icon instead of "Capture", [A] / [B] instead of Auto / Bypass, small knobs).
const MIN_WIDTH: f64 = 200.0;
// The scroll bars' thickness, logical px: the same as plugin-frame.css's
// ::-webkit-scrollbar size (the page draws them; the editor stays clear of them).
const SCROLLBAR: f64 = 12.0;
// How often the editor is checked (gone? resized by the plugin itself?). Short,
// so a plugin's own resize corner drags the frame along: reading another
// process's window rect costs next to nothing.
const POLL: Duration = Duration::from_millis(50);
// Polls after which the 3 s watchdog logs if the frame is still waiting (never force-shows or reveals).
const WATCHDOG_AFTER: u32 = 60;
// To the main page: no frame of the plugin is on screen any more (closed, or hidden by the app).
const CLOSED_EVENT: &str = "plugin-frame://closed";
// To the main page: a frame is open (opened, or shown again): the header chip is for it, minimized or not.
const OPENED_EVENT: &str = "plugin-frame://opened";
// A frame minimized (its window hidden; the header chip shows it again) or restored.
const MINIMIZED_EVENT: &str = "plugin-frame://minimized";
const INFO_EVENT: &str = "plugin-frame://info";
// To the frame's page: the editor's viewport changed (View, or null: no scroll bars).
const VIEW_EVENT: &str = "plugin-frame://view";
// To the main page: Space was pressed in the plugin's editor (the worker keeps it from the
// plugin and posts HOTKEY to the frame, which owns the editor): Play / Stop.
const SPACE_EVENT: &str = "plugin-frame://space";
// The frame window's subclass id (SetWindowSubclass), for WM_SIZING.
const SUBCLASS_ID: usize = 0x7645_7874; // "vExt"

static MAIN: AtomicIsize = AtomicIsize::new(0);
static GENERATION: AtomicU64 = AtomicU64::new(0);
static WINDOW_GEN: AtomicU64 = AtomicU64::new(0);
static APP: OnceLock<AppHandle> = OnceLock::new();
static REVEAL: OnceLock<u32> = OnceLock::new();
static HOLD: OnceLock<u32> = OnceLock::new();
static HOTKEY: OnceLock<u32> = OnceLock::new();
static TRACE_EPOCH: OnceLock<Instant> = OnceLock::new();
static TRACE_ENABLED: OnceLock<bool> = OnceLock::new();

fn parse_trace_flag(raw: Option<&str>) -> bool {
    raw.is_some_and(|v| {
        let s = v.trim();
        !s.is_empty()
            && !s.eq_ignore_ascii_case("0")
            && !s.eq_ignore_ascii_case("false")
            && !s.eq_ignore_ascii_case("off")
            && !s.eq_ignore_ascii_case("no")
    })
}

fn trace_enabled() -> bool {
    *TRACE_ENABLED.get_or_init(|| parse_trace_flag(std::env::var("VEXT_FRAME_TRACE").ok().as_deref()))
}

fn trace(event: &str, frame: isize, editor: isize, detail: &str) {
    if !trace_enabled() {
        return;
    }
    let ms = TRACE_EPOCH.get_or_init(Instant::now).elapsed().as_secs_f64() * 1000.0;
    eprintln!(
        "[plugin-frame] t={ms:.3}ms event={event} frame=0x{frame:x} editor=0x{editor:x} {detail}"
    );
}

// The message the worker uncloaks a held editor on (host_worker.REVEAL_MESSAGE:
// same name, so the same id system-wide).
fn reveal_message() -> u32 {
    *REVEAL.get_or_init(|| unsafe { RegisterWindowMessageW(w!("VEXT.RevealEditor")) })
}

// The message the worker re-cloaks an existing editor on before Patcher re-open
// (host_worker.HOLD_MESSAGE: same name, so the same id system-wide).
fn hold_message() -> u32 {
    *HOLD.get_or_init(|| unsafe { RegisterWindowMessageW(w!("VEXT.HoldEditor")) })
}

// What the worker posts to the frame for a key VEXT keeps from the plugin
// (host_worker.HOTKEY_MESSAGE: same name; wParam = the press's number).
fn hotkey_message() -> u32 {
    *HOTKEY.get_or_init(|| unsafe { RegisterWindowMessageW(w!("VEXT.Hotkey")) })
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct Space {
    seq: u64,
    instance_id: Option<i64>,
}

// Frames whose last relayout hid them as minimized (the Minimize half of the transition).
static MINIMIZED_FRAMES: std::sync::Mutex<Vec<isize>> = std::sync::Mutex::new(Vec::new());

// True once when a frame that was minimized is shown again (its Minimize -> Normal transition).
// Called by relayout with each applied plan, so the toggle and open commands stay as they are.
fn left_minimize(frame: isize, minimized: bool) -> bool {
    let mut set = MINIMIZED_FRAMES.lock().unwrap_or_else(|e| e.into_inner());
    if minimized {
        if !set.contains(&frame) {
            set.push(frame);
        }
        false
    } else {
        let before = set.len();
        set.retain(|&h| h != frame);
        set.len() != before
    }
}

// After a minimized frame is shown again. Its editor was hidden with SW_HIDE and a plugin's GUI does
// not always repaint on show (a black editor until something invalidates it), so its tree is
// invalidated and repainted now. Only on that transition, not on every relayout. The worker's
// restart_child_presenters kick is not re-posted here: after a minimize the worker's reveal is
// already done, so VEXT.RevealEditor would do nothing (reveal() returns early when not active).
fn repaint_restored(frame: isize, editor: isize, overlay: isize) {
    if is_window(editor) {
        unsafe {
            let _ = RedrawWindow(
                Some(hwnd(editor)),
                None,
                None,
                RDW_INVALIDATE | RDW_ALLCHILDREN | RDW_UPDATENOW | RDW_FRAME,
            );
        }
        trace("restore", frame, editor, "repaint=editor");
    }
    if is_window(overlay) {
        unsafe {
            let _ = InvalidateRect(Some(hwnd(overlay)), None, true);
        }
    }
}

// Asks the editor's worker to show it (no-op for an editor that isn't held).
fn post_reveal(frame: isize, editor: isize) {
    if is_window(editor) {
        unsafe {
            let _ = PostMessageW(Some(hwnd(editor)), reveal_message(), WPARAM(0), LPARAM(0));
        }
        trace("reveal", frame, editor, "posted=VEXT.RevealEditor");
    }
}

// Asks the editor's worker to re-cloak and re-arm holding before re-adopting.
fn post_hold(frame: isize, editor: isize) -> bool {
    if !is_window(editor) {
        return false;
    }
    let h = hwnd(editor);
    let ok = unsafe {
        if IsHungAppWindow(h).as_bool() {
            false
        } else {
            let mut result = 0usize;
            SendMessageTimeoutW(
                h,
                hold_message(),
                WPARAM(0),
                LPARAM(0),
                SMTO_ABORTIFHUNG | SMTO_NORMAL,
                200,
                Some(&mut result),
            )
            .0 != 0
        }
    };
    if !ok {
        unsafe {
            let _ = PostMessageW(Some(h), hold_message(), WPARAM(0), LPARAM(0));
        }
    }
    trace("hold", frame, editor, &format!("sync_ok={ok}"));
    ok
}

#[derive(Clone, Copy, PartialEq, Eq, Debug, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Mode {
    Normal,
    Minimize,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum FrameStatus {
    Loading,
    Ready,
    Hung,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug, Default)]
struct Rect {
    x: i32,
    y: i32,
    w: i32,
    h: i32,
}

struct Editor {
    hwnd: isize,
    // As found, given back if the editor outlives its frame.
    style: u32,
    ex_style: u32,
    owner: isize,
    // Its client area's size in the normal mode (the part that shows).
    size: (i32, i32),
    // Had a sizing border: it can be resized in the normal mode.
    resizable: bool,
}

struct Frame {
    gen: u64,
    win_gen: u64,
    plugin_id: i64,
    patcher: bool,
    hidden: bool,
    name: String,
    window: WebviewWindow,
    hwnd: isize,
    editor: Option<Editor>,
    pending_size: (i32, i32),
    status: FrameStatus,
    mode: Mode,
    // The frame content's top-left relative to the main client area's (normal and
    // minimized), so it follows the main window when that moves.
    offset: (i32, i32),
    // The page has loaded, so the frame container is on screen.
    shown: bool,
    // When the frame container became visible on screen (WebView2 needs a moment to
    // composite its chrome before the native plugin HWND is uncloaked inside it).
    shown_at: Option<Instant>,
    // The editor was put on top of the frame once it showed.
    raised: bool,
    // The editor's style change was applied (SWP_FRAMECHANGED).
    framed: bool,
    // Where the editor's client area was last put, to notice the plugin resizing it.
    placed: Option<Rect>,
    // The editor was adopted, verified inside the frame, and told to show.
    revealed: bool,
    // The plugin is bypassed: a dark, click-blocking overlay covers the editor
    // (overlay: its window, made the first time; 0 = none yet).
    bypassed: bool,
    overlay: isize,
    // How far the editor is scrolled in its viewport (physical px), and the
    // viewport last told to the page (None: the editor fits, no scroll bars).
    scroll: (i32, i32),
    view: Option<View>,
}

// An editor bigger than its body: what the page's scroll bars show. Physical px.
#[derive(Clone, Copy, PartialEq, Eq, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct View {
    // The whole editor.
    content_w: i32,
    content_h: i32,
    // The part of the body it shows in (the body minus the scroll bars).
    view_w: i32,
    view_h: i32,
    // Scrolled this far.
    x: i32,
    y: i32,
    // Which scroll bars there are.
    bar_x: bool,
    bar_y: bool,
}

#[derive(Default)]
struct FrameStore {
    frames: HashMap<String, Frame>,
    ready_pages: HashMap<String, u64>,
}

#[derive(Default)]
pub struct Frames {
    store: Mutex<FrameStore>,
    // Serializes plugin_frame_open: two creations would collide on the label.
    open: tauri::async_runtime::Mutex<()>,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct FrameInfo {
    plugin_id: i64,
    instance_id: Option<i64>,
    name: String,
    mode: Mode,
    status: FrameStatus,
    title_height: f64,
    controls_height: f64,
    scrollbar: f64,
    view: Option<View>,
    resizable: bool,
    // The frame content's (client area's) top-left on screen, physical px:
    // where a drag starts from, in plugin_frame_move's coordinates.
    x: i32,
    y: i32,
}

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct Closed {
    plugin_id: i64,
    instance_id: Option<i64>,
    patcher: bool,
}

#[derive(Clone, Serialize)]
pub struct Toggled {
    mode: Mode,
}

// The minimized state for the main window's header chip (plugin-frame://minimized,
// and plugin_frame_minimized). `minimized: false`: the chip goes.
#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Minimized {
    minimized: bool,
    name: String,
    plugin_id: i64,
    instance_id: Option<i64>,
    patcher: bool,
}

fn minimized_of(f: &Frame) -> Minimized {
    Minimized {
        minimized: f.mode == Mode::Minimize,
        name: f.name.clone(),
        plugin_id: f.plugin_id,
        instance_id: f.patcher.then_some(f.plugin_id),
        patcher: f.patcher,
    }
}

// The label of the frame most recently opened that is on screen or minimized (not hidden by the app).
fn newest_label(app: &AppHandle) -> Option<String> {
    app.state::<Frames>()
        .store
        .lock()
        .unwrap()
        .frames
        .iter()
        .filter(|(_, f)| !f.hidden)
        .max_by_key(|(_, f)| f.gen)
        .map(|(label, _)| label.clone())
}

// The label of the frame that is minimized, if one is.
fn minimized_label(app: &AppHandle) -> Option<String> {
    app.state::<Frames>()
        .store
        .lock()
        .unwrap()
        .frames
        .iter()
        .find_map(|(label, f)| (f.mode == Mode::Minimize).then(|| label.clone()))
}

// ---------- Win32 helpers ----------

fn hwnd(raw: isize) -> HWND {
    HWND(raw as *mut std::ffi::c_void)
}

fn is_window(raw: isize) -> bool {
    raw != 0 && unsafe { IsWindow(Some(hwnd(raw))).as_bool() }
}

fn window_rect(raw: isize) -> Option<Rect> {
    let mut r = RECT::default();
    unsafe { GetWindowRect(hwnd(raw), &mut r) }.ok()?;
    Some(Rect {
        x: r.left,
        y: r.top,
        w: r.right - r.left,
        h: r.bottom - r.top,
    })
}

// A window's client area on screen.
fn client_rect(raw: isize) -> Option<Rect> {
    unsafe {
        let mut r = RECT::default();
        GetClientRect(hwnd(raw), &mut r).ok()?;
        let mut origin = POINT::default();
        if !ClientToScreen(hwnd(raw), &mut origin).as_bool() {
            return None;
        }
        Some(Rect {
            x: origin.x,
            y: origin.y,
            w: r.right,
            h: r.bottom,
        })
    }
}

// The main window's client area on screen; None while it's minimized.
fn main_client() -> Option<Rect> {
    let raw = MAIN.load(Ordering::Relaxed);
    if raw == 0 || unsafe { IsIconic(hwnd(raw)).as_bool() } {
        return None;
    }
    client_rect(raw).filter(|r| r.w > 0 && r.h > 0)
}

// The frame's invisible borders (left, top, right, bottom): tao keeps
// resize-border insets around an undecorated window that has a shadow
// (8/1/8/8 px at 96 DPI). The layout places the frame's client area, which is
// what its page draws, and grows the window rect by these.
fn insets(raw: isize) -> (i32, i32, i32, i32) {
    match (window_rect(raw), client_rect(raw)) {
        (Some(w), Some(c)) => (
            c.x - w.x,
            c.y - w.y,
            (w.x + w.w) - (c.x + c.w),
            (w.y + w.h) - (c.y + c.h),
        ),
        _ => (0, 0, 0, 0),
    }
}

fn scale(raw: isize) -> f64 {
    match unsafe { GetDpiForWindow(hwnd(raw)) } {
        0 => 1.0,
        dpi => dpi as f64 / 96.0,
    }
}

fn clamp(c: Rect, x: i32, y: i32, w: i32, h: i32) -> (i32, i32) {
    (x.min(c.x + c.w - w).max(c.x), y.min(c.y + c.h - h).max(c.y))
}

// The part two rects share (None: nothing).
fn intersect(a: Rect, b: Rect) -> Option<Rect> {
    let (x0, y0) = (a.x.max(b.x), a.y.max(b.y));
    let (x1, y1) = ((a.x + a.w).min(b.x + b.w), (a.y + a.h).min(b.y + b.h));
    (x1 > x0 && y1 > y0).then_some(Rect {
        x: x0,
        y: y0,
        w: x1 - x0,
        h: y1 - y0,
    })
}

// A top-level window of another process: the main page can only hand over a
// plugin editor, never one of VEXT's own windows.
fn check_editor(raw: isize) -> Result<(), String> {
    if !is_window(raw) {
        return Err("the plugin's window is gone".into());
    }
    unsafe {
        let h = hwnd(raw);
        let mut pid = 0u32;
        GetWindowThreadProcessId(h, Some(&mut pid));
        if pid == std::process::id() || GetAncestor(h, GA_ROOT) != h {
            return Err("that is not a plugin window".into());
        }
    }
    Ok(())
}

// Lets the plugin's process bring its own windows (login dialogs, alerts) to the
// front: its SetForegroundWindow / toFront is otherwise denied while VEXT is
// the foreground process. The permission is one-shot, so the frame renews it
// on every activation.
fn allow_worker_foreground(raw: isize) {
    if !is_window(raw) {
        return;
    }
    let mut pid = 0u32;
    unsafe {
        GetWindowThreadProcessId(hwnd(raw), Some(&mut pid));
        if pid != 0 && pid != std::process::id() {
            let _ = AllowSetForegroundWindow(pid);
        }
    }
}

fn is_cloaked(raw: isize) -> bool {
    if !is_window(raw) {
        return false;
    }
    let mut cloaked: u32 = 0;
    unsafe {
        DwmGetWindowAttribute(
            hwnd(raw),
            DWMWA_CLOAKED,
            &mut cloaked as *mut u32 as *mut std::ffi::c_void,
            std::mem::size_of::<u32>() as u32,
        )
        .is_ok()
            && cloaked != 0
    }
}

fn expected_size_or_default(
    width: Option<f64>,
    height: Option<f64>,
    client_size: Option<(i32, i32)>,
) -> (i32, i32) {
    let w = width.unwrap_or(0.0).round() as i32;
    let h = height.unwrap_or(0.0).round() as i32;
    if w > 0 && h > 0 {
        return (w, h);
    }
    if let Some((cw, ch)) = client_size {
        if cw > 0 && ch > 0 {
            return (cw, ch);
        }
    }
    (DEFAULT_WIDTH, DEFAULT_HEIGHT)
}

fn expected_editor_size(width: Option<f64>, height: Option<f64>, editor: Option<isize>) -> (i32, i32) {
    let client_size = editor
        .filter(|&raw| is_window(raw))
        .and_then(client_rect)
        .map(|r| (r.w, r.h));
    expected_size_or_default(width, height, client_size)
}

fn rect_inside(inner: Rect, outer: Rect) -> bool {
    inner.w > 0
        && inner.h > 0
        && outer.w > 0
        && outer.h > 0
        && inner.x >= outer.x
        && inner.y >= outer.y
        && inner.x + inner.w <= outer.x + outer.w
        && inner.y + inner.h <= outer.y + outer.h
}

fn rect_verified(frame_client: Rect, editor_client: Rect, viewport: Rect, clipped: bool) -> bool {
    let Some(vis) = intersect(editor_client, viewport) else {
        return false;
    };
    if !rect_inside(vis, frame_client) {
        return false;
    }
    if editor_client.w <= viewport.w && editor_client.h <= viewport.h {
        rect_inside(editor_client, frame_client)
    } else {
        clipped
    }
}

fn verify_adopted(frame_hwnd: isize, editor_hwnd: isize, viewport: Rect) -> bool {
    if !is_window(frame_hwnd) || !is_window(editor_hwnd) {
        trace("verify", frame_hwnd, editor_hwnd, "ok=false reason=invalid_window");
        return false;
    }
    let f = hwnd(frame_hwnd);
    let e = hwnd(editor_hwnd);
    let vis_frame = unsafe { IsWindowVisible(f).as_bool() };
    let hung = unsafe { IsHungAppWindow(e).as_bool() };
    if !vis_frame || hung {
        trace(
            "verify",
            frame_hwnd,
            editor_hwnd,
            &format!("ok=false vis_frame={vis_frame} hung={hung}"),
        );
        return false;
    }
    let owner = unsafe { GetWindow(e, GW_OWNER).ok().map_or(0, |h| h.0 as isize) };
    let parent = unsafe { GetParent(e).ok().map_or(0, |h| h.0 as isize) };
    let hwnd_parent = unsafe { GetWindowLongPtrW(e, GWLP_HWNDPARENT) };
    let owned = owner == frame_hwnd || parent == frame_hwnd || hwnd_parent == frame_hwnd;
    let (Some(fc), Some(ec)) = (client_rect(frame_hwnd), client_rect(editor_hwnd)) else {
        trace("verify", frame_hwnd, editor_hwnd, "ok=false reason=no_client_rect");
        return false;
    };
    let mut rgn = RECT::default();
    let clipped = unsafe { GetWindowRgnBox(e, &mut rgn) == SIMPLEREGION };
    let in_frame = rect_verified(fc, ec, viewport, clipped);
    let ok = owned && in_frame;
    trace(
        "verify",
        frame_hwnd,
        editor_hwnd,
        &format!(
            "ok={ok} owned={owned} owner=0x{owner:x} parent=0x{parent:x} fc={fc:?} ec={ec:?} vp={viewport:?}"
        ),
    );
    ok
}

impl Editor {
    // Takes the editor into the frame: owned by it, out of the taskbar, no
    // minimize/maximize boxes. Nothing that changes its geometry: its caption
    // and borders stay, and clip() hides them. Stripping the caption (as
    // before) left resizable JUCE editors with a grey band: JUCE measures its
    // window's border only when it resizes the window itself, so it went on
    // subtracting the old caption and borders from every size it was given
    // (iZotope Insight 2: 886x611 of plugin in a 902x650 window).
    unsafe fn adopt(
        raw: isize,
        frame: isize,
        fallback: (i32, i32),
        original: Option<(u32, u32, isize)>,
    ) -> Result<Editor, String> {
        let h = hwnd(raw);
        if IsIconic(h).as_bool() {
            let _ = ShowWindow(h, SW_RESTORE);
        }
        let mut client = RECT::default();
        let size = match GetClientRect(h, &mut client) {
            Ok(()) if client.right > 0 && client.bottom > 0 => (client.right, client.bottom),
            _ => fallback,
        };
        if size.0 <= 0 || size.1 <= 0 {
            return Err("the plugin's window has no size yet".into());
        }
        let cur_style = GetWindowLongPtrW(h, GWL_STYLE) as u32;
        let cur_ex_style = GetWindowLongPtrW(h, GWL_EXSTYLE) as u32;
        let cur_owner = GetWindowLongPtrW(h, GWLP_HWNDPARENT);
        let (style, ex_style, owner) = original.unwrap_or((cur_style, cur_ex_style, cur_owner));
        SetWindowLongPtrW(h, GWLP_HWNDPARENT, frame);
        allow_worker_foreground(raw);
        let new_style = cur_style & !(WS_MINIMIZEBOX | WS_MAXIMIZEBOX).0;
        let new_ex_style = cur_ex_style & !(WS_EX_APPWINDOW | WS_EX_TOOLWINDOW).0;
        // Applied by the first layout (SWP_FRAMECHANGED); neither changes the client area.
        SetWindowLongPtrW(h, GWL_STYLE, new_style as isize);
        SetWindowLongPtrW(h, GWL_EXSTYLE, new_ex_style as isize);
        // A region only clips the caption once DWM no longer draws it (with
        // DWM's frame the region was dropped or ignored); clip() sets it next.
        set_nc_rendering(h, DWMNCRP_DISABLED);
        let set_owner = GetWindow(h, GW_OWNER).ok().map_or(0, |w| w.0 as isize);
        let set_parent = GetParent(h).ok().map_or(0, |w| w.0 as isize);
        trace(
            "adopt",
            frame,
            raw,
            &format!(
                "owner=0x{set_owner:x} parent=0x{set_parent:x} style=0x{new_style:x} exstyle=0x{new_ex_style:x} size={}x{}",
                size.0, size.1
            ),
        );
        Ok(Editor {
            hwnd: raw,
            style,
            ex_style,
            owner,
            size,
            resizable: style & WS_THICKFRAME.0 != 0,
        })
    }

    // Gives a still-open editor its own window back (owner, region, boxes),
    // kept hidden so it is never shown outside a VEXT frame at an unplaced spot.
    unsafe fn release(&self) {
        if !is_window(self.hwnd) {
            return;
        }
        let h = hwnd(self.hwnd);
        let _ = ShowWindow(h, SW_HIDE);
        let _ = SetWindowRgn(h, None, true);
        set_nc_rendering(h, DWMNCRP_USEWINDOWSTYLE);
        let rel_ex = if self.owner == 0 {
            (self.ex_style | WS_EX_TOOLWINDOW.0) & !WS_EX_APPWINDOW.0
        } else {
            self.ex_style
        };
        SetWindowLongPtrW(h, GWL_STYLE, (self.style & !WS_VISIBLE.0) as isize);
        SetWindowLongPtrW(h, GWL_EXSTYLE, rel_ex as isize);
        SetWindowLongPtrW(h, GWLP_HWNDPARENT, self.owner);
        let _ = SetWindowPos(
            h,
            None,
            0,
            0,
            0,
            0,
            SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
        );
    }
}

// Whether DWM draws the window's caption and borders (works across processes).
unsafe fn set_nc_rendering(h: HWND, policy: DWMNCRENDERINGPOLICY) {
    let _ = DwmSetWindowAttribute(
        h,
        DWMWA_NCRENDERING_POLICY,
        &policy as *const DWMNCRENDERINGPOLICY as *const std::ffi::c_void,
        std::mem::size_of::<DWMNCRENDERINGPOLICY>() as u32,
    );
}

// Where a window must go for its client area to be at `client`: the client
// rect grown by the window's caption and borders.
fn window_for_client(raw: isize, client: Rect) -> Rect {
    let (l, t, r, b) = insets(raw);
    Rect {
        x: client.x - l,
        y: client.y - t,
        w: client.w + l + r,
        h: client.h + t + b,
    }
}

// Shows only the editor's client area, and of that only what is inside
// `view` (screen coordinates: the body's viewport, smaller than the editor
// when it scrolls): its window region (window coordinates) is set to that,
// unless it already is. Called after every placement, so it follows the
// plugin resizing its window and the scrolling.
unsafe fn clip(raw: isize, view: Rect) {
    let (Some(w), Some(c)) = (window_rect(raw), client_rect(raw)) else {
        return;
    };
    let shown = intersect(c, view).unwrap_or(Rect {
        x: c.x,
        y: c.y,
        w: 0,
        h: 0,
    });
    let (left, top) = (shown.x - w.x, shown.y - w.y);
    let want = RECT {
        left,
        top,
        right: left + shown.w,
        bottom: top + shown.h,
    };
    let h = hwnd(raw);
    let mut have = RECT::default();
    if GetWindowRgnBox(h, &mut have) == SIMPLEREGION
        && (have.left, have.top, have.right, have.bottom)
            == (want.left, want.top, want.right, want.bottom)
    {
        return;
    }
    let region = CreateRectRgn(want.left, want.top, want.right, want.bottom);
    if region.is_invalid() {
        return;
    }
    // On success the system owns the region; otherwise it's still ours.
    if SetWindowRgn(h, Some(region), true) == 0 {
        let _ = DeleteObject(HGDIOBJ(region.0));
    }
}

// ---------- layout ----------

struct Plan {
    gen: u64,
    frame: isize,
    editor: isize,
    frame_rect: Rect,
    // Where the editor's client area goes (all of it, also when only part of
    // it shows). None: the editor is hidden (minimized).
    editor_rect: Option<Rect>,
    // The body's part the editor shows in (screen): the editor is clipped to it.
    viewport: Rect,
    // The scroll position kept in range, and what the page's scroll bars show.
    scroll: (i32, i32),
    view: Option<View>,
    show: bool,
    raise: bool,
    frame_changed: bool,
    // The frame shows and the editor is placed: tell a held editor to show.
    reveal: bool,
    // The bypass overlay (0 = none) and whether it shows (over the editor's visible part).
    overlay: isize,
    overlay_on: bool,
    // Minimized: the frame, its overlay and its editor are hidden (the plugin keeps running).
    minimized: bool,
}

// The frame's fixed parts, physical px at the frame's DPI.
#[derive(Clone, Copy)]
struct Chrome {
    // The title bar, above the editor.
    title: i32,
    // The control bar, below the editor.
    controls: i32,
    // The narrowest frame.
    min_w: i32,
    // A scroll bar's thickness.
    sb: i32,
}

impl Chrome {
    // Both bars together: the frame's height minus the editor's.
    fn bars(self) -> i32 {
        self.title + self.controls
    }
}

fn chrome(f: &Frame) -> Chrome {
    let s = scale(f.hwnd);
    Chrome {
        title: (TITLE_HEIGHT * s).round() as i32,
        controls: (CONTROLS_HEIGHT * s).round() as i32,
        min_w: (MIN_WIDTH * s).round() as i32,
        sb: (SCROLLBAR * s).round() as i32,
    }
}

// The body for an editor of `ew` x `eh` when the body may be at most `max_w`
// x `max_h` (and at least `min_w` wide): the editor's own size, or the most
// there is with scroll bars where it doesn't fit (a vertical bar takes width,
// which can make a horizontal one needed too, and the other way round).
#[derive(Clone, Copy)]
struct Body {
    w: i32,
    h: i32,
    bar_x: bool,
    bar_y: bool,
}

impl Body {
    // The viewport's size: the body minus its scroll bars.
    fn view(self, sb: i32) -> (i32, i32) {
        (
            self.w - if self.bar_y { sb } else { 0 },
            self.h - if self.bar_x { sb } else { 0 },
        )
    }
}

fn body(ew: i32, eh: i32, max_w: i32, max_h: i32, min_w: i32, sb: i32) -> Body {
    let (max_w, max_h) = (max_w.max(sb + 1), max_h.max(sb + 1));
    let mut bar_y = eh > max_h;
    let mut bar_x = ew > max_w;
    if bar_y && !bar_x && ew + sb > max_w {
        bar_x = true;
    }
    if bar_x && !bar_y && eh + sb > max_h {
        bar_y = true;
    }
    let w = if bar_x {
        max_w
    } else {
        (ew + if bar_y { sb } else { 0 }).max(min_w).min(max_w)
    };
    let h = if bar_y {
        max_h
    } else {
        eh + if bar_x { sb } else { 0 }
    };
    Body { w, h, bar_x, bar_y }
}

// The frame's content size (its client area: title bar + body + control bar)
// in the normal and minimized modes, at most the main window's client area
// `client`. Minimized keeps both bars (the knobs, Auto and Bypass still work)
// and drops the body.
fn frame_size(f: &Frame, client: Rect) -> (i32, i32) {
    let c = chrome(f);
    let (ew, eh) = f.editor.as_ref().map_or(f.pending_size, |e| e.size);
    let b = body(ew, eh, client.w, client.h - c.bars(), c.min_w, c.sb);
    (
        b.w,
        if f.mode == Mode::Minimize {
            c.bars()
        } else {
            c.bars() + b.h
        },
    )
}

// `client`: the main window's client area. The frame's content is placed
// inside it; its window rect adds the invisible borders around that.
fn plan(f: &Frame, client: Rect) -> Plan {
    let c = chrome(f);
    let title = c.title;
    let max_h = (client.h - c.bars()).max(1);
    let ed_size = f.editor.as_ref().map_or(f.pending_size, |e| e.size);
    let ed_hwnd = f.editor.as_ref().map_or(0, |e| e.hwnd);
    // The frame's content rect, the editor's size and the body it goes on.
    let (ew, eh) = ed_size;
    let b = body(ew, eh, client.w, max_h, c.min_w, c.sb);
    let (w, h) = (
        b.w,
        if f.mode == Mode::Minimize {
            c.bars()
        } else {
            c.bars() + b.h
        },
    );
    let (x, y) = clamp(client, client.x + f.offset.0, client.y + f.offset.1, w, h);
    let content = Rect { x, y, w, h };
    let (view_w, view_h) = b.view(c.sb);
    let viewport = Rect {
        x: content.x,
        y: content.y + title,
        w: view_w,
        h: view_h,
    };
    let scroll = (
        (f.scroll.0).clamp(0, (ew - view_w).max(0)),
        (f.scroll.1).clamp(0, (eh - view_h).max(0)),
    );
    let shows = f.mode != Mode::Minimize;
    // Centered where it's smaller than the viewport.
    let editor_rect = (shows && ed_hwnd != 0).then_some(Rect {
        x: viewport.x + ((view_w - ew) / 2).max(0) - scroll.0,
        y: viewport.y + ((view_h - eh) / 2).max(0) - scroll.1,
        w: ew,
        h: eh,
    });
    let view = (shows && (b.bar_x || b.bar_y)).then_some(View {
        content_w: ew,
        content_h: eh,
        view_w,
        view_h,
        x: scroll.0,
        y: scroll.1,
        bar_x: b.bar_x,
        bar_y: b.bar_y,
    });
    let (l, t, r, b) = insets(f.hwnd);
    Plan {
        gen: f.gen,
        frame: f.hwnd,
        editor: ed_hwnd,
        frame_rect: Rect {
            x: content.x - l,
            y: content.y - t,
            w: content.w + l + r,
            h: content.h + t + b,
        },
        editor_rect,
        viewport,
        scroll,
        view,
        show: f.shown,
        raise: f.shown && !f.raised,
        frame_changed: ed_hwnd != 0 && !f.framed,
        reveal: f.shown && !f.revealed && ed_hwnd != 0 && editor_rect.is_some(),
        overlay: f.overlay,
        overlay_on: f.bypassed && f.shown && ed_hwnd != 0 && editor_rect.is_some(),
        minimized: f.mode == Mode::Minimize,
    }
}

fn update_overlay(p: &Plan, editor: HWND, placed: Option<Rect>) {
    if !is_window(p.overlay) {
        return;
    }
    unsafe {
        match placed
            .and_then(|r| intersect(r, p.viewport))
            .filter(|_| p.overlay_on)
        {
            Some(r) => {
                // Right above the editor: inserted after the window above it
                // (HWND_TOP left it under its owner, the editor of another process).
                let above = GetWindow(editor, GW_HWNDPREV)
                    .ok()
                    .filter(|h| !h.is_invalid());
                let (after, z) = match above {
                    Some(h) if h.0 as isize == p.overlay => (None, SWP_NOZORDER),
                    Some(h) => (Some(h), SWP_NOACTIVATE),
                    None => (Some(HWND_TOP), SWP_NOACTIVATE),
                };
                let _ = SetWindowPos(
                    hwnd(p.overlay),
                    after,
                    r.x,
                    r.y,
                    r.w,
                    r.h,
                    SWP_NOACTIVATE | SWP_SHOWWINDOW | z,
                );
            }
            None => {
                let _ = ShowWindow(hwnd(p.overlay), SW_HIDE);
            }
        }
    }
}

// Moves frame and editor together. Returns (placed_rect, editor_hung).
// Never reveals the editor here; `relayout` verifies placement first.
fn apply(p: &Plan) -> (Option<Rect>, bool) {
    unsafe {
        let frame = hwnd(p.frame);
        let base = SWP_NOACTIVATE | SWP_NOZORDER | SWP_NOOWNERZORDER;
        let frame_flags = if p.show { base | SWP_SHOWWINDOW } else { base };
        let f = p.frame_rect;
        if p.minimized {
            // Hidden, editor included: the plugin keeps running, and the main window's
            // header chip restores it. Nothing here may show it again (relayout, watch).
            if is_window(p.overlay) {
                let _ = ShowWindow(hwnd(p.overlay), SW_HIDE);
            }
            if is_window(p.editor) {
                let _ = ShowWindow(hwnd(p.editor), SW_HIDE);
            }
            let _ = ShowWindow(frame, SW_HIDE);
            return (None, false);
        }
        // While `!p.show`, the container WebView2 page has not finished loading yet:
        // keep the editor untouched off-screen so it can never appear before its frame.
        if p.editor == 0 || !p.show {
            let _ = SetWindowPos(frame, None, f.x, f.y, f.w, f.h, frame_flags);
            return (None, false);
        }
        let editor = hwnd(p.editor);
        let valid = is_window(p.editor);
        // Moving a window of another process waits for that process: a
        // plugin that stopped answering is left where it is (placeholder stays).
        let hung = valid && IsHungAppWindow(editor).as_bool();
        let editor_ok = valid && !hung;
        let mut editor_flags = base | SWP_SHOWWINDOW;
        if p.frame_changed {
            editor_flags |= SWP_FRAMECHANGED;
        }
        let editor_rect = p
            .editor_rect
            .filter(|_| editor_ok)
            .map(|c| window_for_client(p.editor, c));
        let deferred = (|| -> windows::core::Result<()> {
            let mut dwp = BeginDeferWindowPos(2)?;
            dwp = DeferWindowPos(dwp, frame, None, f.x, f.y, f.w, f.h, frame_flags)?;
            if let Some(e) = editor_rect {
                dwp = DeferWindowPos(dwp, editor, None, e.x, e.y, e.w, e.h, editor_flags)?;
            }
            EndDeferWindowPos(dwp)
        })();
        if deferred.is_err() {
            let _ = SetWindowPos(frame, None, f.x, f.y, f.w, f.h, frame_flags);
            if let Some(e) = editor_rect {
                let _ = SetWindowPos(editor, None, e.x, e.y, e.w, e.h, editor_flags);
            }
        }
        if !editor_ok {
            if is_window(p.overlay) {
                let _ = ShowWindow(hwnd(p.overlay), SW_HIDE);
            }
            trace(
                "place",
                p.frame,
                p.editor,
                &format!("valid={valid} hung={hung} show={} placed=None", p.show),
            );
            return (None, hung);
        }
        if p.editor_rect.is_none() {
            let _ = ShowWindow(editor, SW_HIDE);
        } else {
            clip(p.editor, p.viewport);
            if p.raise {
                let _ = SetWindowPos(
                    frame,
                    Some(HWND_TOP),
                    0,
                    0,
                    0,
                    0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                );
                let _ = SetWindowPos(
                    editor,
                    Some(HWND_TOP),
                    0,
                    0,
                    0,
                    0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                );
            }
        }
        let placed = client_rect(p.editor);
        trace(
            "place",
            p.frame,
            p.editor,
            &format!("show={} placed={placed:?} frame_rect={:?}", p.show, p.frame_rect),
        );
        update_overlay(p, editor, placed);
        (placed, false)
    }
}

fn with_frame<T>(app: &AppHandle, label: &str, f: impl FnOnce(&mut Frame) -> T) -> Option<T> {
    let frames = app.state::<Frames>();
    let mut guard = frames.store.lock().unwrap();
    guard.frames.get_mut(label).map(f)
}

fn frame_label(instance_id: i64, patcher: bool) -> String {
    if patcher { format!("plugin-frame-instance-{instance_id}") } else { LABEL.to_string() }
}

// Whether a webview label belongs to a plugin frame. Any other caller of a command (the
// main page, whatever its label is) counts as main.
fn is_frame_label(label: &str) -> bool {
    label == LABEL || label.starts_with("plugin-frame-instance-")
}

fn label_for_hwnd(app: &AppHandle, raw: isize) -> Option<String> {
    app.state::<Frames>().store.lock().unwrap().frames.iter()
        .find_map(|(label, frame)| (frame.hwnd == raw).then(|| label.clone()))
}

fn relayout_all(app: &AppHandle) {
    let labels: Vec<String> = {
        let frames = app.state::<Frames>();
        let guard = frames.store.lock().unwrap();
        guard.frames.keys().cloned().collect()
    };
    for label in labels { relayout(app, &label); }
}

fn hide_or_close(app: &AppHandle, label: &str) {
    let patcher = with_frame(app, label, |f| {
        if !f.patcher { return None; }
        f.hidden = true;
        f.shown_at = None;
        f.revealed = false;
        f.placed = None;
        f.status = FrameStatus::Loading;
        f.mode = Mode::Normal; // closed to the app: a minimized one is not minimized any more
        Some((f.hwnd, f.editor.as_ref().map_or(0, |e| e.hwnd), f.overlay, f.plugin_id))
    }).flatten();
    if let Some((frame, editor, overlay, id)) = patcher {
        announce(app, label);
        unsafe {
            let _ = ShowWindow(hwnd(overlay), SW_HIDE);
            if editor != 0 {
                let _ = ShowWindow(hwnd(editor), SW_HIDE);
            }
            let _ = ShowWindow(hwnd(frame), SW_HIDE);
        }
        let _ = app.emit_to("main", CLOSED_EVENT, Closed { plugin_id: id, instance_id: Some(id), patcher: true });
    } else { close(app, label, None); }
}

// Mode switches can temporarily hide the Single editor without closing it.
fn hide_frame(app: &AppHandle, label: &str) {
    if let Some((frame, editor, overlay, was_min, closed)) = with_frame(app, label, |f| {
        f.hidden = true;
        f.shown_at = None;
        f.revealed = false;
        f.placed = None;
        f.status = FrameStatus::Loading;
        let was_min = f.mode == Mode::Minimize;
        f.mode = Mode::Normal;
        let closed = Closed {
            plugin_id: f.plugin_id,
            instance_id: f.patcher.then_some(f.plugin_id),
            patcher: f.patcher,
        };
        (f.hwnd, f.editor.as_ref().map_or(0, |e| e.hwnd), f.overlay, was_min, closed)
    }) {
        announce(app, label);
        if was_min {
            announce_minimized(app, label);
        }
        // Hidden by the app: the header chip goes until plugin_frame_open shows it again.
        let _ = app.emit_to("main", CLOSED_EVENT, closed);
        unsafe {
            let _ = ShowWindow(hwnd(overlay), SW_HIDE);
            if editor != 0 {
                let _ = ShowWindow(hwnd(editor), SW_HIDE);
            }
            let _ = ShowWindow(hwnd(frame), SW_HIDE);
        }
    }
}

fn maybe_verify_and_reveal(app: &AppHandle, label: &str, p: &Plan) {
    // Wait until the container window itself has been visible long enough for
    // WebView2 to composite its chrome + "Loading…" placeholder (`watch` retries every 50 ms).
    let frame_settled = with_frame(app, label, |f| {
        f.shown_at.is_some_and(|t| t.elapsed() >= Duration::from_millis(120))
    })
    .unwrap_or(false);
    if !frame_settled {
        return;
    }
    unsafe {
        let _ = DwmFlush();
    }
    if !verify_adopted(p.frame, p.editor, p.viewport) {
        return;
    }
    let revealed_now = with_frame(app, label, |f| {
        if f.gen != p.gen || f.hidden || f.revealed || !f.shown {
            return false;
        }
        f.revealed = true;
        f.status = FrameStatus::Ready;
        true
    });
    if revealed_now == Some(true) {
        // The placeholder stays until the editor is uncloaked and has had a
        // moment to paint; hiding it first showed the frame's black page.
        post_reveal(p.frame, p.editor);
        let (app, label, editor) = (app.clone(), label.to_string(), p.editor);
        std::thread::spawn(move || {
            let start = Instant::now();
            while is_window(editor)
                && is_cloaked(editor)
                && start.elapsed() < Duration::from_millis(800)
            {
                std::thread::sleep(Duration::from_millis(10));
            }
            std::thread::sleep(Duration::from_millis(150));
            announce(&app, &label);
        });
    }
}

// Puts frame and editor where the current mode wants them (main thread).
// A plugin that keeps a size of its own gets the frame fitted around it.
fn relayout(app: &AppHandle, label: &str) {
    let mut last_plan: Option<Plan> = None;
    let mut last_placed: Option<Rect> = None;
    let mut last_hung = false;
    for _ in 0..3 {
        let Some(client) = main_client() else { return };
        let Some(p) = with_frame(app, label, |f| (!f.hidden).then(|| plan(f, client))).flatten() else {
            return;
        };
        let (placed, hung) = apply(&p);
        if left_minimize(p.frame, p.minimized) {
            repaint_restored(p.frame, p.editor, p.overlay);
        }
        let mut told_view = None;
        let mut told_status = false;
        let again = with_frame(app, label, |f| {
            if f.gen != p.gen {
                return false;
            }
            if p.show && f.shown_at.is_none() {
                f.shown_at = Some(Instant::now());
            }
            if p.editor != 0 && p.show {
                f.framed = true;
            }
            f.raised |= p.raise;
            f.placed = placed;
            f.scroll = p.scroll;
            let next_status = if hung {
                FrameStatus::Hung
            } else if f.revealed {
                FrameStatus::Ready
            } else {
                FrameStatus::Loading
            };
            if f.status != next_status {
                f.status = next_status;
                told_status = true;
            }
            if f.view != p.view {
                f.view = p.view;
                told_view = Some(p.view);
            }
            match (p.editor_rect, placed) {
                (Some(want), Some(got)) if (got.w, got.h) != (want.w, want.h) => {
                    if let Some(ed) = f.editor.as_mut() {
                        ed.size = (got.w, got.h);
                    }
                    true
                }
                _ => false,
            }
        });
        if let Some(view) = told_view {
            let _ = app.emit_to(label, VIEW_EVENT, view);
        }
        if told_status {
            announce(app, label);
        }
        last_plan = Some(p);
        last_placed = placed;
        last_hung = hung;
        if again != Some(true) {
            break;
        }
    }
    if let Some(p) = last_plan {
        if p.reveal && !last_hung && last_placed.is_some() {
            maybe_verify_and_reveal(app, label, &p);
        }
    }
}

// ---------- the bypass overlay ----------

const OVERLAY_ALPHA: u8 = 168; // of 255: the editor stays visible underneath, darkened
                               // The palette's Black (#0a0908) and White Smoke (#f2f4f3), as COLORREF (0x00BBGGRR).
const OVERLAY_BG: u32 = 0x0008_090a;
const OVERLAY_FG: u32 = 0x00f3_f4f2;

unsafe extern "system" fn overlay_proc(
    h: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    match msg {
        WM_PAINT => {
            let mut ps = PAINTSTRUCT::default();
            let dc = BeginPaint(h, &mut ps);
            let mut r = RECT::default();
            let _ = GetClientRect(h, &mut r);
            let brush = CreateSolidBrush(COLORREF(OVERLAY_BG));
            FillRect(dc, &r, brush);
            let _ = DeleteObject(HGDIOBJ(brush.0));
            let dpi = GetDpiForWindow(h).max(96) as i32;
            let font = CreateFontW(
                -(22 * dpi / 96),
                0,
                0,
                0,
                600,
                0,
                0,
                0,
                DEFAULT_CHARSET,
                OUT_DEFAULT_PRECIS,
                CLIP_DEFAULT_PRECIS,
                CLEARTYPE_QUALITY,
                0,
                w!("Segoe UI"),
            );
            let old = SelectObject(dc, HGDIOBJ(font.0));
            SetBkMode(dc, TRANSPARENT);
            SetTextColor(dc, COLORREF(OVERLAY_FG));
            let mut text: Vec<u16> = "Bypassed".encode_utf16().collect();
            DrawTextW(
                dc,
                &mut text,
                &mut r,
                DT_CENTER | DT_VCENTER | DT_SINGLELINE,
            );
            SelectObject(dc, old);
            let _ = DeleteObject(HGDIOBJ(font.0));
            let _ = EndPaint(h, &ps);
            LRESULT(0)
        }
        WM_ERASEBKGND => LRESULT(1),
        // Takes clicks without activating anything: the plugin is out of play while bypassed.
        WM_MOUSEACTIVATE => LRESULT(MA_NOACTIVATEANDEAT as isize),
        WM_SETCURSOR => {
            if let Ok(c) = LoadCursorW(None, IDC_ARROW) {
                SetCursor(Some(c));
            }
            LRESULT(1)
        }
        WM_SIZE => {
            let _ = InvalidateRect(Some(h), None, true);
            DefWindowProcW(h, msg, wparam, lparam)
        }
        _ => DefWindowProcW(h, msg, wparam, lparam),
    }
}

// A hidden overlay window owned by the editor (owned windows stay above their
// owner), main thread. 0 if it couldn't be made.
fn create_overlay(editor: isize) -> isize {
    static CLASS: OnceLock<bool> = OnceLock::new();
    unsafe {
        let class = w!("VEXTBypassOverlay");
        let registered = *CLASS.get_or_init(|| {
            let wc = WNDCLASSW {
                lpfnWndProc: Some(overlay_proc),
                lpszClassName: class,
                ..Default::default()
            };
            RegisterClassW(&wc) != 0
        });
        if !registered || !is_window(editor) {
            return 0;
        }
        match CreateWindowExW(
            WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
            class,
            w!("Bypassed"),
            WS_POPUP,
            0,
            0,
            1,
            1,
            Some(hwnd(editor)),
            None,
            None,
            None,
        ) {
            Ok(h) => {
                let _ = SetLayeredWindowAttributes(h, COLORREF(0), OVERLAY_ALPHA, LWA_ALPHA);
                h.0 as isize
            }
            Err(_) => 0,
        }
    }
}

fn destroy_overlay(overlay: isize) {
    if is_window(overlay) {
        unsafe {
            let _ = DestroyWindow(hwnd(overlay));
        }
    }
}

// ---------- resizing by the frame's edges ----------

// The frame is resizable (its invisible borders) only for a resizable editor in
// the normal mode (main thread).
fn sync_resizable(f: &Frame) {
    let resizable = f.editor.as_ref().is_some_and(|e| e.resizable);
    let _ = f
        .window
        .set_resizable(resizable && f.mode == Mode::Normal);
}

// WM_SIZING on the frame (main thread): `r` is the window rect the user's drag
// proposes. The editor is resized to fit it (within the main window), and `r`
// is changed to fit what the plugin accepted, anchored on the dragged edge.
// Returns whether `r` was handled.
fn on_sizing(app: &AppHandle, label: &str, edge: u32, r: &mut RECT) -> bool {
    let Some(client) = main_client() else {
        return false;
    };
    let Some((frame, editor, c)) = with_frame(app, label, |f| {
        let ed = f.editor.as_ref().filter(|e| e.resizable)?;
        (f.mode == Mode::Normal).then(|| (f.hwnd, ed.hwnd, chrome(f)))
    })
    .flatten() else {
        return false;
    };
    if !is_window(editor) || unsafe { IsHungAppWindow(hwnd(editor)).as_bool() } {
        return false;
    }
    let (l, t, rr, b) = insets(frame);
    // The proposed content (client) rect, then the editor's share of it (the
    // body, between the title bar and the control bar).
    let content = Rect {
        x: r.left + l,
        y: r.top + t,
        w: r.right - r.left - l - rr,
        h: r.bottom - r.top - t - b,
    };
    let want_w = content.w.clamp(1, client.w);
    let want_h = (content.h - c.bars()).clamp(1, (client.h - c.bars()).max(1));
    let target = window_for_client(
        editor,
        Rect {
            x: content.x,
            y: content.y + c.title,
            w: want_w,
            h: want_h,
        },
    );
    unsafe {
        let _ = SetWindowPos(
            hwnd(editor),
            None,
            target.x,
            target.y,
            target.w,
            target.h,
            SWP_NOACTIVATE | SWP_NOZORDER | SWP_NOOWNERZORDER,
        );
    }
    // What the plugin settled on (its minimum, maximum, steps or aspect ratio).
    let Some(got) = client_rect(editor) else {
        return false;
    };
    let new_w = got.w.max(c.min_w) + l + rr;
    let new_h = c.bars() + got.h + t + b;
    let from_left = matches!(edge, WMSZ_LEFT | WMSZ_TOPLEFT | WMSZ_BOTTOMLEFT);
    let from_top = matches!(edge, WMSZ_TOP | WMSZ_TOPLEFT | WMSZ_TOPRIGHT);
    if from_left {
        r.left = r.right - new_w;
    } else {
        r.right = r.left + new_w;
    }
    if from_top {
        r.top = r.bottom - new_h;
    } else {
        r.bottom = r.top + new_h;
    }
    let _ = with_frame(app, label, |f| {
        if let Some(ed) = f.editor.as_mut() {
            ed.size = (got.w, got.h);
        }
        f.offset = (r.left + l - client.x, r.top + t - client.y);
    });
    true
}

// Renews the worker's foreground permission when the frame is activated. The
// activation can arrive while a command holds the frames lock (a ShowWindow
// inside it), so the lock is only tried: a missed renewal is retried on the
// next activation.
fn renew_foreground_permission(h: HWND) {
    let Some(app) = APP.get() else { return };
    let frames = app.state::<Frames>();
    let editor = match frames.store.try_lock() {
        Ok(guard) => guard
            .frames
            .values()
            .find(|f| f.hwnd == h.0 as isize)
            .and_then(|f| f.editor.as_ref().map(|e| e.hwnd)),
        Err(_) => None,
    };
    if let Some(ed) = editor {
        allow_worker_foreground(ed);
    }
}

// The frame window's procedure in front of tao's (SetWindowSubclass; main thread).
unsafe extern "system" fn frame_subclass(
    h: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
    _id: usize,
    _data: usize,
) -> LRESULT {
    if msg == hotkey_message() {
        if let Some(app) = APP.get() {
            let _ = app.emit_to(
                "main",
                SPACE_EVENT,
                Space {
                    seq: wparam.0 as u64,
                    instance_id: label_for_hwnd(app, h.0 as isize).and_then(|label| with_frame(app, &label, |f| f.patcher.then_some(f.plugin_id)).flatten()),
                },
            );
        }
        return LRESULT(0);
    }
    if msg == WM_ACTIVATE && wparam.0 & 0xFFFF != 0 {
        renew_foreground_permission(h);
    }
    if msg == WM_SIZING && lparam.0 != 0 {
        if let Some(app) = APP.get() {
            if let Some(label) = label_for_hwnd(app, h.0 as isize) {
                if on_sizing(app, &label, wparam.0 as u32, &mut *(lparam.0 as *mut RECT)) {
                    return LRESULT(1);
                }
            }
        }
    }
    DefSubclassProc(h, msg, wparam, lparam)
}

// Runs `f` on the main thread and hands its result back to the command.
async fn on_main<T: Send + 'static>(
    app: &AppHandle,
    f: impl FnOnce(&AppHandle) -> T + Send + 'static,
) -> Result<T, String> {
    let (tx, mut rx) = tauri::async_runtime::channel(1);
    let handle = app.clone();
    app.run_on_main_thread(move || {
        let _ = tx.try_send(f(&handle));
    })
    .map_err(|e| e.to_string())?;
    rx.recv().await.ok_or_else(|| "VEXT is closing".to_string())
}

fn info(f: &Frame) -> FrameInfo {
    let at = client_rect(f.hwnd).unwrap_or_default();
    FrameInfo {
        plugin_id: f.plugin_id,
        instance_id: f.patcher.then_some(f.plugin_id),
        name: f.name.clone(),
        mode: f.mode,
        status: f.status,
        title_height: TITLE_HEIGHT,
        controls_height: CONTROLS_HEIGHT,
        scrollbar: SCROLLBAR,
        view: f.view,
        resizable: f.editor.as_ref().is_some_and(|e| e.resizable),
        x: at.x,
        y: at.y,
    }
}

fn announce(app: &AppHandle, label: &str) {
    if let Some(info) = with_frame(app, label, |f| info(f)) {
        let _ = app.emit_to(label, INFO_EVENT, info);
    }
}

// Tells the main window's header chip the frame's minimized state (call after it changed).
fn announce_minimized(app: &AppHandle, label: &str) {
    if let Some(p) = with_frame(app, label, |f| minimized_of(f)) {
        let _ = app.emit_to("main", MINIMIZED_EVENT, p);
    }
}

// Closes the frame (with `gen`: only if it's still that one), giving a
// still-open editor its own window back (kept hidden), and tells the main page.
fn close(app: &AppHandle, label: &str, gen: Option<u64>) {
    let frame = {
        let frames = app.state::<Frames>();
        let mut guard = frames.store.lock().unwrap();
        if gen.is_some_and(|g| guard.frames.get(label).map(|f| f.gen) != Some(g)) {
            return;
        }
        guard.ready_pages.remove(label);
        guard.frames.remove(label)
    };
    let Some(f) = frame else { return };
    destroy_overlay(f.overlay);
    if let Some(ed) = f.editor {
        unsafe { ed.release() };
    }
    let _ = f.window.destroy();
    let _ = app.emit_to(
        "main",
        CLOSED_EVENT,
        Closed {
            plugin_id: f.plugin_id,
            instance_id: f.patcher.then_some(f.plugin_id),
            patcher: f.patcher,
        },
    );
}

fn handle_watch_hung(app: &AppHandle, label: &str, gen: u64, hung: bool, status: FrameStatus) {
    if (hung && status == FrameStatus::Hung) || (!hung && status != FrameStatus::Hung) {
        return;
    }
    let a = app.clone();
    let key = label.to_string();
    let _ = app.run_on_main_thread(move || {
        let changed = with_frame(&a, &key, |f| {
            if f.gen != gen {
                return false;
            }
            f.status = if hung {
                FrameStatus::Hung
            } else if f.revealed {
                FrameStatus::Ready
            } else {
                FrameStatus::Loading
            };
            true
        });
        if changed == Some(true) {
            announce(&a, &key);
            if !hung {
                relayout(&a, &key);
            }
        }
    });
}

// Watches one editor (one frame generation): closes the frame when the editor
// window disappears, tracks hung/recovery state, and refits when resized.
// The 3 s watchdog logs if still waiting, but never reveals or force-shows.
fn watch(app: AppHandle, label: String, gen: u64, editor: isize) {
    std::thread::spawn(move || {
        let mut ticks = 0u32;
        loop {
            std::thread::sleep(POLL);
            ticks = ticks.saturating_add(1);
            let Some((frame_hwnd, placed, shown, revealed, hidden, mode, status)) =
                with_frame(&app, &label, |f| {
                    (f.gen == gen).then_some((
                        f.hwnd,
                        f.placed,
                        f.shown,
                        f.revealed,
                        f.hidden,
                        f.mode,
                        f.status,
                    ))
                })
                .flatten()
            else {
                return; // closed, or another editor took the frame
            };
            if !is_window(editor) {
                let a = app.clone();
                let key = label.clone();
                let _ = app.run_on_main_thread(move || close(&a, &key, Some(gen)));
                return;
            }
            if hidden {
                continue;
            }
            let hung = unsafe { IsHungAppWindow(hwnd(editor)).as_bool() };
            handle_watch_hung(&app, &label, gen, hung, status);
            if ticks == WATCHDOG_AFTER && (!shown || !revealed) {
                eprintln!(
                    "[plugin-frame] 3s watchdog: label={label} frame=0x{frame_hwnd:x} editor=0x{editor:x} shown={shown} revealed={revealed} hung={hung} placed={placed:?}"
                );
                trace(
                    "watchdog-3s",
                    frame_hwnd,
                    editor,
                    &format!("label={label} shown={shown} revealed={revealed} hung={hung}"),
                );
            }
            if hung || mode == Mode::Minimize || main_client().is_none() {
                continue;
            }
            let now = client_rect(editor);
            let retry_place = placed.is_none();
            let resized = placed.is_some() && now != placed;
            let retry_reveal = shown && !revealed && placed.is_some();
            if retry_place || resized || retry_reveal {
                let a = app.clone();
                let key = label.clone();
                let _ = app.run_on_main_thread(move || {
                    let ok = with_frame(&a, &key, |f| {
                        if f.gen != gen {
                            return false;
                        }
                        if let Some(r) = client_rect(editor).filter(|_| resized) {
                            if f.mode == Mode::Normal {
                                if let Some(ed) = f.editor.as_mut() {
                                    ed.size = (r.w, r.h);
                                }
                            }
                        }
                        true
                    });
                    if ok == Some(true) {
                        relayout(&a, &key);
                    }
                });
            }
        }
    });
}

fn mark_page_ready(store: &mut FrameStore, label: String, win_gen: u64) -> bool {
    store.ready_pages.insert(label.clone(), win_gen);
    match store.frames.get_mut(&label) {
        Some(f) if f.win_gen == win_gen => !std::mem::replace(&mut f.shown, true),
        _ => false,
    }
}

fn page_loaded(app: &AppHandle, label: String, win_gen: u64) {
    let a = app.clone();
    let _ = app.run_on_main_thread(move || {
        let (first, frame_hwnd) = {
            let frames = a.state::<Frames>();
            let mut guard = frames.store.lock().unwrap();
            let first = mark_page_ready(&mut guard, label.clone(), win_gen);
            let hwnd_val = guard.frames.get(&label).map_or(0, |f| f.hwnd);
            (first, hwnd_val)
        };
        trace(
            "page-load",
            frame_hwnd,
            0,
            &format!("label={label} win_gen={win_gen} first={first}"),
        );
        if first {
            relayout(&a, &label);
        }
    });
}

fn initial_window_geometry(expected: (i32, i32)) -> (f64, f64, Option<(f64, f64)>) {
    let main = MAIN.load(Ordering::Relaxed);
    let s = if is_window(main) { scale(main) } else { 1.0 };
    let bars_phys = ((TITLE_HEIGHT + CONTROLS_HEIGHT) * s).round() as i32;
    let min_w_phys = (MIN_WIDTH * s).round() as i32;
    if let Some(c) = main_client() {
        let max_body_h = (c.h - bars_phys).max(1);
        let body_w = expected.0.max(min_w_phys).min(c.w);
        let body_h = expected.1.min(max_body_h).max(1);
        let win_w = body_w as f64 / s;
        let win_h = (body_h + bars_phys) as f64 / s;
        let pos_x = (c.x + ((c.w - body_w) / 2).max(0)) as f64 / s;
        let pos_y = (c.y + ((c.h - (body_h + bars_phys)) / 2).max(0)) as f64 / s;
        (win_w, win_h, Some((pos_x, pos_y)))
    } else {
        (
            (expected.0 as f64).max(MIN_WIDTH),
            (expected.1 as f64).max(100.0) + TITLE_HEIGHT + CONTROLS_HEIGHT,
            None,
        )
    }
}

fn create_window(
    app: &AppHandle,
    label: &str,
    plugin_id: i64,
    name: &str,
    patcher: bool,
    expected: (i32, i32),
) -> Result<(WebviewWindow, u64), String> {
    // The main window by its handle: once it holds the browser webview too it
    // is no longer a single-webview window, so get_webview_window("main")
    // finds nothing (and owner() needs one).
    let main = MAIN.load(Ordering::Relaxed);
    if !is_window(main) {
        return Err("the main window is gone".into());
    }
    let win_gen = WINDOW_GEN.fetch_add(1, Ordering::Relaxed) + 1;
    {
        app.state::<Frames>().store.lock().unwrap().ready_pages.remove(label);
    }
    // id and name in the address too, so the title bar and placeholder have them on first paint.
    let query = Url::parse_with_params(
        "http://x/",
        &[("id", plugin_id.to_string()), ("name", name.to_string()), ("patcher", patcher.to_string())],
    )
    .ok()
    .and_then(|u| u.query().map(str::to_string))
    .unwrap_or_default();
    let (init_w, init_h, pos) = initial_window_geometry(expected);
    let mut builder = crate::harden_app_page(WebviewWindowBuilder::new(
        app,
        label,
        WebviewUrl::App(format!("{PAGE}?{query}").into()),
    ))
    .title(format!("{name} - VEXT"))
    .decorations(false)
    .shadow(true)
    .resizable(false)
    .maximizable(false)
    .minimizable(false)
    .skip_taskbar(true)
    .visible(false)
    .focused(false)
    .inner_size(init_w, init_h)
    .owner_raw(hwnd(main))
    .on_page_load(move |w, payload| {
        if payload.event() == PageLoadEvent::Finished {
            page_loaded(w.app_handle(), w.label().to_string(), win_gen);
        }
    });
    if let Some((px, py)) = pos {
        builder = builder.position(px, py);
    }
    let window = builder.build().map_err(|e| e.to_string())?;
    let frame_hwnd = window.hwnd().map(|h| h.0 as isize).unwrap_or(0);
    trace(
        "create",
        frame_hwnd,
        0,
        &format!("label={label} win_gen={win_gen} size={}x{}", expected.0, expected.1),
    );
    Ok((window, win_gen))
}

struct AttachArgs {
    window: WebviewWindow,
    win_gen: u64,
    frame_hwnd: isize,
    plugin_id: i64,
    patcher: bool,
    name: String,
    editor: Option<isize>,
    expected: (i32, i32),
}

fn attach_pending(old: Option<Frame>, args: AttachArgs, gen: u64, page_ready: bool) -> Frame {
    let (offset, shown, shown_at) = match old {
        Some(o) => {
            destroy_overlay(o.overlay);
            if let Some(ed) = o.editor {
                unsafe { ed.release() };
            }
            let keep_at = (!o.hidden).then_some(o.shown_at).flatten();
            (o.offset, o.shown || page_ready, keep_at)
        }
        None => {
            let off = main_client().map_or((40, 40), |c| {
                let b_w = args.expected.0.max(MIN_WIDTH as i32).min(c.w);
                let b_h = args.expected.1.min((c.h - (TITLE_HEIGHT + CONTROLS_HEIGHT) as i32).max(1));
                (((c.w - b_w) / 2).max(0), ((c.h - b_h - (TITLE_HEIGHT + CONTROLS_HEIGHT) as i32) / 2).max(0))
            });
            (off, page_ready, None)
        }
    };
    Frame {
        gen,
        win_gen: args.win_gen,
        plugin_id: args.plugin_id,
        patcher: args.patcher,
        hidden: false,
        name: args.name,
        window: args.window,
        hwnd: args.frame_hwnd,
        editor: None,
        pending_size: args.expected,
        status: FrameStatus::Loading,
        mode: Mode::Normal,
        offset,
        shown,
        shown_at,
        raised: false,
        framed: false,
        placed: None,
        revealed: false,
        bypassed: false,
        overlay: 0,
        scroll: (0, 0),
        view: None,
    }
}

fn attach_editor(
    old: Option<Frame>,
    args: AttachArgs,
    ed: isize,
    gen: u64,
    page_ready: bool,
) -> Result<Frame, String> {
    let reused = old.is_some();
    let same_editor = old
        .as_ref()
        .and_then(|o| o.editor.as_ref())
        .filter(|e| e.hwnd == ed)
        .map(|e| (e.style, e.ex_style, e.owner));
    let already_live = old.as_ref().is_some_and(|o| {
        o.editor.as_ref().is_some_and(|e| e.hwnd == ed) && !o.hidden && o.revealed
    });
    if already_live {
        let o = old.expect("checked above");
        return Ok(Frame {
            gen,
            win_gen: args.win_gen,
            plugin_id: args.plugin_id,
            hidden: false,
            name: args.name,
            shown: o.shown || page_ready,
            view: None,
            ..o
        });
    }
    if same_editor.is_some() || !is_cloaked(ed) {
        // Re-cloak and re-arm holding before re-parenting so the editor
        // is never visible outside its container during re-adoption.
        let _ = post_hold(args.frame_hwnd, ed);
    }
    let prev_offset_shown = old.as_ref().map(|o| (o.offset, o.shown, (!o.hidden).then_some(o.shown_at).flatten()));
    if let Some(o) = old {
        destroy_overlay(o.overlay);
        if same_editor.is_none() {
            if let Some(prev_ed) = o.editor {
                unsafe { prev_ed.release() };
            }
        }
    }
    let taken = match unsafe { Editor::adopt(ed, args.frame_hwnd, args.expected, same_editor) } {
        Ok(e) => e,
        Err(err) => {
            if reused {
                let _ = args.window.destroy();
            }
            return Err(err);
        }
    };
    let mut f = Frame {
        gen,
        win_gen: args.win_gen,
        plugin_id: args.plugin_id,
        patcher: args.patcher,
        hidden: false,
        name: args.name,
        window: args.window,
        hwnd: args.frame_hwnd,
        editor: Some(taken),
        pending_size: args.expected,
        status: FrameStatus::Loading,
        mode: Mode::Normal,
        offset: (0, 0),
        shown: page_ready,
        shown_at: None,
        raised: false,
        framed: false,
        placed: None,
        revealed: false,
        bypassed: false,
        overlay: 0,
        scroll: (0, 0),
        view: None,
    };
    match prev_offset_shown {
        Some((off, sh, at)) => {
            f.offset = off;
            f.shown = sh || page_ready;
            f.shown_at = at;
        }
        None => {
            f.offset = main_client().map_or((40, 40), |c| {
                let (w, h) = frame_size(&f, c);
                (((c.w - w) / 2).max(0), ((c.h - h) / 2).max(0))
            });
        }
    }
    Ok(f)
}

// Hands the editor (or pending container) to the frame window (main thread).
fn attach(app: &AppHandle, args: AttachArgs) -> Result<(), String> {
    if let Some(ed) = args.editor {
        check_editor(ed)?;
    }
    let label = args.window.label().to_string();
    let (old, page_ready) = {
        let frames = app.state::<Frames>();
        let mut guard = frames.store.lock().unwrap();
        let ready = guard.ready_pages.get(&label).copied() == Some(args.win_gen);
        (guard.frames.remove(&label), ready)
    };
    let reused = old.is_some();
    if reused {
        let _ = args.window.set_title(&format!("{} - VEXT", args.name));
    }
    let gen = GENERATION.fetch_add(1, Ordering::Relaxed) + 1;
    let editor_hwnd = args.editor;
    let frame = match editor_hwnd {
        None => attach_pending(old, args, gen, page_ready),
        Some(ed) => attach_editor(old, args, ed, gen, page_ready)?,
    };
    // WM_SIZING for resizing by the frame's edges (installed once per frame window;
    // only the window's own thread may subclass it: this is the main thread).
    unsafe {
        let _ = SetWindowSubclass(hwnd(frame.hwnd), Some(frame_subclass), SUBCLASS_ID, 0);
    }
    sync_resizable(&frame);
    app.state::<Frames>().store.lock().unwrap().frames.insert(label.clone(), frame);
    relayout(app, &label);
    if reused {
        announce(app, &label);
    }
    if let Some(ed) = editor_hwnd {
        watch(app.clone(), label, gen, ed);
    }
    Ok(())
}

// ---------- commands ----------

#[tauri::command]
pub async fn plugin_frame_open(
    app: AppHandle,
    plugin_id: i64,
    name: String,
    hwnd: Option<i64>,
    width: Option<f64>,
    height: Option<f64>,
    mode: Option<String>,
) -> Result<(), String> {
    let patcher = mode.as_deref() == Some("patcher");
    let label = frame_label(plugin_id, patcher);
    let frames = app.state::<Frames>();
    let _serial = frames.open.lock().await;
    let editor = hwnd.filter(|&h| h != 0).map(|h| h as isize);
    if let Some(ed) = editor {
        check_editor(ed)?;
    }
    let expected = expected_editor_size(width, height, editor);
    let existing = with_frame(&app, &label, |f| (f.window.clone(), f.win_gen));
    let (window, win_gen) = match existing {
        Some(pair) => pair,
        None => {
            // A frame closed a moment ago may still be on its way out. Waited for on a
            // blocking thread: an async command must not sleep on the runtime.
            let closing = app.clone();
            let closing_label = label.clone();
            tauri::async_runtime::spawn_blocking(move || {
                for _ in 0..40 {
                    if closing.get_webview_window(&closing_label).is_none() {
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(25));
                }
            })
            .await
            .map_err(|e| e.to_string())?;
            create_window(&app, &label, plugin_id, &name, patcher, expected)?
        }
    };
    let frame_hwnd = window.hwnd().map_err(|e| e.to_string())?.0 as isize;
    // Opened again: shown at once, not minimized. The chip's minimized state is ended for it.
    let note = Minimized {
        minimized: false,
        name: name.clone(),
        plugin_id,
        instance_id: patcher.then_some(plugin_id),
        patcher,
    };
    let reopen = label.clone();
    let result = on_main(&app, move |app| {
        let was_min = with_frame(app, &reopen, |f| {
            let was = f.mode == Mode::Minimize;
            f.mode = Mode::Normal;
            f.raised = false; // on top when shown
            was
        })
        .unwrap_or(false);
        let r = attach(
            app,
            AttachArgs {
                window,
                win_gen,
                frame_hwnd,
                plugin_id,
                patcher,
                name,
                editor,
                expected,
            },
        );
        if r.is_ok() {
            let _ = app.emit_to("main", OPENED_EVENT, note.clone());
        }
        if was_min {
            let _ = app.emit_to("main", MINIMIZED_EVENT, note);
        }
        r
    })
    .await?;
    if result.is_err() && with_frame(&app, &label, |_| ()).is_none() {
        // Nothing went into a new window: don't leave it behind.
        if let Some(w) = app.get_webview_window(&label) {
            let _ = w.destroy();
        }
    }
    result
}

// A Webview, not a Window: the main page is a webview of the main window, which also holds
// the browser's webview, so it is not a WebviewWindow (the command would be refused).
#[tauri::command]
pub async fn plugin_frame_close(app: AppHandle, webview: Webview, plugin_id: Option<i64>, mode: Option<String>, dispose: Option<bool>, hide: Option<bool>) -> Result<(), String> {
    let from_main = !is_frame_label(webview.label());
    let label = if from_main { frame_label(plugin_id.unwrap_or_default(), mode.as_deref() == Some("patcher")) } else { webview.label().to_string() };
    on_main(&app, move |app| {
        if hide.unwrap_or(false) && from_main { hide_frame(app, &label); }
        else if dispose.unwrap_or(false) && from_main { close(app, &label, None); }
        else { hide_or_close(app, &label); }
    }).await
}

// x, y: where the frame content's (client area's) top-left should go, on
// screen, physical px (the page's screenX deltas times devicePixelRatio). Kept
// inside the main window's client area.
#[tauri::command]
pub async fn plugin_frame_move(app: AppHandle, window: WebviewWindow, x: f64, y: f64) -> Result<(), String> {
    let label = window.label().to_string();
    on_main(&app, move |app| {
        let Some(client) = main_client() else { return };
        let moved = with_frame(app, &label, |f| {
            let (w, h) = frame_size(f, client);
            // Clamped here, so a drag past an edge comes back from the edge.
            let (cx, cy) = clamp(client, x.round() as i32, y.round() as i32, w, h);
            f.offset = (cx - client.x, cy - client.y);
            true
        });
        if moved == Some(true) {
            relayout(app, &label);
        }
    })
    .await
}

// 'minimize' toggles its own frame (again = back to normal); 'restore' is normal;
// 'toggle' flips whichever way the frame is. Returns the mode now: 'normal' | 'minimize'.
// From the main window (the header chip): 'restore' takes the minimized frame, 'toggle'
// the most recently opened frame, and the frame is raised and focused when it shows.
#[tauri::command]
pub async fn plugin_frame_toggle(app: AppHandle, webview: Webview, mode: String) -> Result<Toggled, String> {
    // None: flip (toggle).
    let wanted: Option<Mode> = match mode.as_str() {
        "minimize" => Some(Mode::Minimize),
        "restore" | "normal" => Some(Mode::Normal),
        "toggle" => None,
        _ => return Err(format!("unknown frame mode: {mode}")),
    };
    // The caller's label: a frame's own label, or anything else for the main page.
    let from_main = !is_frame_label(webview.label());
    if from_main && wanted == Some(Mode::Minimize) {
        return Err("only a plugin's own window minimizes it".to_string());
    }
    let own = webview.label().to_string();
    let now = on_main(&app, move |app| {
        let label = if !from_main {
            own.clone()
        } else if wanted == Some(Mode::Normal) {
            minimized_label(app)?
        } else {
            newest_label(app)?
        };
        let (now, window, resizable) = with_frame(app, &label, |f| {
            f.mode = match wanted {
                Some(w) if f.mode == w => Mode::Normal,
                Some(w) => w,
                None if f.mode == Mode::Normal => Mode::Minimize,
                None => Mode::Normal,
            };
            f.scroll = (0, 0);
            if f.mode == Mode::Normal {
                f.raised = false; // on top when shown again
            }
            (
                f.mode,
                f.window.clone(),
                f.editor.as_ref().is_some_and(|e| e.resizable) && f.mode == Mode::Normal,
            )
        })?;
        trace("toggle", 0, 0, &format!("label={label} from_main={from_main} wanted={wanted:?} now={now:?}"));
        // Outside the frame lock: changing the style can send window events (relayout).
        let _ = window.set_resizable(resizable);
        relayout(app, &label);
        if from_main && now == Mode::Normal {
            // The chip was clicked in the main window: the plugin comes up in front of it.
            let _ = window.set_focus();
        }
        announce(app, &label);
        announce_minimized(app, &label);
        Some(now)
    })
    .await?;
    now.map(|mode| Toggled { mode })
        .ok_or_else(|| "no plugin is open".to_string())
}

// Bypass on: a dark overlay over the editor's visible part that says so and
// takes the clicks (the plugin is out of the audio path); off: the editor
// again. Called by the frame's page: its B button, and its poll when the
// host's bypass changed otherwise.
#[tauri::command]
pub async fn plugin_frame_bypass(app: AppHandle, window: WebviewWindow, on: bool) -> Result<(), String> {
    let label = window.label().to_string();
    on_main(&app, move |app| {
        let Some((editor, overlay)) = with_frame(app, &label, |f| {
            f.bypassed = on;
            (f.editor.as_ref().map_or(0, |e| e.hwnd), f.overlay)
        }) else {
            return;
        };
        if on && editor != 0 && !is_window(overlay) {
            let made = create_overlay(editor);
            let _ = with_frame(app, &label, |f| {
                if f.editor.as_ref().map_or(0, |e| e.hwnd) == editor {
                    f.overlay = made;
                } else {
                    destroy_overlay(made);
                }
            });
        }
        relayout(app, &label);
    })
    .await
}

// x, y: how far the editor is scrolled in its viewport (physical px, the
// page's scrollLeft / scrollTop times devicePixelRatio); kept in range.
#[tauri::command]
pub async fn plugin_frame_scroll(app: AppHandle, window: WebviewWindow, x: f64, y: f64) -> Result<(), String> {
    let label = window.label().to_string();
    on_main(&app, move |app| {
        let changed = with_frame(app, &label, |f| {
            let want = (x.round() as i32, y.round() as i32);
            let moved = f.view.is_some() && want != f.scroll;
            if moved {
                f.scroll = want;
            }
            moved
        });
        if changed == Some(true) {
            relayout(app, &label);
        }
    })
    .await
}

#[tauri::command]
pub async fn plugin_frame_info(app: AppHandle, window: WebviewWindow) -> Option<FrameInfo> {
    with_frame(&app, window.label(), |f| info(f))
}

// The minimized frame, for the main window's header chip when it loads after the minimize.
#[tauri::command]
pub fn plugin_frame_minimized(app: AppHandle) -> Option<Minimized> {
    let label = newest_label(&app)?;
    with_frame(&app, &label, |f| minimized_of(f))
}

// ---------- main window ----------

pub fn remember_main(main: &WebviewWindow) {
    if let Ok(h) = main.hwnd() {
        MAIN.store(h.0 as isize, Ordering::Relaxed);
    }
    let _ = APP.set(main.app_handle().clone());
}

// Window events (main thread): the frame follows the main window, and a frame
// closed from outside (Alt+F4) closes like its close button does.
pub fn on_window_event(window: &Window, event: &WindowEvent) {
    let app = window.app_handle();
    let label = window.label();
    let is_frame = is_frame_label(label);
    match (label, event) {
        ("main", WindowEvent::Moved(_)) => relayout_all(app),
        ("main", WindowEvent::Resized(_)) => relayout_all(app),
        (_, WindowEvent::Resized(_)) if is_frame => {
            if with_frame(app, label, |f| {
                f.mode == Mode::Normal && f.editor.as_ref().is_some_and(|e| e.resizable)
            }) == Some(true)
            {
                relayout(app, label);
            }
        }
        (_, WindowEvent::CloseRequested { api, .. }) if is_frame => {
            api.prevent_close();
            hide_or_close(app, label);
        }
        (_, WindowEvent::Destroyed) if is_frame => close(app, label, None),
        (_, WindowEvent::ScaleFactorChanged { .. }) if is_frame || label == "main" => {
            let a = app.clone();
            std::thread::spawn(move || {
                let b = a.clone();
                let _ = a.run_on_main_thread(move || relayout_all(&b));
            });
        }
        _ => {}
    }
}

#[cfg(test)]
mod instance_tests {
    use super::{
        expected_size_or_default, frame_label, parse_trace_flag, rect_inside, rect_verified,
        FrameStore, Rect, DEFAULT_HEIGHT, DEFAULT_WIDTH,
    };

    #[test]
    fn labels_separate_instances_and_legacy_frame() {
        assert_ne!(frame_label(10, true), frame_label(11, true));
        assert_ne!(frame_label(10, true), frame_label(10, false));
        assert_eq!(frame_label(10, false), frame_label(11, false));
    }

    #[test]
    fn expected_size_prefers_explicit_then_client_then_default() {
        assert_eq!(
            expected_size_or_default(Some(500.0), Some(318.0), Some((800, 600))),
            (500, 318)
        );
        assert_eq!(
            expected_size_or_default(Some(0.0), Some(0.0), Some((720, 480))),
            (720, 480)
        );
        assert_eq!(
            expected_size_or_default(None, None, None),
            (DEFAULT_WIDTH, DEFAULT_HEIGHT)
        );
    }

    #[test]
    fn rect_inside_and_verified_checks_containment() {
        let frame = Rect { x: 800, y: 400, w: 640, h: 470 };
        let viewport = Rect { x: 800, y: 434, w: 640, h: 400 };
        let inside = Rect { x: 870, y: 475, w: 500, h: 318 };
        let outside = Rect { x: 208, y: 208, w: 500, h: 318 };
        let oversized = Rect { x: 800, y: 434, w: 900, h: 700 };

        assert!(rect_inside(inside, frame));
        assert!(!rect_inside(outside, frame));
        assert!(rect_verified(frame, inside, viewport, false));
        assert!(!rect_verified(frame, outside, viewport, false));
        assert!(!rect_verified(frame, oversized, viewport, false));
        assert!(rect_verified(frame, oversized, viewport, true));
    }

    #[test]
    fn ready_page_tracking_records_per_window_gen() {
        let mut store = FrameStore::default();
        store.ready_pages.insert("plugin-frame".into(), 1);
        assert_eq!(store.ready_pages.get("plugin-frame").copied(), Some(1));
        assert_ne!(store.ready_pages.get("plugin-frame").copied(), Some(2));
        store.ready_pages.remove("plugin-frame");
        assert!(!store.ready_pages.contains_key("plugin-frame"));
    }

    #[test]
    fn trace_flag_defaults_off_and_respects_values() {
        assert!(!parse_trace_flag(None));
        assert!(!parse_trace_flag(Some("")));
        assert!(!parse_trace_flag(Some("0")));
        assert!(!parse_trace_flag(Some("false")));
        assert!(!parse_trace_flag(Some("off")));
        assert!(parse_trace_flag(Some("1")));
        assert!(parse_trace_flag(Some("true")));
    }
}
