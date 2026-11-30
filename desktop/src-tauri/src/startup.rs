use std::sync::atomic::{AtomicU8, Ordering};
use std::time::Duration;
use tauri::{AppHandle, Emitter, Manager, Webview, WebviewUrl, WebviewWindowBuilder};
use tauri::webview::NewWindowResponse;
use tauri::window::Color;

// 0: loading, 1: main visible behind splash, 2: dashboard painted.
#[derive(Default)]
pub struct Startup(pub AtomicU8);

pub fn finished(app: &AppHandle) -> bool {
    app.state::<Startup>().0.load(Ordering::Acquire) == 2
}

pub fn create(app: &AppHandle) -> tauri::Result<()> {
    WebviewWindowBuilder::new(app, "splash", WebviewUrl::App("static/splash.html".into()))
        .title("Starting VEXT")
        .inner_size(300.0, 260.0)
        .center()
        .decorations(false)
        .transparent(false)
        .shadow(false)
        .skip_taskbar(true)
        .resizable(false)
        .always_on_top(true)
        .background_color(Color(15, 19, 20, 255))
        .additional_browser_args(crate::WEBVIEW_ARGS)
        .on_navigation(|url| url.host_str() == Some("tauri.localhost"))
        .on_new_window(|_, _| NewWindowResponse::Deny)
        .build()?;
    let app = app.clone();
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_secs(35));
        if !finished(&app) {
            let _ = app.emit_to("splash", "startup:error", "VEXT is taking longer than expected. You can restart it or close the app.");
        }
    });
    Ok(())
}

fn require(webview: &Webview, label: &str) -> Result<(), String> {
    if webview.label() == label && webview.window().label() == label { Ok(()) }
    else { Err("This page cannot control VEXT startup".into()) }
}

#[tauri::command]
pub async fn startup_complete(webview: Webview) -> Result<bool, String> {
    require(&webview, "main")?;
    let app = webview.app_handle();
    if app.state::<Startup>().0.compare_exchange(0, 1, Ordering::AcqRel, Ordering::Acquire).is_err() {
        return Ok(false);
    }
    let main = webview.window();
    if let Err(error) = main.show() {
        app.state::<Startup>().0.store(0, Ordering::Release);
        return Err(error.to_string());
    }
    let _ = main.set_focus();
    // The splash stays on top until the now-visible main renderer acknowledges
    // its next frames. Hidden WebViews can suspend requestAnimationFrame.
    Ok(true)
}

#[tauri::command]
pub async fn startup_presented(webview: Webview) -> Result<(), String> {
    require(&webview, "main")?;
    let app = webview.app_handle();
    if app.state::<Startup>().0.load(Ordering::Acquire) == 0 {
        return Err("The dashboard is not ready".into());
    }
    if let Some(splash) = app.get_webview_window("splash") {
        splash.destroy().map_err(|e| e.to_string())?;
    }
    app.state::<Startup>().0.store(2, Ordering::Release);
    Ok(())
}

#[tauri::command]
pub async fn startup_failed(webview: Webview) -> Result<(), String> {
    require(&webview, "main")?;
    let app = webview.app_handle();
    if !finished(app) {
        let _ = app.emit_to("splash", "startup:error", "VEXT could not finish loading. Restart the app to try again.");
    }
    Ok(())
}

#[tauri::command]
pub async fn startup_restart(webview: Webview) -> Result<(), String> {
    require(&webview, "splash")?;
    let app = webview.app_handle();
    crate::stop_backend(app);
    app.restart();
}

#[tauri::command]
pub async fn startup_quit(webview: Webview) -> Result<(), String> {
    require(&webview, "splash")?;
    crate::stop_backend(webview.app_handle());
    webview.app_handle().exit(0);
    Ok(())
}
