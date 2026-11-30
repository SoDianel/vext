// STUB created by the coordinator so browser.rs (agent W) and this module (agent N)
// compile side by side. Agent N replaces everything below with the real implementation
// (docs/NATIVE_BROWSER_CAPTURE_SPEC.md §4) and keeps these public names and signatures exactly.

use serde::Serialize;

#[derive(Clone, Debug, Default, Serialize)]
pub struct NativeStatus {
    /// "idle" | "capturing" | "failed"
    pub state: String,
    pub packets: u64,
    pub discontinuities: u64,
    pub ring_drops: u64,
    pub last_error: Option<String>,
}

/// Windows build >= 19041 (process loopback available).
pub fn supported() -> bool {
    false
}

/// Once at startup: prepares the manager (no threads capturing yet).
pub fn init(_app: tauri::AppHandle) {}

/// The browser webview exists: its WebView2 browser process id, and a closure that mutes/unmutes it.
pub fn attach(_app: &tauri::AppHandle, _browser_pid: u32, _set_muted: Box<dyn Fn(bool) + Send + Sync>) {}

pub fn status() -> NativeStatus {
    NativeStatus { state: "idle".into(), ..Default::default() }
}
