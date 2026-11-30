mod browser;
mod bubble;
mod fl_drag;
mod fl_focus;
mod imgsearch;
mod native_capture;
mod plugin_frame;
mod startup;

use std::os::windows::ffi::OsStrExt;
use std::sync::OnceLock;
use tauri::Manager;
use tauri_plugin_shell::process::CommandChild;
use tauri_plugin_shell::ShellExt;

// ---------- WebView2 browser arguments ----------

// Every webview shares one WebView2 environment (one user-data folder), and
// WebView2 refuses a second environment created with other options, so every
// webview must pass this identical string. The first part is what wry passes
// when no arguments are given (wry 0.57, src/webview2/mod.rs: its
// --disable-features default, plus --autoplay-policy=no-user-gesture-required
// because WebViewAttributes.autoplay is true by default). The rest keeps a
// hidden webview running at full speed: the Playground's browser keeps
// capturing audio while it is hidden (browser.rs hides it when the Playground
// is left), and Chromium would otherwise background that renderer and throttle
// its timers, starving the capture script.
pub const WEBVIEW_ARGS: &str = "--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection \
    --autoplay-policy=no-user-gesture-required \
    --disable-renderer-backgrounding --disable-background-timer-throttling \
    --disable-backgrounding-occluded-windows";

// The hardening every page of VEXT's own (the bubble, the plugin frame) gets:
// window.__VEXT__ (the launch config), the shared WebView2 arguments, navigation
// only to VEXT's own page, and no new windows. The splash and the main window
// set their own options (startup.rs, run()).
pub(crate) fn harden_app_page<'a>(
    builder: tauri::WebviewWindowBuilder<'a, tauri::Wry, tauri::AppHandle>,
) -> tauri::WebviewWindowBuilder<'a, tauri::Wry, tauri::AppHandle> {
    builder
        .initialization_script(config().init_script())
        .additional_browser_args(WEBVIEW_ARGS)
        .on_navigation(|url| url.host_str() == Some("tauri.localhost"))
        .on_new_window(|_, _| tauri::webview::NewWindowResponse::Deny)
}

// Web pages only, for the in-app browsers (browser.rs, imgsearch.rs): not VEXT's
// own pages (*.localhost; WebView2 serves every custom protocol that way, and
// Tauri's IPC treats them as local), and not file: or other schemes that would
// hand off to another app (a mailto: or ms-settings: link).
pub(crate) fn allowed_web_navigation(url: &tauri::Url) -> bool {
    match url.scheme() {
        "http" | "https" => !url
            .host_str()
            .is_some_and(|h| h.to_ascii_lowercase().ends_with(".localhost")),
        "about" => true,
        _ => false,
    }
}

// ---------- launch configuration (backend address + API token) ----------

// The backend's address and the per-launch API token. The token is handed to
// the sidecar (env VEXT_TOKEN), which requires it on every non-GET /api/*
// request (header X-VEXT-Token) and on the browser-audio WebSocket (?token=).
// Only VEXT's own pages get it: the main webview and the plugin frame, through
// an initialization script that sets window.__VEXT__ (see init_script). The
// Playground's browser webview (remote sites) never does; its capture script
// only gets the audio WebSocket URL.
pub struct VextConfig {
    pub port: u16,
    pub token: String,
}

static CONFIG: OnceLock<VextConfig> = OnceLock::new();

pub fn config() -> &'static VextConfig {
    CONFIG.get_or_init(|| {
        // VEXT_BACKEND_PORT: development, to run beside an installed VEXT.
        let port = std::env::var("VEXT_BACKEND_PORT")
            .ok()
            .and_then(|p| p.trim().parse().ok())
            .unwrap_or(8000);
        // VEXT_TOKEN from the environment: development with VEXT_DEV_BACKEND=1,
        // where the backend was started by hand with the same VEXT_TOKEN.
        let token = std::env::var("VEXT_TOKEN")
            .ok()
            .filter(|t| !t.trim().is_empty())
            .unwrap_or_else(random_token);
        VextConfig { port, token }
    })
}

impl VextConfig {
    pub fn api_base(&self) -> String {
        format!("http://127.0.0.1:{}", self.port)
    }

    // `window.__VEXT__ = { apiBase, token }`, run before any page script.
    pub fn init_script(&self) -> String {
        let value = serde_json::json!({ "apiBase": self.api_base(), "token": self.token });
        format!("window.__VEXT__ = {value};")
    }
}

fn random_token() -> String {
    let mut bytes = [0u8; 16];
    getrandom::fill(&mut bytes).expect("the system random generator failed");
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn dev_backend() -> bool {
    std::env::var("VEXT_DEV_BACKEND")
        .map(|v| v == "1")
        .unwrap_or(false)
}

// ---------- backend sidecar ----------

// Where the backend keeps data/, DATABASE.md and its logs. Resolved at startup:
// VEXT_ROOT if the environment sets it (handy in development, to keep
// working against a repo-local data/ folder), otherwise the per-user app data
// folder (%APPDATA%\com.vext.app), which needs no admin rights on any PC.
fn backend_data_dir(app: &tauri::App) -> std::path::PathBuf {
    if let Ok(dir) = std::env::var("VEXT_ROOT") {
        if !dir.is_empty() {
            return std::path::PathBuf::from(dir);
        }
    }
    app.path()
        .app_data_dir()
        .expect("could not resolve the per-user app data folder")
}

// The backend used to be a PyInstaller --onefile EXE, whose bootloader spawns a second,
// separate process to actually run the app — so the PID Tauri's CommandChild tracks was only
// the bootloader, not the real backend. Killing the tracked PID alone left the real backend
// orphaned, still bound to port 8000. Confirmed by hand: after closing the app, a `vext-
// backend.exe` process was still running and still LISTENING on 8000 — which
// is also why "run as Administrator" appeared to do nothing: the frontend
// was just talking to that stale non-elevated leftover the whole time.
// The backend now runs from an unpacked folder (one process), but a leftover from an older
// build or a crash is still cleared the same way.
// Tauri's sidecar resolution always copies/invokes the binary under its
// plain (un-suffixed) name at runtime — confirmed empirically in both dev
// and release builds, the running image is always "vext-
// backend.exe", never the target-triple-suffixed source filename in
// binaries/. `taskkill /IM` does NOT support `*` wildcards despite some
// docs implying otherwise (confirmed by hand: a wildcarded /IM matched
// nothing while the exact name worked), so this must be the exact name.
fn kill_stray_backends() {
    // VEXT_BACKEND_PORT set: a development build running beside an installed
    // VEXT, whose backend has the same image name and must be left alone.
    if std::env::var_os("VEXT_BACKEND_PORT").is_some() {
        return;
    }
    let mut taskkill = std::process::Command::new("taskkill");
    taskkill.args(["/F", "/IM", "vext-backend.exe"]);
    // taskkill is a console program: started from this windowed app without
    // CREATE_NO_WINDOW it opens a console window, the "cmd" that flashed on
    // every launch and close. (The sidecar itself already starts without one:
    // tauri-plugin-shell sets the same flag.)
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        taskkill.creation_flags(CREATE_NO_WINDOW);
    }
    let _ = taskkill.output();
}

fn spawn_backend(app: &tauri::App) {
    // Clear out any backend leaked by a previous run before spawning a fresh
    // one — otherwise a stale (possibly non-elevated) process can still be
    // squatting on the port, and this launch's sidecar would silently fail to
    // bind while the frontend keeps talking to the old one. See
    // kill_stray_backends() above.
    kill_stray_backends();

    // Spawn the backend sidecar (PyInstaller-bundled FastAPI app — see
    // sidecar_main.py) as a child process. It inherits this process's
    // elevation level automatically: launching the whole app via "Run as
    // Administrator" (or after relaunch_elevated below) gives the backend
    // elevated file access too, without any Docker involvement — see AGENTS.md.
    let data_dir = backend_data_dir(app);
    std::fs::create_dir_all(&data_dir).expect("could not create the VEXT data folder");
    let cfg = config();
    let sidecar = app
        .shell()
        .sidecar("vext-backend")
        .expect("failed to create sidecar command")
        .env("VEXT_ROOT", &data_dir)
        .env("VEXT_TOKEN", &cfg.token)
        .env("VEXT_BACKEND_PORT", cfg.port.to_string())
        // The version tauri.conf.json gives the app, for the sidebar and About (app/config.py).
        .env("VEXT_VERSION", app.package_info().version.to_string());
    let (mut rx, child) = sidecar.spawn().expect("failed to spawn backend sidecar");

    // Keep the child handle alive for the app's lifetime so it isn't dropped
    // (which would kill the process) and so it *is* killed when the app
    // exits, rather than leaking an orphaned backend.
    let child_holder: std::sync::Mutex<Option<CommandChild>> = std::sync::Mutex::new(Some(child));
    app.manage(child_holder);

    tauri::async_runtime::spawn(async move {
        use tauri_plugin_shell::process::CommandEvent;
        while let Some(event) = rx.recv().await {
            match event {
                CommandEvent::Stdout(line) => {
                    print!("[backend] {}", String::from_utf8_lossy(&line))
                }
                CommandEvent::Stderr(line) => {
                    eprint!("[backend] {}", String::from_utf8_lossy(&line))
                }
                _ => {}
            }
        }
    });
}

fn stop_backend(app: &tauri::AppHandle) {
    if dev_backend() {
        return; // not ours: started by hand
    }
    if let Some(holder) = app.try_state::<std::sync::Mutex<Option<CommandChild>>>() {
        if let Some(child) = holder.lock().unwrap().take() {
            let _ = child.kill();
        }
    }
    // Backstop for the bootloader/real-process split described above — the
    // tracked kill() above only reaches the bootloader PID, which may have
    // already exited on its own.
    kill_stray_backends();
}

// ---------- commands ----------

// Relaunches the current exe elevated (UAC "runas") and exits this instance.
// Called from the frontend when a file operation fails with a Windows
// permission error and the owner explicitly chooses to retry elevated — never
// automatic (see AGENTS.md: "'Permission denied' on delete under Common
// Files — intentionally not 'fixed'"). Elevation here is the owner's own
// deliberate per-session choice, the same thing "run as Administrator"
// already lets them do by hand; this just saves them closing and
// right-clicking the exe themselves.
#[tauri::command]
fn relaunch_elevated(app: tauri::AppHandle) -> Result<(), String> {
    use windows::core::PCWSTR;
    use windows::Win32::UI::Shell::ShellExecuteW;
    use windows::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;

    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    let exe_wide: Vec<u16> = exe
        .as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let verb_wide: Vec<u16> = "runas\0".encode_utf16().collect();

    let result = unsafe {
        ShellExecuteW(
            None,
            PCWSTR(verb_wide.as_ptr()),
            PCWSTR(exe_wide.as_ptr()),
            None,
            None,
            SW_SHOWNORMAL,
        )
    };
    // ShellExecuteW returns a value > 32 on success (HINSTANCE-shaped return
    // code, a historical Win32 wart) — anything <= 32 is a real failure (e.g.
    // the user clicked "No" on the UAC prompt).
    if (result.0 as isize) <= 32 {
        return Err("Elevation was cancelled or failed.".into());
    }
    app.exit(0);
    Ok(())
}

/// WebView2 that is on the PC but not registered. The loader finds the runtime through EdgeUpdate's
/// registry entry; Windows Sandbox and some company images ship the runtime's files without it, and
/// the window then fails with "Could not find the WebView2 Runtime". When the registry has no entry
/// but the files exist, point the loader at the newest version folder (the documented
/// WEBVIEW2_BROWSER_EXECUTABLE_FOLDER). A registered runtime is left alone, and so is a folder the
/// user already set.
fn use_unregistered_webview2() {
    use std::os::windows::process::CommandExt;
    use std::path::PathBuf;
    use std::process::{Command, Stdio};

    if std::env::var_os("WEBVIEW2_BROWSER_EXECUTABLE_FOLDER").is_some() {
        return;
    }
    const CLIENT: &str = r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}";
    let registered = [
        r"HKLM\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}".to_string(),
        format!(r"HKCU\{CLIENT}"),
    ]
    .iter()
    .any(|key| {
        Command::new("reg")
            .args(["query", key, "/v", "pv"])
            .creation_flags(0x0800_0000) // CREATE_NO_WINDOW
            .stdin(Stdio::null())
            .output()
            .map(|o| o.status.success() && !String::from_utf8_lossy(&o.stdout).contains("0.0.0.0"))
            .unwrap_or(false)
    });
    if registered {
        return;
    }
    let mut roots: Vec<PathBuf> = Vec::new();
    if let Some(p) = std::env::var_os("ProgramFiles(x86)") {
        roots.push(PathBuf::from(p).join(r"Microsoft\EdgeWebView\Application"));
    }
    if let Some(p) = std::env::var_os("LOCALAPPDATA") {
        roots.push(PathBuf::from(p).join(r"Microsoft\EdgeWebView\Application"));
    }
    let mut best: Option<(Vec<u32>, PathBuf)> = None;
    for root in roots {
        let Ok(entries) = std::fs::read_dir(&root) else { continue };
        for entry in entries.flatten() {
            let dir = entry.path();
            if !dir.join("msedgewebview2.exe").is_file() {
                continue;
            }
            let version: Vec<u32> = entry
                .file_name()
                .to_string_lossy()
                .split('.')
                .map(|n| n.parse().unwrap_or(0))
                .collect();
            if best.as_ref().is_none_or(|(v, _)| version > *v) {
                best = Some((version, dir));
            }
        }
    }
    if let Some((_, dir)) = best {
        std::env::set_var("WEBVIEW2_BROWSER_EXECUTABLE_FOLDER", dir);
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    use_unregistered_webview2();
    let mut builder = tauri::Builder::default();
    // One VEXT at a time (owner, 2026-10-15): a second launch only brings the
    // open window forward and exits. Two used to fight over the backend (each
    // start clears every vext-backend.exe, see kill_stray_backends). Registered
    // first, as the plugin requires. Development shells (VEXT_DEV_BACKEND /
    // VEXT_BACKEND_PORT) run beside an installed VEXT, so they skip it.
    if !dev_backend() && std::env::var_os("VEXT_BACKEND_PORT").is_none() {
        builder = builder.plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            if startup::finished(app) {
                let _ = bubble::restore_main(app);
            } else if let Some(splash) = app.get_webview_window("splash") {
                let _ = splash.show();
                let _ = splash.set_focus();
            }
        }));
    }
    builder
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_dialog::init())
        .manage(browser::Browser::default())
        .manage(imgsearch::ImgSearch::default())
        .manage(plugin_frame::Frames::default())
        .manage(bubble::Bubble::default())
        .manage(startup::Startup::default())
        .setup(|app| {
            // Development: VEXT_DEV_BACKEND=1 means a backend is already
            // running (python -m uvicorn app.web:app --port <VEXT_BACKEND_PORT>,
            // with the same VEXT_TOKEN), so no sidecar is started.
            if !dev_backend() {
                spawn_backend(app);
            }
            startup::create(app.handle())?;
            // Native capture of the in-app browser's audio (idle until the browser exists and a plugin routes it).
            native_capture::init(app.handle().clone());

            // WebView creation and backend imports run in parallel. The local
            // page paints immediately and gates API calls on /api/ready.

            // The main window is declared in tauri.conf.json with
            // "create": false and built here, so it can get the
            // window.__VEXT__ initialization script.
            let main_config = app
                .config()
                .app
                .windows
                .iter()
                .find(|w| w.label == "main")
                .cloned()
                .expect("tauri.conf.json declares no main window");
            let main = tauri::WebviewWindowBuilder::from_config(app.handle(), &main_config)?
                .initialization_script(config().init_script())
                .additional_browser_args(WEBVIEW_ARGS)
                .background_color(tauri::window::Color(15, 19, 20, 255))
                .visible(false)
                .build()?;
            plugin_frame::remember_main(&main);
            Ok(())
        })
        .on_window_event(|window, event| {
            if window.label() == "splash" {
                if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                    api.prevent_close();
                    stop_backend(window.app_handle());
                    window.app_handle().exit(0);
                }
            }
            plugin_frame::on_window_event(window, event);
            // Before stop_backend below: the bubble windows keep the app from exiting.
            bubble::on_window_event(window, event);
            if window.label() == "main" {
                if let tauri::WindowEvent::Destroyed = event {
                    stop_backend(window.app_handle());
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            startup::startup_complete,
            startup::startup_presented,
            startup::startup_failed,
            startup::startup_restart,
            startup::startup_quit,
            bubble::bubble_enter,
            bubble::bubble_prepare,
            bubble::bubble_restore,
            bubble::bubble_expand,
            bubble::bubble_cursor,
            fl_drag::fl_drag_preset,
            fl_focus::fl_focus,
            relaunch_elevated,
            browser::browser_place,
            browser::browser_go,
            browser::browser_state,
            imgsearch::imgsearch_place,
            imgsearch::imgsearch_go,
            imgsearch::imgsearch_close,
            imgsearch::imgsearch_pick,
            plugin_frame::plugin_frame_open,
            plugin_frame::plugin_frame_close,
            plugin_frame::plugin_frame_move,
            plugin_frame::plugin_frame_toggle,
            plugin_frame::plugin_frame_info,
            plugin_frame::plugin_frame_bypass,
            plugin_frame::plugin_frame_scroll,
            plugin_frame::plugin_frame_minimized,
        ])
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
