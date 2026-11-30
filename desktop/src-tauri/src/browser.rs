// The Playground's web browser: a second WebView2 placed inside the main
// window (Tauri multi-webview, `unstable` feature). The frontend owns the
// layout and the chrome (address bar, buttons): it reserves a rectangle and
// calls browser_place with it whenever it changes, and drives navigation with
// browser_go. This file owns the webview itself and reports its state.
//
// Commands that create or move the child webview MUST be async: a sync command
// runs on the UI thread, and add_child deadlocks waiting for that same thread.
//
// The browser shows remote sites, so it gets no IPC at all: the capabilities
// name the webviews "main" and "plugin-frame" only (never the window "main",
// which would include this child webview), and every app command needs a
// permission (build.rs AppManifest). It also can't reach VEXT's own pages:
// see allowed_web_navigation. A page's full screen fills the browser's rectangle,
// never the window: see contain_fullscreen.
//
// The browser has its OWN WebView2 environment (user data folder
// <app local data>\EBWebView-browser, see create): one environment is one
// browser process plus all its children, so (docs/NATIVE_BROWSER_CAPTURE_SPEC.md)
//  - native_capture can loop back exactly the browser's process tree, never VEXT's
//    own UI audio (which the main webview's tree also renders);
//  - the whole tree (browser, GPU, network, audio service, renderers) ends only when the
//    webview is closed by the user's own action; the browser is never closed or paused
//    because of inactivity (the idle close was removed: it cut playback).
// NOTE: this is a different profile from the one the browser used before, so the
// sites' logins in the Playground browser were reset once.
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::time::Duration;

use serde::Serialize;
use tauri::webview::{DownloadEvent, NewWindowResponse};
use tauri::{
    AppHandle, Emitter, LogicalPosition, LogicalSize, Manager, Url, WebviewBuilder, WebviewUrl,
};
use webview2_com::Microsoft::Web::WebView2::Win32::{
    ICoreWebView2, ICoreWebView2_11, ICoreWebView2_19, ICoreWebView2_8,
    COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_LOW, COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_NORMAL,
};
use webview2_com::{
    take_pwstr, AddScriptToExecuteOnDocumentCreatedCompletedHandler,
    CallDevToolsProtocolMethodCompletedHandler, ContainsFullScreenElementChangedEventHandler,
    DevToolsProtocolEventReceivedEventHandler, DocumentTitleChangedEventHandler,
    ExecuteScriptCompletedHandler, FocusChangedEventHandler, HistoryChangedEventHandler, NavigationCompletedEventHandler,
    NavigationStartingEventHandler, SourceChangedEventHandler,
};
use windows::core::{w, Interface, BOOL, HSTRING, PCWSTR, PWSTR};

use crate::allowed_web_navigation;

pub const LABEL: &str = "browser";
const HOME: &str = "https://www.youtube.com/";
const SEARCH: &str = "https://duckduckgo.com/";
const CAPTURE_JS: &str = include_str!("browser_capture.js");
const PAGE_JS: &str = include_str!("browser_page.js");
const STATE_EVENT: &str = "browser://state";

// Use the largest zoom at or below the current one that fits the measured
// document width. WebView2 supports zoom factors down to 0.25.
fn fit_zoom(current: f64, ratio: f64) -> f64 {
    (current * ratio.clamp(0.0, 1.0)).clamp(0.25, current.max(0.25))
}

#[derive(Clone, Default, PartialEq, Serialize)]
pub struct BrowserState {
    url: String,
    title: String,
    can_go_back: bool,
    can_go_forward: bool,
    loading: bool,
}

#[derive(Default)]
pub struct Browser {
    state: Mutex<BrowserState>,
    // Serializes browser_place: the first calls create the webview, and two
    // concurrent creations would collide on the label; later calls then apply
    // in the order the page sent them.
    place: tauri::async_runtime::Mutex<()>,
    // The browser has the keyboard (its controller's GotFocus / LostFocus).
    // Hidden, it would keep it: Space and every other key went to the page
    // nobody sees (a YouTube video paused and played behind the Analyzer)
    // instead of VEXT's own page. See browser_place.
    focused: AtomicBool,
    // The browser is shown (browser_place visible=true) as of the last call.
    visible: AtomicBool,
}

// What the backend's settings say about the browser (browser_capture_mode).
struct Prefs {
    script_only: bool,
}

const DEFAULT_PREFS: Prefs = Prefs { script_only: false };

// GET /api/settings over a plain socket (as fl_drag does): only browser_capture_mode is used.
// Any failure gives the defaults (auto). Blocking: call it from spawn_blocking.
fn read_prefs() -> Prefs {
    use std::io::{Read, Write};
    let config = crate::config();
    let Ok(mut socket) = std::net::TcpStream::connect(("127.0.0.1", config.port)) else {
        return DEFAULT_PREFS;
    };
    let _ = socket.set_read_timeout(Some(Duration::from_secs(3)));
    let _ = socket.set_write_timeout(Some(Duration::from_secs(3)));
    let request = format!(
        "GET /api/settings HTTP/1.0\r\nHost: 127.0.0.1\r\nX-VEXT-Token: {}\r\nConnection: close\r\n\r\n",
        config.token
    );
    if socket.write_all(request.as_bytes()).is_err() {
        return DEFAULT_PREFS;
    }
    let mut response = String::new();
    if socket.take(1 << 20).read_to_string(&mut response).is_err() {
        return DEFAULT_PREFS;
    }
    let Some((head, body)) = response.split_once("\r\n\r\n") else {
        return DEFAULT_PREFS;
    };
    if !head.lines().next().unwrap_or("").contains(" 200 ") {
        return DEFAULT_PREFS;
    }
    match serde_json::from_str::<serde_json::Value>(body) {
        Ok(value) => parse_prefs(&value),
        Err(_) => DEFAULT_PREFS,
    }
}

// The backend's audio activity (GET /api/browser/activity). A missing or malformed response
// is deliberately None: the memory trim must fail safe (see may_trim).
fn read_activity() -> Option<bool> {
    use std::io::{Read, Write};
    let config = crate::config();
    let address = std::net::SocketAddr::from(([127, 0, 0, 1], config.port));
    let Ok(mut socket) = std::net::TcpStream::connect_timeout(&address, Duration::from_secs(1)) else {
        return None;
    };
    let _ = socket.set_read_timeout(Some(Duration::from_secs(1)));
    let _ = socket.set_write_timeout(Some(Duration::from_secs(1)));
    let request = format!(
        "GET /api/browser/activity HTTP/1.0\r\nHost: 127.0.0.1\r\nX-VEXT-Token: {}\r\nConnection: close\r\n\r\n",
        config.token
    );
    if socket.write_all(request.as_bytes()).is_err() {
        return None;
    }
    let mut response = String::new();
    if socket.take(1 << 20).read_to_string(&mut response).is_err() {
        return None;
    }
    let Some((head, body)) = response.split_once("\r\n\r\n") else {
        return None;
    };
    if !head.lines().next().unwrap_or("").contains(" 200 ") {
        return None;
    }
    serde_json::from_str::<serde_json::Value>(body)
        .ok()
        .and_then(|value| value.get("active").and_then(serde_json::Value::as_bool))
}

// Whether a HIDDEN browser may get MemoryUsageTargetLevel_LOW (its disposable caches trimmed).
// Only an explicit "no audio" report from the backend allows it: unknown (None) or active
// keeps NORMAL. The browser is never closed or suspended, whatever this says.
const fn may_trim(audio_active_known: Option<bool>) -> bool {
    matches!(audio_active_known, Some(false))
}

const _: () = {
    assert!(may_trim(Some(false)));
    assert!(!may_trim(Some(true)));
    assert!(!may_trim(None));
};

fn parse_prefs(value: &serde_json::Value) -> Prefs {
    Prefs {
        script_only: value["browser_capture_mode"].as_str() == Some("script"),
    }
}

// The browser's own WebView2 arguments: the shared ones (crate::WEBVIEW_ARGS: the page keeps
// running while hidden, which the capture needs). Nothing else: no --mute-audio (muting is
// ICoreWebView2_8::SetIsMuted, set by native_capture's routing) and no memory flags until
// measured (tools/browser_ram/measure.ps1) to help.
fn browser_args() -> &'static str {
    crate::WEBVIEW_ARGS
}

pub(crate) fn audio_url() -> String {
    let cfg = crate::config();
    format!(
        "ws://127.0.0.1:{}/api/browser/audio?token={}",
        cfg.port, cfg.token
    )
}

// What the address bar typed: a web address, a bare host ("youtube.com/x",
// "localhost:3000"), or else a DuckDuckGo search.
fn address(input: &str) -> Result<Url, String> {
    let text = input.trim();
    if text.is_empty() {
        return Err("no address".into());
    }
    if text.contains("://") {
        let url = Url::parse(text).map_err(|_| "not a valid address".to_string())?;
        return if allowed_web_navigation(&url) && url.scheme() != "about" {
            Ok(url)
        } else {
            Err("only web addresses (http, https) can be opened here".into())
        };
    }
    let first = text.split(['/', '?', '#']).next().unwrap_or("");
    let host = first
        .rsplit_once(':')
        .map_or(first, |(h, _)| h)
        .to_ascii_lowercase();
    if !text.contains(char::is_whitespace) && (host.contains('.') || host == "localhost") {
        let local = host == "localhost" || host == "127.0.0.1";
        let scheme = if local { "http" } else { "https" };
        if let Ok(url) = Url::parse(&format!("{scheme}://{text}")) {
            if url.host_str().is_some() && allowed_web_navigation(&url) {
                return Ok(url);
            }
        }
    }
    Url::parse_with_params(SEARCH, &[("q", text)]).map_err(|e| e.to_string())
}

fn read_native(core: &ICoreWebView2, s: &mut BrowserState) {
    unsafe {
        let mut text = PWSTR::null();
        if core.Source(&mut text).is_ok() {
            s.url = take_pwstr(text);
        }
        let mut text = PWSTR::null();
        if core.DocumentTitle(&mut text).is_ok() {
            s.title = take_pwstr(text);
        }
        let mut flag = BOOL::default();
        if core.CanGoBack(&mut flag).is_ok() {
            s.can_go_back = flag.as_bool();
        }
        let mut flag = BOOL::default();
        if core.CanGoForward(&mut flag).is_ok() {
            s.can_go_forward = flag.as_bool();
        }
    }
}

// Refreshes the cached state from the webview (UI thread) and, if anything
// changed, tells the main page.
fn update(app: &AppHandle, core: Option<ICoreWebView2>, loading: Option<bool>) {
    let snapshot = {
        let browser = app.state::<Browser>();
        let mut s = browser.state.lock().unwrap();
        let before = s.clone();
        if let Some(core) = &core {
            read_native(core, &mut s);
        }
        if let Some(loading) = loading {
            s.loading = loading;
        }
        if *s == before {
            return;
        }
        s.clone()
    };
    let _ = app.emit_to("main", STATE_EVENT, snapshot);
}

// Native WebView2 events, which (unlike Tauri's hooks) also cover same-document
// navigations such as YouTube's pushState page changes.
fn watch(app: AppHandle, webview: &tauri::Webview, fence: Arc<AtomicI64>) -> tauri::Result<()> {
    webview.with_webview(move |platform| unsafe {
        let controller = platform.controller();
        let mut token = 0i64;
        for got in [true, false] {
            let a = app.clone();
            let handler = FocusChangedEventHandler::create(Box::new(move |_, _| {
                a.state::<Browser>().focused.store(got, Ordering::SeqCst);
                Ok(())
            }));
            let _ = if got {
                controller.add_GotFocus(&handler, &mut token)
            } else {
                controller.add_LostFocus(&handler, &mut token)
            };
        }
        let Ok(core) = controller.CoreWebView2() else {
            return;
        };
        let a = app.clone();
        let _ = core.add_NavigationStarting(
            &NavigationStartingEventHandler::create(Box::new(move |wv, _| {
                update(&a, wv, Some(true));
                Ok(())
            })),
            &mut token,
        );
        let a = app.clone();
        let _ = core.add_NavigationCompleted(
            &NavigationCompletedEventHandler::create(Box::new(move |wv, _| {
                update(&a, wv, Some(false));
                Ok(())
            })),
            &mut token,
        );
        let a = app.clone();
        let _ = core.add_SourceChanged(
            &SourceChangedEventHandler::create(Box::new(move |wv, _| {
                update(&a, wv, None);
                Ok(())
            })),
            &mut token,
        );
        let a = app.clone();
        let _ = core.add_HistoryChanged(
            &HistoryChangedEventHandler::create(Box::new(move |wv, _| {
                update(&a, wv, None);
                Ok(())
            })),
            &mut token,
        );
        let a = app.clone();
        let _ = core.add_DocumentTitleChanged(
            &DocumentTitleChangedEventHandler::create(Box::new(move |wv, _| {
                update(&a, wv, None);
                Ok(())
            })),
            &mut token,
        );
        contain_fullscreen(&app, &core, fence.load(Ordering::SeqCst));
    })
}

// A page's full screen (YouTube's button or `f`, a <video>'s, any
// element.requestFullscreen()) stays inside the browser's rectangle.
//
// Tauri gives every webview it creates, child webviews included, a
// ContainsFullScreenElementChanged handler (tauri-runtime-wry, create_webview)
// that turns the whole window full screen and back: a YouTube video made VEXT's
// window full screen. WebView2 itself only lays the element over the webview's
// own bounds (resizing to the screen is left to the host), which is what this
// browser wants: the element fills the Playground's browser panel, through the
// real Fullscreen API (fullscreenchange, :fullscreen, document.fullscreenElement,
// Esc and the page's own exit button), so pages adapt as usual. So Tauri's
// handler is removed from this webview only; the main page and the plugin frame
// keep theirs.
//
// WebView2 doesn't hand out the token Tauri got. What it does (measured, runtime
// 155): the tokens of one event are numbered in registration order across
// every webview of the process, and a remove_ with a token reaches the handler
// whichever webview it was added to. So "every token below ours" would also
// remove the main page's handler. Instead a fence is taken just before the
// browser is created (take_fence: a no-op handler added to the main webview and
// removed at once). Tauri's handler for the browser is registered after it and
// ours after that, so the fence..ours range holds Tauri's handler for this
// webview (and, at most, one of a webview created in that same instant, whose
// full screen would then just stay in its own bounds too). Removing a token
// that isn't there does nothing.
fn contain_fullscreen(app: &AppHandle, core: &ICoreWebView2, fence: i64) {
    let a = app.clone();
    let handler = ContainsFullScreenElementChangedEventHandler::create(Box::new(move |_, _| {
        keep_window(&a);
        Ok(())
    }));
    let mut own = 0i64;
    unsafe {
        if core
            .add_ContainsFullScreenElementChanged(&handler, &mut own)
            .is_err()
        {
            return;
        }
        // Without a usable fence: the registration just before ours, which
        // is Tauri's (wry adds none). keep_window covers a miss.
        let from = if (0..own).contains(&fence) && own - fence <= 64 {
            fence
        } else {
            own - 1
        };
        for token in from.max(0)..own {
            let _ = core.remove_ContainsFullScreenElementChanged(token);
        }
    }
}

// Stores the newest ContainsFullScreenElementChanged token in `fence`, on the
// UI thread, ahead of the browser's creation (both are queued there in order).
fn take_fence(app: &AppHandle, fence: Arc<AtomicI64>) {
    let Some(main) = app.get_webview("main") else {
        return;
    };
    let _ = main.with_webview(move |platform| unsafe {
        let Ok(core) = platform.controller().CoreWebView2() else {
            return;
        };
        let probe = ContainsFullScreenElementChangedEventHandler::create(Box::new(|_, _| Ok(())));
        let mut token = 0i64;
        if core
            .add_ContainsFullScreenElementChanged(&probe, &mut token)
            .is_ok()
        {
            let _ = core.remove_ContainsFullScreenElementChanged(token);
            fence.store(token, Ordering::SeqCst);
        }
    });
}

// Safety net, should a later WebView2 or Tauri get past contain_fullscreen:
// put the window back the way it was (a flash rather than staying full
// screen). Runs on the UI thread, in the same event as Tauri's handler, which
// only queues its change: two queued hops later that change has been applied,
// whichever handler ran first. Nothing to do otherwise (tao ignores a
// set_fullscreen to the state the window is already in).
fn keep_window(app: &AppHandle) {
    let Some(window) = app.get_window("main") else {
        return;
    };
    let Ok(was) = window.is_fullscreen() else {
        return;
    };
    queued(app.clone(), move |a| {
        queued(a, move |b| {
            let Some(window) = b.get_window("main") else {
                return;
            };
            if window.is_fullscreen().is_ok_and(|now| now != was) {
                eprintln!("[browser] a page's full screen reached the window; put back");
                let _ = window.set_fullscreen(was);
            }
        })
    });
}

// Runs f on the UI thread after what the event loop already has queued.
// (run_on_main_thread called on the UI thread would run it right away.)
fn queued(app: AppHandle, f: impl FnOnce(AppHandle) + Send + 'static) {
    tauri::async_runtime::spawn(async move {
        let a = app.clone();
        let _ = app.run_on_main_thread(move || f(a));
    });
}

// ---- CSP bypass (docs/AUDIO_ENGINE_SPEC.md section 8, WP-C2) ----
//
// The capture script needs a blob AudioWorklet and a blob Worker, which sites such as YouTube
// refuse through their Content-Security-Policy. The DevTools protocol's Page.setBypassCSP turns
// the page's CSP off for this webview. It has to be set BEFORE the first page loads, so the
// browser is created on about:blank, the bypass is set, and only then does it go to its start
// page (bypass_csp_then_navigate). Sites in other processes (out-of-process iframes) are their
// own DevTools targets: Target.setAutoAttach (flatten) attaches each one, held until the bypass
// is set (waitForDebuggerOnStart), and the Target.attachedToTarget handler sets the bypass on its
// session (ICoreWebView2_11::CallDevToolsProtocolMethodForSession) and lets it run. Dedicated
// workers are targets too: they get the same calls, the bypass call just fails for them.
// A page that was loaded with the bypass sees window.__vextBypass === true (a document-created
// script registered only once the bypass was applied), which the capture script reports.
// Nothing here needs Cargo features: the interfaces are in webview2-com's generated bindings.
const AUTO_ATTACH: PCWSTR =
    w!("{\"autoAttach\":true,\"waitForDebuggerOnStart\":true,\"flatten\":true}");
const BYPASS_CSP: PCWSTR = w!("{\"enabled\":true}");
// Navigation gives up waiting for the bypass after this long (the page then loads without it).
const BYPASS_WAIT: Duration = Duration::from_secs(6);

// Sets Page.setBypassCSP, nested auto-attach and resume on an attached target's session.
unsafe fn prepare_session(core: &ICoreWebView2_11, session: &str) {
    let session = HSTRING::from(session);
    let ignore = || CallDevToolsProtocolMethodCompletedHandler::create(Box::new(|_, _| Ok(())));
    // Messages of one session are handled in order: bypass first, then nested targets, then go.
    let _ = core.CallDevToolsProtocolMethodForSession(&session, w!("Page.setBypassCSP"), BYPASS_CSP, &ignore());
    let _ = core.CallDevToolsProtocolMethodForSession(&session, w!("Target.setAutoAttach"), AUTO_ATTACH, &ignore());
    let _ = core.CallDevToolsProtocolMethodForSession(&session, w!("Runtime.runIfWaitingForDebugger"), w!("{}"), &ignore());
}

unsafe fn go_once(core: &ICoreWebView2, navigated: &AtomicBool, url: &str) {
    if !navigated.swap(true, Ordering::SeqCst) {
        let _ = core.Navigate(&HSTRING::from(url));
    }
}

// Right after the webview exists (still on about:blank): applies the CSP bypass (and for
// sub-targets), logs whether it took effect, then loads `start`.
fn bypass_csp_then_navigate(app: &AppHandle, webview: &tauri::Webview, start: Url) {
    let navigated = Arc::new(AtomicBool::new(false));
    let queued = {
        let (url, navigated) = (start.to_string(), navigated.clone());
        webview.with_webview(move |platform| unsafe {
            let Ok(core) = platform.controller().CoreWebView2() else {
                eprintln!("[browser] CSP bypass not applied: no CoreWebView2");
                // The safety net below loads the page.
                return;
            };
            if let Ok(session_core) = core.cast::<ICoreWebView2_11>() {
                if let Ok(receiver) = core.GetDevToolsProtocolEventReceiver(w!("Target.attachedToTarget")) {
                    let handler = DevToolsProtocolEventReceivedEventHandler::create(Box::new(move |_, args| {
                        if let Some(args) = args {
                            let mut text = PWSTR::null();
                            if args.ParameterObjectAsJson(&mut text).is_ok() {
                                let json = take_pwstr(text);
                                let id = serde_json::from_str::<serde_json::Value>(&json)
                                    .ok()
                                    .and_then(|v| v["sessionId"].as_str().map(str::to_owned));
                                if let Some(id) = id {
                                    prepare_session(&session_core, &id);
                                }
                            }
                        }
                        Ok(())
                    }));
                    let mut token = 0i64;
                    let _ = receiver.add_DevToolsProtocolEventReceived(&handler, &mut token);
                }
                // Targets (out-of-process iframes, workers) that exist or appear from now on.
                let _ = core.CallDevToolsProtocolMethod(
                    w!("Target.setAutoAttach"),
                    AUTO_ATTACH,
                    &CallDevToolsProtocolMethodCompletedHandler::create(Box::new(|_, _| Ok(()))),
                );
            } else {
                eprintln!("[browser] ICoreWebView2_11 unavailable: out-of-process frames keep their CSP");
            }
            // Every navigation starts with the bypass set again (idempotent, costs nothing).
            let again = core.clone();
            let mut token = 0i64;
            let _ = core.add_NavigationStarting(
                &NavigationStartingEventHandler::create(Box::new(move |_, _| {
                    let _ = again.CallDevToolsProtocolMethod(
                        w!("Page.setBypassCSP"),
                        BYPASS_CSP,
                        &CallDevToolsProtocolMethodCompletedHandler::create(Box::new(|_, _| Ok(()))),
                    );
                    Ok(())
                })),
                &mut token,
            );
            let c = core.clone();
            let (navigated_done, url_done) = (navigated.clone(), url.clone());
            let done = CallDevToolsProtocolMethodCompletedHandler::create(Box::new(move |result, _| {
                let applied = result.is_ok();
                eprintln!(
                    "[browser] Page.setBypassCSP {}",
                    if applied {
                        "applied: the page CSP is bypassed (AudioWorklet and Worker blobs can load)"
                    } else {
                        "FAILED: capture stays on the ScriptProcessor fallback on CSP sites"
                    }
                );
                if applied {
                    // Registered before the first page loads: its documents see window.__vextBypass.
                    let (c2, nav2, url2) = (c.clone(), navigated_done.clone(), url_done.clone());
                    let flagged = AddScriptToExecuteOnDocumentCreatedCompletedHandler::create(Box::new(move |_, _| {
                        go_once(&c2, &nav2, &url2);
                        Ok(())
                    }));
                    if c.AddScriptToExecuteOnDocumentCreated(w!("window.__vextBypass = true;"), &flagged).is_err() {
                        go_once(&c, &navigated_done, &url_done);
                    }
                } else {
                    go_once(&c, &navigated_done, &url_done);
                }
                Ok(())
            }));
            if core.CallDevToolsProtocolMethod(w!("Page.setBypassCSP"), BYPASS_CSP, &done).is_err() {
                eprintln!("[browser] Page.setBypassCSP could not be sent");
                go_once(&core, &navigated, &url);
            }
        })
    };
    // Never leave the browser on a blank page: whatever went wrong above, load the start page.
    let a = app.clone();
    let url = start;
    let fallback = move || {
        if !navigated.swap(true, Ordering::SeqCst) {
            eprintln!("[browser] the CSP bypass did not finish in time: loading the page without waiting");
            if let Some(wv) = a.get_webview(LABEL) {
                let _ = wv.navigate(url);
            }
        }
    };
    if queued.is_err() {
        fallback();
    } else {
        std::thread::spawn(move || {
            std::thread::sleep(BYPASS_WAIT);
            fallback();
        });
    }
}

// The page script, with the backend's WebSocket address (and the token it requires) and
// the capture mode baked in: native = media control only (native_capture hears the audio).
fn capture_script(native: bool) -> String {
    CAPTURE_JS
        .replace("__VEXT_AUDIO_URL__", &audio_url())
        .replace("__VEXT_NATIVE__", if native { "true" } else { "false" })
}

// ICoreWebView2::BrowserProcessId of a webview, read on the UI thread (the caller must not
// be the UI thread: it waits for it).
fn process_id(webview: &tauri::Webview) -> Option<u32> {
    let (tx, rx) = mpsc::channel();
    webview
        .with_webview(move |platform| unsafe {
            let mut pid = 0u32;
            let ok = platform
                .controller()
                .CoreWebView2()
                .and_then(|core| core.BrowserProcessId(&mut pid))
                .is_ok();
            let _ = tx.send(ok.then_some(pid));
        })
        .ok()?;
    rx.recv_timeout(Duration::from_secs(5)).ok().flatten()
}

// SetIsMuted on the browser webview (UI thread). Whatever native_capture does to keep the
// browser silent while routed goes through this.
fn muter(app: &AppHandle) -> Box<dyn Fn(bool) + Send + Sync> {
    let app = app.clone();
    Box::new(move |muted| {
        if let Some(wv) = app.get_webview(LABEL) {
            let _ = wv.with_webview(move |platform| unsafe {
                if let Ok(core) = platform.controller().CoreWebView2() {
                    if let Ok(core) = core.cast::<ICoreWebView2_8>() {
                        let _ = core.SetIsMuted(muted);
                    }
                }
            });
        }
    })
}

// Starts the browser's webview. `native`: native_capture hears its audio (its page script
// then only controls media); with false the page script captures the audio itself.
fn create(
    app: &AppHandle,
    x: f64,
    y: f64,
    width: f64,
    height: f64,
    native: bool,
    start: Url,
) -> Result<(), String> {
    let window = app.get_window("main").ok_or("main window not found")?;
    let nav = app.clone();
    let data = app
        .path()
        .app_local_data_dir()
        .map_err(|e| e.to_string())?
        .join("EBWebView-browser");
    let capture = capture_script(native);
    // Created on about:blank: the CSP bypass is set before the first page loads (see bypass_csp_then_navigate).
    let blank: Url = "about:blank".parse().map_err(|_| "about:blank".to_string())?;
    let builder = WebviewBuilder::new(LABEL, WebviewUrl::External(blank))
        .data_directory(data)
        .initialization_script_for_all_frames(capture)
        .initialization_script_for_all_frames(PAGE_JS)
        // This child is a web browser: Ctrl +/-/0 and Ctrl+wheel should zoom
        // the remote page without changing VEXT's own layout/placement scale.
        .zoom_hotkeys_enabled(true)
        // Keeps the hidden page running (see crate::WEBVIEW_ARGS). This browser is the only
        // webview of its own environment, so it needn't match the other webviews'.
        .additional_browser_args(browser_args())
        .on_navigation(allowed_web_navigation)
        // Links that would open a new window open here instead: one browser,
        // one page. Deferred, so the navigation doesn't start inside
        // WebView2's NewWindowRequested callback.
        .on_new_window(move |url, _features| {
            if allowed_web_navigation(&url) {
                let nav = nav.clone();
                tauri::async_runtime::spawn(async move {
                    if let Some(wv) = nav.get_webview(LABEL) {
                        let _ = wv.navigate(url);
                    }
                });
            }
            NewWindowResponse::Deny
        })
        // No downloads: this browser is for listening, and a site shouldn't
        // be able to drop files on the PC.
        .on_download(|_, event| !matches!(event, DownloadEvent::Requested { .. }));
    // Profile: <app local data>\EBWebView-browser (its own WebView2 environment, above),
    // which persists, so logins survive restarts.
    let fence = Arc::new(AtomicI64::new(-1));
    take_fence(app, fence.clone());
    let webview = window
        .add_child(
            builder,
            LogicalPosition::new(x, y),
            LogicalSize::new(width, height),
        )
        .map_err(|e| e.to_string())?;
    watch(app.clone(), &webview, fence).map_err(|e| e.to_string())?;
    bypass_csp_then_navigate(app, &webview, start);
    if native {
        attach_capture(app, &webview);
    }
    Ok(())
}

// Gives native_capture this webview's browser process (a new one on every creation). Refuses
// the main webview's own process (it would capture VEXT's UI audio): spec S1 expects them to
// differ; if they ever do not (or the id is unavailable), the page script is told to capture
// itself (browser_capture.js window.__vextLeaveNative).
fn attach_capture(app: &AppHandle, webview: &tauri::Webview) {
    let leave = || {
        let _ = webview.eval("window.__vextLeaveNative && window.__vextLeaveNative()");
    };
    let Some(pid) = process_id(webview) else {
        eprintln!("[browser] BrowserProcessId unavailable: native capture not attached");
        leave();
        return;
    };
    let main = app.get_webview("main").and_then(|m| process_id(&m));
    if main == Some(pid) {
        eprintln!("[browser] the browser shares the main webview's process ({pid}): native capture off");
        leave();
        return;
    }
    eprintln!("[browser] own WebView2 process {pid} (main webview: {main:?})");
    crate::native_capture::attach(app, pid, muter(app));
}

#[tauri::command]
pub async fn browser_place(
    app: AppHandle,
    x: f64,
    y: f64,
    width: f64,
    height: f64,
    visible: bool,
) -> Result<(), String> {
    let browser = app.state::<Browser>();
    let _serial = browser.place.lock().await;
    let (width, height) = (width.max(1.0), height.max(1.0));
    let Some(wv) = app.get_webview(LABEL) else {
        // Created the first time it's shown; hiding a browser that doesn't exist is nothing to do.
        if !visible {
            browser.visible.store(false, Ordering::SeqCst);
            return Ok(());
        }
        let prefs = tauri::async_runtime::spawn_blocking(read_prefs)
            .await
            .unwrap_or(DEFAULT_PREFS);
        let native = !prefs.script_only && crate::native_capture::supported();
        browser.visible.store(true, Ordering::SeqCst);
        let made = create(&app, x, y, width, height, native, HOME.parse().unwrap());
        if made.is_err() {
            browser.visible.store(false, Ordering::SeqCst);
        }
        return made;
    };
    if !visible {
        wv.hide().map_err(|e| e.to_string())?;
        browser.visible.store(false, Ordering::SeqCst);
    } else {
        browser.visible.store(true, Ordering::SeqCst);
    }
    // Trim the hidden renderer's disposable caches only when the backend has explicitly
    // reported no audio activity (may_trim). Never suspends the page: TrySuspend would pause it.
    let trim = !visible && may_trim(read_activity());
    let _ = wv.with_webview(move |platform| unsafe {
        if let Ok(core) = platform.controller().CoreWebView2() {
            if let Ok(core) = core.cast::<ICoreWebView2_19>() {
                let _ = core.SetMemoryUsageTargetLevel(if trim {
                    COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_LOW
                } else {
                    COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_NORMAL
                });
            }
        }
    });
    if visible {
        wv.set_position(LogicalPosition::new(x, y))
            .map_err(|e| e.to_string())?;
        wv.set_size(LogicalSize::new(width, height))
            .map_err(|e| e.to_string())?;
        wv.show().map_err(|e| e.to_string())
    } else {
        // It had the keyboard: VEXT's own page gets it back (Space plays and
        // pauses there), else keys would go on reaching the hidden page.
        if browser.focused.swap(false, Ordering::SeqCst) {
            if let Some(main) = app.get_webview("main") {
                let _ = main.set_focus();
            }
        }
        Ok(())
    }
}

#[tauri::command]
pub async fn browser_go(app: AppHandle, action: String, url: Option<String>) -> Result<(), String> {
    let wv = app.get_webview(LABEL).ok_or("the browser isn't open")?;
    let native = |f: fn(&ICoreWebView2)| {
        wv.with_webview(move |platform| unsafe {
            if let Ok(core) = platform.controller().CoreWebView2() {
                f(&core);
            }
        })
        .map_err(|e| e.to_string())
    };
    match action.as_str() {
        "fit" => wv.with_webview(move |platform| unsafe {
            let controller = platform.controller();
            let Ok(core) = controller.CoreWebView2() else { return; };
            let mut zoom = 1.0;
            if controller.ZoomFactor(&mut zoom).is_err() { return; }
            let handler = ExecuteScriptCompletedHandler::create(Box::new(move |result, value| {
                if result.is_ok() {
                    if let Ok(ratio) = value.parse::<f64>() {
                        if ratio.is_finite() && ratio > 0.0 {
                            let _ = controller.SetZoomFactor(fit_zoom(zoom, ratio));
                        }
                    }
                }
                Ok(())
            }));
            // Only the document's horizontal overflow matters; pages should
            // retain their normal vertical scrolling. The result is a number.
            let script = windows::core::w!("(()=>{const d=document.documentElement,b=document.body,w=d.clientWidth;return w>0?Math.min(1,w/Math.max(w,d.scrollWidth,b?b.scrollWidth:0)):1})()");
            let _ = core.ExecuteScript(script, &handler);
        }).map_err(|e| e.to_string()),
        "back" => native(|core| unsafe {
            let _ = core.GoBack();
        }),
        "forward" => native(|core| unsafe {
            let _ = core.GoForward();
        }),
        "stop" => native(|core| unsafe {
            let _ = core.Stop();
        }),
        "reload" => wv.reload().map_err(|e| e.to_string()),
        "home" => wv
            .navigate(HOME.parse().unwrap())
            .map_err(|e| e.to_string()),
        "go" => wv
            .navigate(address(url.as_deref().unwrap_or(""))?)
            .map_err(|e| e.to_string()),
        _ => Err(format!("unknown browser action: {action}")),
    }
}

#[tauri::command]
pub async fn browser_state(app: AppHandle) -> BrowserState {
    app.state::<Browser>().state.lock().unwrap().clone()
}

#[cfg(test)]
mod tests {
    use super::{address, fit_zoom, may_trim, parse_prefs};

    #[test]
    fn memory_trim_only_on_explicit_inactive_report() {
        assert!(may_trim(Some(false)));
        assert!(!may_trim(Some(true)));
        assert!(!may_trim(None));
    }

    #[test]
    fn prefs_from_settings() {
        let p = parse_prefs(&serde_json::json!({}));
        assert!(!p.script_only);
        let p = parse_prefs(&serde_json::json!({ "browser_capture_mode": "script" }));
        assert!(p.script_only);
        let p = parse_prefs(&serde_json::json!({ "browser_capture_mode": "auto" }));
        assert!(!p.script_only);
    }

    #[test]
    fn fit_preserves_or_reduces_zoom_and_respects_minimum() {
        assert_eq!(fit_zoom(1.0, 0.5), 0.5);
        assert_eq!(fit_zoom(0.8, 1.0), 0.8);
        assert_eq!(fit_zoom(1.0, 0.1), 0.25);
        assert_eq!(fit_zoom(0.5, 2.0), 0.5);
    }

    #[test]
    fn addresses() {
        assert_eq!(
            address("https://example.com/a").unwrap().as_str(),
            "https://example.com/a"
        );
        assert_eq!(
            address("youtube.com/watch?v=1").unwrap().as_str(),
            "https://youtube.com/watch?v=1"
        );
        assert_eq!(
            address("localhost:3000").unwrap().as_str(),
            "http://localhost:3000/"
        );
        assert!(address("lo-fi beats")
            .unwrap()
            .as_str()
            .starts_with("https://duckduckgo.com/?q=lo-fi+beats"));
        assert!(address("C++")
            .unwrap()
            .as_str()
            .starts_with("https://duckduckgo.com/?q="));
        assert!(address("file:///C:/x").is_err());
        assert!(address("http://tauri.localhost/").is_err());
        assert!(address("").is_err());
    }
}
