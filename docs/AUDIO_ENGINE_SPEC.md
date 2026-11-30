# VEXT live-audio engine v2 — spec

Status: draft 2026-11-25. Scope: the **browser → output device** path (Playground browser, with or without a plugin), i.e.
`tauri/src/browser_capture.js` → `app/browser_audio.py` → `app/browser_direct.py` / plugin worker → `app/host_worker.py` live path → PortAudio (ASIO / WASAPI).
Not in scope: file playback, Patcher, Signal, VST hosting internals.

## 1. Symptom

YouTube played in the Playground browser is heard with clips and clicks, **even with no plugin loaded** (`browser_direct` path), on
SSL ASIO 44.1 kHz / 2048-sample buffer. Raising the buffer does not cure it, so the cause is not the *size* of the buffer but how audio is
captured, transported, paced and scheduled.

## 2. Current chain and where it breaks (code read, 2026-11-25)

| # | Stage | Where | Defect |
|---|-------|-------|--------|
| A | Capture | `browser_capture.js` | YouTube's CSP refuses the blob AudioWorklet, so capture falls back to a **ScriptProcessorNode on the page's main thread** (4096 frames). YouTube's main thread is busy → callbacks skipped → gaps (counted as `page_gaps`). Even when the worklet loads, its `postMessage` goes through the page main thread before `ws.send`. |
| B | Sink | same | `ctx.setSinkId({type:'none'})` while routed: the capture context is then clocked by Chromium's null sink (timer-driven), not a device — delivery is bursty. Needs jitter absorption downstream, never silence. |
| C | Transport | `browser_audio.py` | Frames pass through the **backend's asyncio loop** (shared with the UI, DB, Analyzer), with a numpy `abs().max()` per frame, then re-sent over TCP to the worker. Any loop stall = delay. No sequence numbers: losses are *inferred* from clocks. |
| D | Rate / drift | `host_worker._LiveOutStream`, `_LiveBuffer`, `_Resampler`/`_SincResampler`, `_slew_block` | Browser clock ≠ device clock (44.1/48 k, ppm drift). Handled by **discrete** tricks: block-wise linear "slew" above a threshold, **drop-oldest + 2 ms crossfade** when the buffer is full, **fade-out / silence / fade-in** when it runs dry. Each is an audible discontinuity (click) by design; a resampler (PyAV) sits *in front of* them and is reset-free but unaware of drift. |
| E | Output | `Player._run_live`, `_play_live_blocks`, `_stream_write` | PortAudio **blocking `write()`** from a Python thread, per-block numpy allocation, `soft_limit`, tap, tone mix, fades. One late write (GIL, GC, power throttling) = device xrun. ASIO blocking-write needs ≥2 blocks of latency and times out (-9987) when starved. |
| F | Scheduling | `host_worker._pro_audio_thread`, `main()` | MMCSS "Pro Audio" + FTZ/DAZ + `timeBeginPeriod(1)` + GC freeze exist. **Missing**: no `SetPriorityClass` / `SetThreadPriority`, and **no opt-out from Windows 11 EcoQoS / power throttling** for the headless worker (a hidden background process is a prime candidate for being demoted to efficiency cores / low timer resolution → glitches independent of buffer size). WebView2 may also throttle the page's timers/renderer when the window is occluded. |

Ranked suspects for "clicks with no plugin": F (throttled worker) ≈ A (main-thread capture of a heavy page) > D (drift handled by splicing) > E > C.
These are hypotheses: **Phase 0 exists to measure, not to guess** (the existing code is already a stack of patches — fades, crossfades, slews — for symptoms).

## 3. What FL Studio does (observed from its public import tables only)

Source: `FLEngine_x64.dll` (FL Studio 2026) import table read with REA (`inspect_pe_imports`, no execution, no decompilation — we only use API-level facts, never FL code).

| FL setting (screenshot) | API-level evidence | Meaning for VEXT |
|---|---|---|
| Priority: Highest | imports `SetPriorityClass`, `SetThreadPriority`, `GetThreadPriority`; **no static `avrt`/MMCSS import** | Priority = process priority class + audio-thread priority. VEXT today only sets MMCSS on two threads, never the class. Adopt a 3-step Priority setting (Normal / High / Highest). **Never** `REALTIME_PRIORITY_CLASS` (starves the system, needs privileges). |
| Multithreaded generator/mixer processing | `CreateThread`, `SetProcessAffinityMask`, `GetProcessAffinityMask`, `WaitForMultipleObjects(Ex)`, `SetEvent`/`ResetEvent` | Own worker pool synchronised with events (no polling/sleeps). VEXT's live path is single-stream: only need *separate* IO / render / output threads, event-driven, not a pool. |
| Hybrid playback tracking | `timeBeginPeriod`, `timeGetDevCaps`, timer-queue timers (`CreateTimerQueueTimer`) | Mix of timer-based and audio-clock position tracking. VEXT equivalent: the Analyzer timeline must follow the **device clock**, not wall-clock, for browser media. Low priority. |
| Mix in buffer switch / Triple buffer | driver callback + `dsound.dll` legacy | Render inside the driver callback (low latency) vs ahead thread (safe); triple buffer = one extra block of ring depth. VEXT equivalent: **callback-driven output pulling from a pre-rendered ring** (§4.4), with a configurable ring depth. |
| Safe overloads | — (behavioural) | When render can't finish in time, degrade gracefully (skip/bypass a block with a crossfade) instead of an xrun. Maps to the existing Safe Mode + render-time budget. |
| Smart disable | — | Stop processing silent inputs after the tail; VEXT has `LIVE_IDLE_S`. Keep. |
| Align tick lengths | — | Sequencer feature; not applicable. |

Also per the FL manual (public): the ASIO buffer is owned by the driver panel; FL never resizes it — the host adapts around it. Same rule for VEXT.

## 4. Target design

### 4.1 Principles (apply to every stage)
1. **No discontinuity by construction.** Never drop-and-splice, never stretch with block-wise slew. Rate/drift is absorbed *continuously* (§4.3). Silence is only played when input genuinely stopped.
2. **The real-time thread does no allocation, no logging, no locks shared with non-RT threads, no I/O.** It copies from a pre-allocated ring.
3. **Losses are explicit.** Every packet carries a sequence number + frame counter; gaps are counted exactly and concealed (hold/fade), never silently inferred.
4. **Measure everything.** One telemetry record per second (`live` event): ring fill (min/max), underruns, overruns, DLL ratio ppm, callback max duration, packets lost/reordered, page→worker latency.

### 4.2 Capture (browser)  — Work package WP-C
- `AudioWorkletProcessor` is the only capture path. To make it load on CSP sites (YouTube), enable **`Page.setBypassCSP`** for the Playground webview via WebView2 `CallDevToolsProtocolMethodAsync` (Tauri `with_webview`, `desktop/src-tauri/src/browser.rs`), and pass WebView2 browser args `--disable-renderer-backgrounding --disable-background-timer-throttling --disable-backgrounding-occluded-windows`. Keep ScriptProcessor only as a last-resort fallback, flagged in telemetry.
- The worklet posts blocks over a **MessageChannel port transferred to a dedicated Worker** (`new Worker(blobURL)`), which owns the `WebSocket`. The page main thread is *not* on the audio path.
- Binary packet: `u32 magic 'VXA1' | u32 seq | u64 frame_counter | u32 rate | u16 channels | u16 frames | f32[frames*channels]` (interleaved). No JS resampling, no JS crossfade (the worker conceals).
- Block size 1024 frames (≈21 ms at 48 k) from the worklet (not 2048/4096).

### 4.3 Rate/drift: continuous resampler — Work package WP-R
New pure-numpy module `app/hosting/live_resampler.py`:
- `AdaptiveResampler(in_rate, out_rate)`: variable-ratio fractional-delay interpolator (4-point/6-point Hermite or short windowed-sinc, polyphase table with linear table interpolation), carrying phase and history across calls so output is bit-continuous across block boundaries.
- `RateController`: a **delay-locked loop** (Adriaensen style, 2nd-order, loop bandwidth ≈0.05–0.2 Hz) steering `ratio = in_rate/out_rate · (1+ε)` so that ring fill converges to a target (e.g. 60 ms) with ε clamped to ±500 ppm and *slewed*, never stepped. Input: ring fill measured at each device callback, low-pass filtered.
- Replaces `_Resampler` (PyAV), `_SincResampler`, `_slew_block`, and the discard-with-crossfade in `_LiveBuffer`. Overflow (should never happen with the DLL) only clamps ε; as a last resort it drops whole input packets *with* a declick fade, and counts it.

### 4.4 Output: callback-driven, ring-fed — Work package WP-O
- `sd.RawOutputStream(callback=…)` (PortAudio callback mode; the driver's own thread pulls) instead of blocking `write()`. Callback body: read `frames` from a **pre-allocated lock-free SPSC float32 ring** (numpy + two integer cursors; single producer = render thread, single consumer = callback), apply master gain/limiter into `outdata` in place, record `status.output_underflow`. On ring empty: continue with the last-sample-held-and-faded for ≤ 5 ms, then silence; mark an underrun. `prime_output_buffers_using_stream_callback=True`.
- Render thread (resample → plugin/identity → tap → ring) runs ahead by `ring_target` and is **event-woken** by the ring's low-water mark and by input arrival (no 50 ms polling).
- ASIO: honour the driver's preferred buffer (as today); never resize. `latency` = 2 blocks.
- Fallback: if callback open fails, current blocking path remains (feature flag `audio_engine=legacy|v2`, default `v2` once Phase 2 passes).

### 4.5 Scheduling & power — Work package WP-P
New `app/hosting/rt_priority.py` (ctypes, Windows):
- `set_process_priority(level)`: `normal` → NORMAL_PRIORITY_CLASS; `high` → ABOVE_NORMAL→HIGH_PRIORITY_CLASS; `highest` → HIGH_PRIORITY_CLASS + audio threads at `THREAD_PRIORITY_TIME_CRITICAL`. Never realtime class.
- `disable_power_throttling()`: `SetProcessInformation(ProcessPowerThrottling, {Version=1, ControlMask=EXECUTION_SPEED|IGNORE_TIMER_RESOLUTION, StateMask=0})` (opt out of EcoQoS and of timer-resolution throttling; Windows 11) — applied at worker start. Also `SetPriorityClass` pairs with `PROCESS_MODE_BACKGROUND_END` (no-op if not in it).
- MMCSS "Pro Audio" on the audio callback/render threads as today (`AvSetMmThreadCharacteristicsW`), plus `AvSetMmThreadPriority(AVRT_PRIORITY_HIGH)`.
- New setting `audio_priority` (`normal|high|highest`, default `high`) read by `plugin_host._audio_settings()`, shown in Configuration > Audio (select, same style as Driver type), passed to workers as `priority`.
- Settings that are **not** copied from FL (not applicable): Hybrid tracking, Align tick lengths, Multithreaded mixer.

### 4.6 Transport (backend) — Work package WP-T
- `browser_audio.py` parses the new header (`seq`, `frame_counter`), counts loss/reorder exactly, keeps `{"gaps": n}` for compatibility, removes per-frame `np.abs().max()` (peak from header-less cheap check on a strided view, or sent by the page in the header as `u16 peak`).
- Forwards whole packets to the worker unchanged (worker parses header). Backpressure unchanged (drop whole packets, count).
- Phase 3 (optional, only if Phase 0 shows the backend loop is a bottleneck): page connects its audio WebSocket straight to the worker (control plane stays in the backend).

## 5. Phases and gates

| Phase | Deliverable | Gate |
|---|---|---|
| 0 | `tools/audio_lab/`: synthetic sender (sine + sweep; configurable jitter bursts, ±N ppm clock error, 44.1/48 k), output capture (null/virtual device or `out.write` tap), **click detector** (second-difference / spectral-flux outlier on a pure sine), and a report. Run the **current** engine first → baseline numbers. | Baseline reproduces clicks or proves the worker innocent (then WP-C/WP-T move up). |
| 1 | WP-P (priority/power) + WP-R (resampler) with unit tests; wired behind `audio_engine=v2` where needed. | Lab: 10 min, ±200 ppm drift, 30 ms jitter bursts → **0 clicks**, 0 underruns. Resampler: continuity (|Δ|max within 2× ideal sine step), ratio tracking, THD+N < −100 dB at ratio 1.0005. |
| 2 | WP-O callback output + ring. | Lab same gate with `ring_target` 60 ms; callback max < 25 % of the buffer period. |
| 3 | WP-C worklet+Worker+CSP bypass, WP-T header/telemetry. | Real YouTube 10 min on SSL ASIO 44.1/2048: `page_gaps = 0`, `underruns = 0`, audible A/B clean. |
| 4 | Build (`build_release.ps1`), changelog, remove legacy only after one release. | — |

## 6. Test requirements
- Python: pytest in `tools/tests/` (`test_live_resampler.py`, `test_rt_priority.py`, `test_live_ring.py`, extend `test_audio_glitches.py`, `test_browser_audio.py`). Use `.venv-native` (system Python lacks numpy/pytest).
- JS: `tools/tests/test_browser_capture.js` extended for packet header + worker path.
- Everything must run without audio hardware (mock `sounddevice`); Windows-only calls guarded by `os.name == "nt"` and wrapped so failure never raises.

## 7. Work-package ownership (disjoint files; `host_worker.py` integration done by the coordinator)
| WP | Files owned | Agent |
|----|-------------|-------|
| WP-0 lab | `tools/audio_lab/*`, `tools/tests/test_audio_lab.py` | Haiku |
| WP-P | `app/hosting/rt_priority.py`, `tools/tests/test_rt_priority.py`, settings plumbing in `app/config.py`, `app/plugin_host.py::_audio_settings`, `app/static/js/audio-settings.js` + index.html select | Haiku |
| WP-R | `app/hosting/live_resampler.py`, `tools/tests/test_live_resampler.py` | Gemini Flash |
| WP-O | `app/hosting/live_ring.py`, `tools/tests/test_live_ring.py` (ring + callback adapter; **not** yet wired into `host_worker.py`) | Gemini Flash |
| WP-C | `desktop/src-tauri/src/browser_capture.js` (+ `browser_capture_worker` inline), `tools/tests/test_browser_capture.js`; Rust CSP bypass in `desktop/src-tauri/src/browser.rs` | DeepSeek Flash |
| WP-T | `app/browser_audio.py`, `tools/tests/test_browser_audio.py` | DeepSeek Flash |

Rules for all workers: no commits, no pushes, touch only owned files, don't run the release build, report a diff summary + test output.

## 8. Pivot (2026-11-25): native loopback capture is NOT viable — JS capture it is

`docs/NATIVE_BROWSER_CAPTURE_SPEC.md` §8 (spike S0): process-loopback of the browser tree works, but both ways of silencing the browser locally (Chromium mute, per-session volume 0) also silence the loopback. A routed browser can only be silenced by taking its audio *into the page's own graph* (as the JS capture already does), so capture stays in the page. `native_capture.rs` stays a no-op stub (`supported() == false`), so the app uses script capture.

Kept from that work: dedicated WebView2 environment (`EBWebView-browser`), backend roles, the `browser_capture_mode` setting. (The idle close and its `browser_idle_close_s` setting were removed: the browser is never closed for inactivity.)

### WP-C2 (supersedes 4.2/4.T details) — what the JS capture must become
1. **CSP bypass** via DevTools protocol on the browser webview: `ICoreWebView2::CallDevToolsProtocolMethod("Page.setBypassCSP", {"enabled":true})` set BEFORE the first navigation (create on `about:blank`, set, then navigate; re-apply when needed) and for out-of-process iframes (`Target.setAutoAttach` flatten + `CallDevToolsProtocolMethodForSession`, ICoreWebView2_11). Goal: the blob AudioWorklet loads on YouTube; ScriptProcessor remains the last-resort fallback.
2. **Audio thread -> Worker, main thread off the path**: AudioWorkletProcessor accumulates 1024-frame blocks and posts them through a MessageChannel port (handed to it at construction) straight to a dedicated Worker (blob) that owns the WebSocket. If a Worker can't be created, the main thread owns the socket as today.
3. **Packet header** (24 bytes, little endian) before the interleaved float32 stereo: `'VXA1' u32 magic | u32 seq | u64 frame_counter | u32 rate | u16 channels | u16 frames`. The backend (`browser_audio.py`) detects the magic, counts loss/reorder exactly from `seq`/`frame_counter`, strips the header, and forwards raw floats to the worker unchanged; frames without the magic (old pages/fallback) are accepted as today. Drop the per-frame `np.abs().max()` (peak from a strided view or a 2-field header extension).
4. **Telemetry**: `{"gaps": n}` stays (total lost blocks, now exact); `status()` gains `capture: {mode: worklet|script, worker: bool, bypass_csp: bool, seq_lost, reordered}`.
5. Tests: node (`tools/tests/test_browser_capture.js`) for worklet+Worker packet building and header; pytest for header parsing/loss accounting/legacy acceptance.
