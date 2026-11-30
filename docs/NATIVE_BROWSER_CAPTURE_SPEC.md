# Native browser capture + browser RAM reduction — spec

Status: draft 2026-11-25. Supersedes WP-C/WP-T of `docs/AUDIO_ENGINE_SPEC.md` (the JS worklet/Worker plan). The lab (`tools/audio_lab`) showed the worker's receive side is clean, and the page-side JS capture (main-thread ScriptProcessor on CSP sites, hooks into the page's audio graph) is the one stage that can lose audio before the worker sees it. This spec removes JS from the audio path.

## 1. Decisions

| Question | Decision | Why |
|---|---|---|
| Language | **Rust** (in the existing Tauri crate `desktop/src-tauri`), not C | Same machine code quality as C for this job (a WASAPI event loop copying floats; the cost is the OS, not the language). The crate is already Rust (`windows 0.62`, `webview2-com 0.39`), so no new toolchain. The activation handler is a COM object that `#[implement]` makes safe; hand-written C vtables are the classic bug source. The real-time thread is allocation-free either way. |
| Capture method | **WASAPI process loopback** (Windows 10 2004+, build 19041): `ActivateAudioInterfaceAsync("VAD\\Process_Loopback", IAudioClient, AUDIOCLIENT_ACTIVATION_PARAMS{PROCESS_LOOPBACK, TargetProcessId = WebView2 browser process, INCLUDE_TARGET_PROCESS_TREE})` | Captures what the browser's process tree renders (the Chromium audio service is a child of the browser process), for *any* site, with no JS, no CSP problem, no page main-thread dependency. |
| Which process tree | A **dedicated WebView2 environment for the browser** (its own user-data folder) | A WebView2 environment = one user-data folder = one browser process + all its children (MS docs, process model). Today every webview uses identical args *on purpose* so they share one environment (`lib.rs WEBVIEW_ARGS`). The loopback of that shared tree would also capture VEXT's own UI audio (Playground players, Analyzer) and feed it back into the plugin. A separate environment isolates the browser's tree, and lets us destroy the whole tree (browser + GPU + network + audio service, hundreds of MB) when idle. |
| Backend protocol | **Unchanged wire format.** The Rust capture is just another client of `WS /api/browser/audio?token=` sending raw interleaved float32 stereo + the same JSON messages. | `browser_audio.py` (routing, takeover, tap, `browser_direct`, analyzer ring) keeps working. Only small additive changes (roles, §5.3). |
| Legacy JS capture | Kept as automatic **fallback** (`capture_mode = native | script`) until native is verified on the user's machine | Safe rollout; Windows < 19041 or a failed activation falls back. |

## 2. Architecture

```
 WebView2 env "browser" (own user-data folder)             VEXT main process (Rust, Tauri)                         Python backend
 ┌───────────────────────────────┐                       ┌──────────────────────────────────────┐             ┌────────────────────────────┐
 │ msedgewebview2 browser proc   │  render streams       │ native_capture.rs                    │  WS binary  │ browser_audio.py _Router   │
 │  └ audio service (child)  ────┼──── loopback tree ───▶│  capture thread (MMCSS Pro Audio)    │ f32 stereo  │  route / tap / takeover    │
 │  └ renderer(s) (YouTube…)     │   (INCLUDE tree)      │  event-driven IAudioCaptureClient    │────────────▶│  → worker (live input)     │
 │ page JS: media control ONLY   │                       │  → SPSC ring → sender thread (WS)    │◀──route/tap─│  → analysis_tap            │
 └───────────────────────────────┘                       │  mute/unmute browser per route       │  rate msgs  └────────────────────────────┘
        ▲  IsMuted (ICoreWebView2_8)                     └──────────────────────────────────────┘
        └────────────────────────────────────────────────── browser.rs sets mute / owns webview lifecycle
```

Behaviour:
- Backend says `route=true` (a plugin or `browser_direct` plays the browser) → Rust **mutes the browser webview** and captures; `tap=true, route=false` → captures, browser stays audible; both false → capture stopped (zero CPU), browser unmuted, plays natively.
- **Watchdog:** if capture fails or delivers no packets for 1 s while routed, unmute the browser, report `{"native":"failed"}`, and the JS fallback re-enables. Never leave the user with silence.
- Page JS (`browser_capture.js`) in native mode does **media control only** (play/pause/seek/loop/title reports): no `AudioContext`, no `AudioNode.prototype` patches, no `createMediaElementSource`, no bridges. The page runs untouched (fewer site breakages, less RAM/CPU).

## 3. Risks → spikes (do these FIRST; results go in §8)

**S0 (owner: agent N) — does muting kill the loopback?** Process loopback taps the process's render stream. If Chromium's mute (`IsMuted` / `--mute-audio`) writes zeros upstream of the tap, a muted browser would capture silence, and routed mode needs another way to silence the local output.
Trials, using the installed Microsoft Edge (`msedge.exe`) as proxy, temporary profile (`--user-data-dir=<temp>`), a local `tone.html` (Web Audio oscillator 440 Hz at gain 0.03, `--autoplay-policy=no-user-gesture-required`), window moved off-screen, **each tone ≤ 4 s, low level, and warn nobody else is affected (it is audible)**:
 - T1 baseline: loopback of the Edge tree → RMS dBFS (expect tone).
 - T2 `--mute-audio` (proxy for IsMuted): RMS?
 - T3 baseline + set the audio-service process's session volume to 0 via `IAudioSessionManager2`/`ISimpleAudioVolume` (find the session by PID in the tree): RMS of capture? And is it actually inaudible (use the default endpoint's peak meter `IAudioMeterInformation` as the "was it audible" proxy)?
 - T4 audio-service child present in the tree (log PIDs/parents).
Decision tree (agent records the outcome, §8):
 - T2 captures the tone → mute strategy **M1: `IsMuted=true`** (simplest).
 - else T3 captures and endpoint meter is silent → **M2: session volume 0** on the tree's sessions (needs a periodic re-apply, sessions appear/disappear).
 - else neither → native mode is not viable for routed playback: stop, report to the coordinator (fall back to the worklet+Worker plan).

**S1 (owner: agent W) — separate environment works in Tauri/wry.** `WebviewBuilder::data_directory(<app local data>\EBWebView-browser)` + the browser's own `additional_browser_args`; confirm `platform.environment()`/`ICoreWebView2::BrowserProcessId()` differs from the main webview's, and that `window.add_child` with a different environment works (one window, two environments). If wry refuses, report; fallback is a separate top-level window hosting the browser.

**S2 (agent W) — RAM baseline** (§6.3) before changing anything.

## 4. Work package N — native capture (Sonnet agent N)

Owns: `desktop/src-tauri/src/native_capture.rs` (new), `desktop/src-tauri/examples/loopback_spike.rs` (new, S0), `desktop/src-tauri/Cargo.toml` (dependency/feature additions only), the `mod native_capture;` line in `desktop/src-tauri/src/lib.rs`, and §8 of this file (results).
Must not touch: `browser.rs`, `browser_capture.js`, any Python.

Use **Context7** for exact signatures (library ids: `/microsoft/windows-rs` v0.62, `/websites/microsoft_github_io_windows-docs-rs_doc_windows`, `/websites/learn_microsoft_en-us_microsoft-edge_webview2`). Reference implementation to follow: Microsoft's *ApplicationLoopback* sample (Windows-classic-samples).

### 4.1 Activation (per the MS sample)
1. `PROPVARIANT` of `VT_BLOB` pointing at `AUDIOCLIENT_ACTIVATION_PARAMS { ActivationType: AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK, Anonymous.ProcessLoopbackParams { TargetProcessId, ProcessLoopbackMode: PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE } }`.
2. `ActivateAudioInterfaceAsync(VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK, &IAudioClient::IID, Some(&propvariant), &handler)`; the handler is a `#[implement(IActivateAudioInterfaceCompletionHandler)]` object that signals an event; wait (timeout 5 s), `GetActivateResult`.
3. `IAudioClient::Initialize(AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_LOOPBACK | EVENTCALLBACK | AUTOCONVERTPCM | SRC_DEFAULT_QUALITY, 0 /*buffer duration: let the engine pick, ~20 ms*/, 0, &WAVEFORMATEX{ IEEE float 32, 2 ch, rate = requested engine rate }, None)`. **Note:** this virtual device has no mix format: the format must be supplied. The rate is the backend's `rate` message (the engine rate, so no later resampling); default 48000.
4. `SetEventHandle`, `GetService::<IAudioCaptureClient>()`, `Start()`.

### 4.2 Real-time rules for the capture thread
- Dedicated thread; `AvSetMmThreadCharacteristicsW("Pro Audio")` + `AvSetMmThreadPriority(HIGH)`; COM initialised MTA on that thread.
- Loop: `WaitForSingleObject(event, 100 ms)` → drain `GetNextPacketSize/GetBuffer/ReleaseBuffer` until empty. Handle `AUDCLNT_BUFFERFLAGS_SILENT` (write zeros), `DATA_DISCONTINUITY` (count it in telemetry), `TIMESTAMP_ERROR`.
- **No allocation, no locks, no logging, no I/O** on this thread: copy into a preallocated lock-free SPSC float ring (capacity ≥ 1 s of audio; `AtomicUsize` cursors with Acquire/Release; frames written after the data copy). If the ring is full: drop the newest *whole packet*, count it.
- Sender thread (normal priority above-normal): wakes on a `Condvar`/event when ≥ 1024 frames are available, sends binary WS messages of exactly interleaved float32 stereo, 1024 frames (8192 bytes) each (the backend requires `len % 8 == 0`). Backpressure: if the WS write blocks/fails, drop whole chunks and count; reconnect with backoff 0.5→4 s.

### 4.3 Backend protocol (client of `WS /api/browser/audio`)
- URL from `crate::browser::audio_url()` (agent W makes it `pub(crate)`); contains the token.
- On open send `{"role":"native"}` then `{"sampleRate": <capture rate>}`. Receive `{"route": bool, "rate": n, "tap": bool}` on connect and on every change (see `app/browser_audio.py` module docstring). Send `{"gaps": n}` = total ring-overflow + discontinuity count (the backend already logs it as "lost blocks").
- Public API (the contract agent W codes against — keep these exact names):
```rust
pub fn supported() -> bool;                          // Windows build >= 19041
pub fn init(app: tauri::AppHandle);                  // once at startup: spawns the manager (idle, no threads running)
pub fn attach(app: &tauri::AppHandle, browser_pid: u32, set_muted: Box<dyn Fn(bool) + Send + Sync>);
pub fn detach();                                     // webview closed/recreated: stop capture, unmute not required
pub fn status() -> NativeStatus;                     // {state: idle|capturing|failed, packets, discontinuities, ring_drops, last_error}
```
  Emits a Tauri event `native-capture-status` (same payload) at ≤ 1 Hz while capturing. The manager owns the WS client, applies route/tap logic (§2: mute via `set_muted`, start/stop the loopback client), and the watchdog.
- If S0 chose M2, `native_capture.rs` also owns the session-volume muting (`IAudioSessionManager2` over the render endpoints, sessions whose PID is in the target tree; re-scan every 500 ms while muted) and `set_muted` becomes a no-op hint.

### 4.4 Tests / deliverables
- `cargo check` and `cargo test` in `desktop/src-tauri` clean (no new warnings). Pure-logic unit tests: ring correctness (wrap, full, concurrent producer/consumer), float conversion/chunking (arbitrary packet sizes → exact 1024-frame messages, remainder carried), protocol state machine (route/tap transitions → expected mute/capture actions, using a fake WS and fake loopback behind small traits so the logic is testable without Windows audio), watchdog.
- `examples/loopback_spike.rs`: CLI `loopback_spike --pid <pid> --seconds 3 --rate 48000` printing RMS/peak dBFS and packet/discontinuity counts, used for S0.
- §8 filled with the S0 numbers and the chosen mute strategy.
- A `#[ignore]` integration test that captures a spawned tone process tree.

## 5. Work package W — browser environment, RAM, JS slimming, backend roles (Sonnet agent W)

Owns: `desktop/src-tauri/src/browser.rs`, `desktop/src-tauri/src/browser_capture.js`, `app/browser_audio.py`, `tools/tests/test_browser_audio.py`, `tools/tests/test_browser_capture.js`, the settings plumbing for the two new settings (§5.4: `app/web.py` `_SETTINGS_DEFAULTS/_SETTING_CHOICES`, and the Configuration UI only if a toggle is needed — prefer none), `tools/browser_ram/measure.ps1` (new).
Must not touch: `native_capture.rs`, `Cargo.toml`, `lib.rs` (ask the coordinator if needed — N owns them).

Use **Context7** (`/tauri-apps/tauri-docs`, `/websites/learn_microsoft_en-us_microsoft-edge_webview2`, `/wravery/webview2-rs`).

### 5.1 Dedicated environment for the browser
- In `browser.rs::create`: `WebviewBuilder::data_directory(<app_local_data_dir>/EBWebView-browser)` + the browser's *own* `additional_browser_args` (start from `crate::WEBVIEW_ARGS`, add measured memory flags only if S2 proves they help; do **not** add `--mute-audio`). Keep `.additional_browser_args` identical for every webview that shares this new environment (only the browser uses it).
- Logins: this is a different profile folder, so existing browser logins reset **once**. Log a one-line notice in `browser.rs` comments and tell the coordinator; do not try to copy cookies (DPAPI-bound, files locked).
- After creation: `ICoreWebView2::BrowserProcessId()` → `native_capture::attach(&app, pid, set_muted)`, where `set_muted` casts to `ICoreWebView2_8` and `SetIsMuted` on the UI thread (`with_webview`). Detach before the webview is closed/recreated; re-attach on re-creation (new PID).
- `crate::browser::audio_url()` becomes `pub(crate)`.

### 5.2 RAM reduction
1. **No idle close (removed).** The browser is never closed, destroyed, or paused automatically for inactivity: the idle close cut the user's audio. Only the activity-gated trim below remains.
2. **Hidden trim**: `MemoryUsageTargetLevel_LOW` only when the backend explicitly reports no audio activity; **never call `TrySuspend`** (it pauses the page).
3. **Slim page script**: in native mode `browser_capture.js` (placeholder `__VEXT_NATIVE__` replaced by `true/false` in `create`) skips every audio hook (see §2) and only keeps media events/control/loop and the control WS: on open send `{"role":"control"}`, never frames. Script mode (fallback) keeps today's behaviour unchanged. The switch is `native_capture::supported()` and a runtime message `{"native":"failed"}` from the backend → script re-enables itself.
4. **Measure** (`tools/browser_ram/measure.ps1`): sums WorkingSet and PrivateBytes of all `msedgewebview2.exe` processes whose command line contains the given user-data folder, for states: A browser never opened; B open on about:blank; C YouTube playing visible; D YouTube playing hidden (LOW); E closed by idle. Output a table; the agent runs states it can without opening VEXT's GUI (A/E from process lists; the rest are for the user — the script must be runnable by the user: `pwsh tools\browser_ram\measure.ps1 -Folder <path>`).

### 5.3 Backend (`app/browser_audio.py`), additive
- Text messages `{"role":"native"}` / `{"role":"control"}` set `conn.role` (default `"page"` = today's all-in-one JS client, so the fallback keeps working unchanged).
- A `native` connection is the audio source: it takes the route like any frame sender. A `control` connection never sends frames; its `media` reports must reach `plugin_host.browser_transport` and `player()` **when a native source is the active audio conn** (today `_transport_report` only forwards for `self.active is conn`; extend: forward for the control conn when the active conn is a native one). Keep `{"gaps"}` accounting per conn.
- When the native client reports `{"native":"failed"}` the router stores `native_failed = True` and sends `{"native":"failed"}` to control conns (the page script then switches to script capture); cleared when a native conn reconnects healthy.
- `status()` gains `native: {connected, failed}`.
- Tests: extend `tools/tests/test_browser_audio.py` (roles, transport forwarding from a control conn, native failure broadcast); JS: extend `tools/tests/test_browser_capture.js` for `__VEXT_NATIVE__ = true` (no AudioContext created, no `AudioNode.prototype` patched, media control still works).

### 5.4 Settings
`browser_capture_mode` (`auto|script`, default `auto` = native when supported). Server-side validated like the other settings in `app/web.py`. No UI required beyond what exists; if you add one, mirror the existing select style in `app/static/js/audio-settings.js`/browser settings.

## 6. Acceptance gates

| Gate | Criterion |
|---|---|
| S0 | Mute strategy decided with numbers (§8). |
| N | `cargo check` + `cargo test` clean; ring/protocol/watchdog tests pass; spike binary works against Edge. |
| W | `pytest tools/tests/test_browser_audio.py` and node JS tests pass; `cargo check` clean with N's API; S1 confirmed (distinct `BrowserProcessId`); measure.ps1 runs. |
| Coordinator | Joint `cargo check`; Python/JS tests; then back up, release build, and **user verification**: YouTube 10 min on SSL ASIO 44.1/2048, `page_gaps`=0 equivalents (`ring_drops`, discontinuities = 0), inaudible local playback while routed, RAM table C/D/E. |

## 7. Rules for both agents
No commits/pushes/stash/reset (the tree has many uncommitted changes that are not yours); touch only the files you own; do not launch VEXT's GUI or the release build; the only audible test is the S0 tone (≤ 4 s each, gain 0.03) — keep it short; Python via `.venv-native\Scripts\python.exe`; prefer Context7 over memory for any Windows/Tauri/WebView2 API; report files changed, API, test output, and anything you could not do. If a spike result contradicts this spec, **stop and report** rather than improvising.

## 8. Spike results (agent N fills in)
### S0 result (agent N, 2026-11-25): NEITHER M1 nor M2. Native mode is not viable for routed playback with these mute mechanisms. Work stopped after the spike; section 4.1-4.4 NOT implemented (native_capture.rs is still the coordinator's stub).

Setup: `desktop/src-tauri/examples/loopback_spike.rs` (`--trials <msedge.exe>`, `--pid`, `--probe`). The standalone `msedgewebview2.exe` cannot be launched as a browser (exits with code 13), and there is no msedge.exe under `Program Files\Microsoft\Edge`, so the proxy was the installed `C:\Program Files (x86)\Microsoft\EdgeCore\158.0.4370.33\msedge.exe` (same version as the WebView2 runtime 158.0.4370.33), temporary `--user-data-dir`, `--autoplay-policy=no-user-gesture-required`, window at -32000,-32000, `--app=file:///...tone.html`: 440 Hz sine, gain 0.03 (expected peak -30.5 dBFS, RMS -33.5 dBFS), 3.5 s; capture 6.5 s at 48 kHz float32 stereo, process loopback of the msedge root PID with INCLUDE_TARGET_PROCESS_TREE. Activation, `#[implement]` handler, format-supplied Initialize and event-driven capture all worked first try (0 discontinuities, ~550 packets per 6.5 s, no silent-flag packets; the muted trials delivered real packets of zeros, not SILENT-flag packets).

| Trial | Loopback RMS (loudest 100 ms block) | Loopback peak | Default-endpoint meter max (audible proxy) |
|---|---|---|---|
| T1 baseline | -33.5 dBFS (whole window -37.1, tone is 3.5 of 6.5 s) | -30.4 dBFS | 0.0300 (-30.5 dB): audible |
| T2 `--mute-audio` | -120 dBFS (digital silence) | -120 dBFS | 0.0000 |
| T3 baseline + `ISimpleAudioVolume::SetMasterVolume(0)` on every session of a PID in the tree, re-applied every 50 ms (68-75 sessions touched) | -120 dBFS (digital silence) | -120 dBFS | 0.0000 |
| T4 tree | 16-18 processes under the root: browser, crashpad-handler(s), gpu-process, utility network.mojom.NetworkService, storage.mojom.StorageService, `audio.mojom.AudioService` (the process that owns the render session; present and a direct child of the browser root), entity_extraction_service, PooledProcess2, renderers (8-9) | | |

Conclusions:
- T1 proves the capture method itself works and is accurate (peak -30.4 dBFS = 0.03, RMS matches a 0.03 sine).
- T2: Chromium's mute writes zeros upstream of the tap. The loopback of a muted browser is silence, so M1 (`IsMuted=true`) is **not** usable for routed playback.
- T3: process loopback is taken after the per-session volume, so session volume 0 also silences the capture (and the endpoint). M2 is **not** usable either.
- Therefore neither mute mechanism lets the browser be silent locally while its loopback still carries the signal. Per the decision tree: stop and report; fallback is the worklet+Worker plan (or a different silencing mechanism, see "Untested ideas").

Gotchas found (useful for whoever continues):
- Windows **persists per-app session volume** (keyed by the app, i.e. msedge.exe): after a session-volume-0 test, later Edge sessions start at volume 0 and everything is silent (this caused false negatives in my first runs: tone "running" but meter 0.0000). The spike now resets the tree's sessions to 1.0 every tick and after T3. If the user's Edge/WebView2 ever plays silently after this work, that is the cause: set it back in the Volume Mixer. Any production M2-style code must also restore volume to 1.0 on detach and on exit.
- `windows` 0.62 needs `windows-core = "0.62"` as a direct dependency for `#[implement]` to compile (added to Cargo.toml together with features Win32_Media_Audio, Win32_Media_Audio_Endpoints, Win32_Media_Multimedia, Win32_System_Com, Win32_System_Com_StructuredStorage, Win32_System_Variant, Win32_System_Diagnostics_ToolHelp, Win32_Security).
- The PROPVARIANT blob must be wrapped in `ManuallyDrop` (its Drop would CoTaskMemFree a stack pointer).

Untested ideas (outside this spike's scope, for the coordinator): (a) route the browser's output endpoint to a null/virtual render device (per-app output device via the Windows app-volume/IPolicyConfig, or WebView2 `setSinkId`-style output selection in the page) so the local speakers are silent while the process loopback, which is per-process, still receives the stream; this needs its own spike (does process loopback survive an endpoint with no sink, and is IPolicyConfig acceptable); (b) leave page-side JS capture as the routed path and use the native loopback only as a tap (route=false) source, since an audible browser is exactly what tap wants.
