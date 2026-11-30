// Injected into every page (all frames) of the Playground's browser webview.
// Takes the audio of <video>/<audio> and page-owned Web Audio graphs and, while VEXT
// routes it (a plugin is open), streams it to the backend instead of the
// speakers, so it is only heard after the plugin has processed it.
//
// Native mode (__VEXT_NATIVE__ replaced by true in browser.rs::create, when VEXT's Rust
// WASAPI process-loopback client captures the browser, native_capture.rs): this script does
// media control ONLY. It creates no AudioContext, patches no AudioNode / AudioContext
// prototype, makes no createMediaElementSource and sends no frames: the page runs
// untouched. Its WebSocket says {"role": "control"} and reports/obeys the player as below.
// If the backend says {"native": "failed"} (the native capture broke), the script
// switches itself to script mode (below) and says {"role": "page"}.
// The backend also asks for the stream when it wants to see the sound (the
// Analyzer, a recording of the browser: "tap"): the page then sends its frames
// and stays audible, as it plays them itself.
// Media with DRM (mediaKeys set) is left alone: the browser would only give
// silence for it, so it keeps playing normally instead.
//
// The backend says its sample rate on connect ({"route": bool, "rate": n,
// "tap": bool}, and again whenever route or tap changes). The audio context is created at that rate, so
// nothing needs converting; media that starts playing before the rate is known
// is taken over once it arrives. A media element stays bound to the context it
// was first connected to, so if the rate changes later the context can't be
// replaced: the tap then resamples to the new rate instead.
//
// The capture is an AudioWorkletNode (browser.rs bypasses the page's CSP through the DevTools
// protocol, so the blob module loads even on YouTube): the audio thread fills 1024-frame
// blocks and hands them over a MessageChannel straight to a dedicated Worker that owns the
// WebSocket, so the page's main thread is not on the audio path. When no Worker can be made the
// main thread owns the socket (the worklet then posts to it); when the worklet is refused
// anyway, a ScriptProcessorNode (SCRIPT_CHUNK frames, main thread) is the last resort.
// Every block leaves as one binary packet with a 24-byte little-endian header:
//   'VXA1' (4 bytes) | u32 seq | u64 frame_counter | u32 rate | u16 channels | u16 frames
// followed by frames*channels interleaved float32 (see vextSender). The backend counts
// lost / reordered packets exactly from seq and frame_counter. A page too busy to run a
// callback (ScriptProcessor) or a stalled socket loses blocks: the sender counts them and tells
// the backend ({"gaps": n}, the total so far, at most once a second while it grows), so the
// Log can say what happened. The capture's mode is reported once:
// {"capture": {mode: "worklet"|"script", worker: bool, bypass_csp: bool}}.
//
// The player: the media element that played last is this frame's player. Its
// state goes to the backend ({"media": {playing, t, d, rate, loop, title}}, on
// every play / pause / seek and 4 times a second while it plays), which shows
// it as the Analyzer's timeline and plays / pauses / seeks / loops it from
// there ({"media": {"action": "play"|"pause"|"toggle"|"seek", "t": s}},
// {"loop": [a, b] | "all" | null}). A loop is kept by this script: past its
// end the player goes back to its start.
(() => {
  if (window.__vextCapture) return;
  window.__vextCapture = true;
  // Builds and sends the capture packets. SELF-CONTAINED (no outer variables): its source text is
  // also run inside the capture Worker (vextSender.toString()), and by the main thread when no
  // Worker exists. emit(x) sends a string or an ArrayBuffer, queued() is the socket's buffered
  // bytes, open() whether it can send.
  function vextSender(emit, queued, open) {
    let live = false, ready = false;      // routed/tapped; the backend's rate is known
    let seq = 0, lastEnd = -1;            // next packet number; frame counter after the last block
    let gaps = 0, reportedGaps = 0, reportedAt = 0;
    // Last stereo frame sent and whether a gap happened since: crossfades ~2 ms across lost blocks
    // so page jank doesn't pop the plugin.
    let hasPrev = false, prevL = 0, prevR = 0, hadGap = false;
    return {
      state(isLive, isReady) {
        if (isLive !== live) { lastEnd = -1; hasPrev = false; hadGap = false; }
        live = !!isLive; ready = !!isReady;
      },
      reset() { reportedGaps = 0; },      // a new connection: the backend counts again from 0
      stats() { return { gaps, seq }; },
      // pcm: interleaved stereo Float32Array (or a function making it, called only once the block
      // is known to be sendable); at: the frame counter of its first frame; n: frames; resync: the
      // source paused (no input), so the counter jump isn't a loss.
      block(pcm, at, sr, n, resync) {
        if (!live) { lastEnd = -1; return; }
        if (resync) lastEnd = -1;
        if (lastEnd >= 0 && at - lastEnd > n / 2) {
          gaps += Math.max(1, Math.round((at - lastEnd) / n));
          if (hasPrev) hadGap = true;
        }
        lastEnd = at + n;
        if (gaps !== reportedGaps && Date.now() - reportedAt >= 1000 && open()) {
          reportedGaps = gaps;
          reportedAt = Date.now();
          emit(JSON.stringify({ gaps }));
        }
        if (!ready || !open()) return;
        // send() queues bytes even when the backend stops consuming. Keep at most half a second of
        // audio queued; stale live audio cannot be caught up later. Checked before allocating a
        // block: a stalled socket must not keep allocating. The packet number is spent so the
        // backend sees the loss in seq too.
        const bytes = n * 8;
        if (queued() + bytes > Math.max(bytes, sr * 8 * 0.5)) {
          gaps++;
          seq = (seq + 1) >>> 0;
          if (hasPrev) hadGap = true;
          return;
        }
        if (typeof pcm === 'function') pcm = pcm();
        if (n < 1) return;
        const buf = new ArrayBuffer(24 + n * 8);
        const dv = new DataView(buf);
        dv.setUint8(0, 0x56); dv.setUint8(1, 0x58); dv.setUint8(2, 0x41); dv.setUint8(3, 0x31);  // 'VXA1'
        dv.setUint32(4, seq, true);
        dv.setUint32(8, at % 4294967296, true);
        dv.setUint32(12, Math.floor(at / 4294967296), true);
        dv.setUint32(16, Math.round(sr), true);
        dv.setUint16(20, 2, true);
        dv.setUint16(22, n, true);
        seq = (seq + 1) >>> 0;
        const out = new Float32Array(buf, 24, n * 2);
        out.set(pcm.length === n * 2 ? pcm : pcm.subarray(0, n * 2));
        if (hadGap && hasPrev) {
          const xfade = Math.min(96, n);
          for (let i = 0; i < xfade; i++) {
            const w = i / xfade;
            out[2 * i] = prevL + (out[2 * i] - prevL) * w;
            out[2 * i + 1] = prevR + (out[2 * i + 1] - prevR) * w;
          }
        }
        hadGap = false;
        prevL = out[2 * n - 2];
        prevR = out[2 * n - 1];
        hasPrev = true;
        emit(buf);
      },
    };
  }

  // The Worker that owns the audio WebSocket. Its blocks arrive from the AudioWorklet's
  // MessageChannel port (or, for the ScriptProcessor, from the main thread); the main thread
  // only relays text (media reports, route/tap messages) through it.
  const VEXT_WORKER_SOURCE = `const vextSender = ${vextSender.toString()};
  let ws = null;
  const sender = vextSender(
    (x) => { if (ws && ws.readyState === 1) ws.send(x); },
    () => (ws ? ws.bufferedAmount : 0),
    () => !!ws && ws.readyState === 1);
  const feed = (m) => sender.block(m.pcm, m.at, m.sr, m.pcm.length >> 1, m.rs);
  self.onmessage = (e) => {
    const m = e.data;
    if (m.t === 'open') {
      sender.reset();
      const s = ws = new WebSocket(m.url);
      s.binaryType = 'arraybuffer';
      s.onopen = () => self.postMessage({ t: 'open' });
      s.onmessage = (ev) => self.postMessage({ t: 'message', data: ev.data });
      s.onclose = () => { if (ws === s) ws = null; self.postMessage({ t: 'close' }); };
      s.onerror = () => {};
    } else if (m.t === 'send') { if (ws && ws.readyState === 1) ws.send(m.data); }
    else if (m.t === 'state') sender.state(m.live, m.ready);
    else if (m.t === 'block') feed(m);
    else if (m.t === 'port') m.port.onmessage = (ev) => feed(ev.data);
  };
  self.postMessage({ t: 'ready' });`;

  const AUDIO_URL = '__VEXT_AUDIO_URL__';
  // Quoted so the file is valid JS before browser.rs replaces it: unreplaced = script mode.
  let native = '__VEXT_NATIVE__' === 'true';
  // Frames per AudioWorklet block (~21 ms at 48 kHz). The backend forwards whatever length arrives.
  const BLOCK = 1024;
  // Frames per ScriptProcessor buffer, when the AudioWorklet can't load: ~85 ms at 48 kHz,
  // so a busy main thread drops far fewer callbacks.
  const SCRIPT_CHUNK = 4096;
  let ctx = null, dry = null, tap = null, ws = null, routed = false, tapped = false;
  let tapOutput = null, tapConnected = false;
  let rate = 0;                 // the backend's rate; 0 = not known yet
  // Packet builder for the main thread (used when no Worker owns the socket).
  const sender = vextSender(
    (x) => { if (ws && ws.readyState === 1) ws.send(x); },
    () => (ws ? ws.bufferedAmount : 0),
    () => !!ws && ws.readyState === 1);
  // The capture Worker (null until the first connect, and again if it failed: workerFailed).
  let worker = null, workerReady = false, workerFailed = false;
  let workletNode = null, workletLinked = false;
  let captureSent = '';          // the last {"capture": ...} report
  let player = null;            // the media element that played last (the timeline's player)
  let loop = null;              // [a, b] (seconds) or 'all': kept by checkLoop()
  let mediaTimer = 0, loopTimer = 0;
  const hooked = new WeakSet();
  const pageMedia = new WeakSet(); // elements already owned by the site's audio graph
  const waiting = new Set();    // media that played before capture was needed
  const tapSources = [];        // AudioNodes feeding `tap`, reconnected if upgraded to AudioWorklet

  // ---- capture Worker: owns the audio WebSocket so the page's main thread is off the audio path ----

  function workerUp() { return !!worker && workerReady && !workerFailed; }

  function ensureWorker() {
    if (worker || workerFailed || native) return worker;
    try {
      if (typeof Worker !== 'function' || typeof Blob !== 'function' || typeof URL?.createObjectURL !== 'function') {
        workerFailed = true;
        return null;
      }
      const url = URL.createObjectURL(new Blob([VEXT_WORKER_SOURCE], { type: 'text/javascript' }));
      worker = new Worker(url);
      try { URL.revokeObjectURL(url); } catch { /* the Worker has its copy */ }
    } catch { worker = null; workerFailed = true; return null; }
    worker.onmessage = (e) => onWorkerMessage(e.data);
    worker.onerror = () => failWorker();
    worker.onmessageerror = () => failWorker();
    return worker;
  }

  // The Worker could not start (CSP, blocked blob) or died: the main thread owns the socket from now on.
  function failWorker() {
    if (workerFailed && !worker) return;
    workerFailed = true;
    workerReady = false;
    try { worker && worker.terminate(); } catch { /* gone */ }
    worker = null;
    if (workletNode && workletLinked) {
      try { workletNode.port.postMessage({ out: null }); } catch { /* node gone */ }
    }
    workletLinked = false;
    const f = ws;
    if (f && f.viaWorker && !f.real) f.fallback();
    reportCapture();
  }

  function onWorkerMessage(m) {
    const f = ws;
    if (m.t === 'ready') {
      workerReady = true;
      syncSender();
      linkWorklet();
      reportCapture();
    } else if (!f || !f.viaWorker) {
      return;
    } else if (m.t === 'open') { f.readyState = 1; if (f.onopen) f.onopen(); }
    else if (m.t === 'message') { if (f.onmessage) f.onmessage({ data: m.data }); }
    else if (m.t === 'close') { f.readyState = 3; if (f.onclose) f.onclose(); }
  }

  // A WebSocket look-alike whose real socket lives in the Worker (text only goes through it).
  function workerSocket() {
    const f = {
      viaWorker: true, real: null, readyState: 0, binaryType: 'arraybuffer',
      onopen: null, onmessage: null, onclose: null,
      get bufferedAmount() { return this.real ? this.real.bufferedAmount : 0; },
      send(x) {
        if (this.real) this.real.send(x);
        else if (worker && this.readyState === 1) worker.postMessage({ t: 'send', data: x });
      },
      // Worker lost: a plain socket on the main thread takes over this connection.
      fallback() {
        const r = new WebSocket(AUDIO_URL);
        r.binaryType = 'arraybuffer';
        this.real = r;
        this.readyState = 0;
        r.onopen = () => { this.readyState = 1; if (this.onopen) this.onopen(); };
        r.onmessage = (e) => { if (this.onmessage) this.onmessage(e); };
        r.onclose = () => { this.readyState = 3; if (this.onclose) this.onclose(); };
      },
    };
    worker.postMessage({ t: 'open', url: AUDIO_URL });
    return f;
  }

  // The sender's state (routed/tapped, backend rate known) lives in both places.
  function syncSender() {
    const live = routed || tapped, ready = rate > 0;
    sender.state(live, ready);
    if (workerUp()) worker.postMessage({ t: 'state', live, ready });
  }

  // Hands a captured block (interleaved stereo; `at` = frame counter of its first frame) on:
  // to the Worker when it owns the socket, else straight to the main-thread sender.
  function deliver(pcm, at, sr, n, resync) {
    if (workerUp()) {
      const a = typeof pcm === 'function' ? pcm() : pcm;
      worker.postMessage({ t: 'block', pcm: a, at, sr, rs: !!resync }, [a.buffer]);
    } else {
      sender.block(pcm, at, sr, n, resync);
    }
  }

  function reportCapture() {
    if (native || !ws || ws.readyState !== 1) return;
    const text = JSON.stringify({ capture: { mode: workletNode ? 'worklet' : 'script', worker: workerUp(), bypass_csp: window.__vextBypass === true } });
    if (text === captureSent) return;
    captureSent = text;
    ws.send(text);
  }

  function reportSampleRate() {
    if (ctx && ws && ws.readyState === 1 && ctx.sampleRate > 0) {
      ws.send(JSON.stringify({ sampleRate: Math.round(ctx.sampleRate) }));
    }
  }

  function flushWaiting() {
    if (!rate || !(routed || tapped) || !waiting.size) return;
    const pending = [...waiting];
    waiting.clear();
    for (const el of pending) hook(el);
  }

  function connect() {
    if (ws) return;
    sender.reset();  // the backend counts per connection: send the gap total again
    captureSent = '';
    if (ensureWorker() && !workerFailed) {
      ws = workerSocket();
    } else {
      ws = new WebSocket(AUDIO_URL);
      ws.binaryType = 'arraybuffer';
    }
    ws.onopen = () => {
      ws.send(JSON.stringify({ role: native ? 'control' : 'page' }));
      reportSampleRate();
      reportCapture();
      sendMedia();
    };
    ws.onmessage = (e) => {
      let m;
      try { m = JSON.parse(e.data); } catch { return; /* not for us */ }
      if (typeof m.rate === 'number' && m.rate > 0 && m.rate !== rate) {
        rate = m.rate;
        syncSender();
      }
      if (m.native === 'failed' && native) leaveNative();
      if (typeof m.tap === 'boolean') { tapped = m.tap; updateTap(); }
      if (typeof m.route === 'boolean') setRoute(m.route);
      flushWaiting();
      // The backend asks for a pause (a browser recording ended and the Audio tab opened).
      if (m.pause === true) {
        for (const el of document.querySelectorAll('video, audio')) {
          try { el.pause(); } catch { /* not a playable element */ }
        }
        for (const el of waiting) {
          try { el.pause(); } catch { /* gone */ }
        }
      }
      if (m.media && typeof m.media === 'object') control(m.media);
      if ('loop' in m) setLoop(m.loop);
    };
    ws.onclose = () => {
      ws = null;
      tapped = false;
      setRoute(false);
      setTimeout(() => { if (ctx || waiting.size || player) connect(); }, 2000);
    };
  }

  // When VEXT plays the browser through its own ASIO/WASAPI device, detach this
  // AudioContext from the Windows default audio device: Chromium's shared WASAPI
  // stream would otherwise keep the default device open (and could contend with
  // the interface's clock, or leak the dry sound to the wrong device).
  function syncSink() {
    if (!ctx || typeof ctx.setSinkId !== 'function') return;
    try {
      const p = ctx.setSinkId(routed ? { type: 'none' } : '');
      if (p && typeof p.catch === 'function') p.catch(() => {});
    } catch { /* unsupported or blocked */ }
  }

  function setRoute(on) {
    routed = on;
    syncSink();
    if (dry) dry.gain.setTargetAtTime(on ? 0 : 1, ctx.currentTime, 0.01);
    updateTap();
  }

  function updateTap() {
    syncSender();
    if (!tap || !tapOutput) return;
    const wanted = routed || tapped;
    if (wanted === tapConnected) return;
    if (wanted) tap.connect(tapOutput);
    else tap.disconnect(tapOutput);
    tapConnected = wanted;
    if (wanted) flushWaiting();
  }

  // Interleaved stereo at `ctx.sampleRate`: never resampled in JS (the worker's
  // C/FFmpeg resampler converts to the output device rate without aliasing).
  function frames(l, r) {
    const n = l.length;
    const out = new Float32Array(n * 2);
    for (let i = 0; i < n; i++) { out[2 * i] = l[i]; out[2 * i + 1] = r[i]; }
    return out;
  }

  const rawConnect = typeof AudioNode !== 'undefined' ? AudioNode.prototype.connect : null;
  const rawDisconnect = typeof AudioNode !== 'undefined' ? AudioNode.prototype.disconnect : null;

  function connectTapSource(source) {
    tapSources.push(source);
    if (rawConnect) rawConnect.call(source, tap);
    else source.connect(tap);
  }

  // The AudioWorklet's processor: accumulates BLOCK frames (interleaved) on the audio thread and
  // posts them, with the frame counter of the first one, to `out`: the Worker's MessageChannel
  // port once it has been handed over ({out: port}), else the node's own port (the main thread).
  const WORKLET_SOURCE = `class VextTap extends AudioWorkletProcessor {
    constructor() {
      super();
      this.pcm = new Float32Array(${BLOCK} * 2); this.n = 0; this.rs = false; this.out = this.port;
      this.port.onmessage = (e) => { if (e.data && 'out' in e.data) this.out = e.data.out || this.port; };
    }
    process(inputs) {
      const inp = inputs[0];
      if (!inp || !inp.length) { this.n = 0; this.rs = true; return true; }
      const c0 = inp[0], c1 = inp.length > 1 ? inp[1] : c0;
      let off = 0;
      while (off < c0.length) {
        const take = Math.min(${BLOCK} - this.n, c0.length - off);
        const pcm = this.pcm;
        for (let i = 0; i < take; i++) { pcm[2 * (this.n + i)] = c0[off + i]; pcm[2 * (this.n + i) + 1] = c1[off + i]; }
        this.n += take; off += take;
        if (this.n === ${BLOCK}) {
          this.out.postMessage({ pcm, at: currentFrame + off - ${BLOCK}, sr: sampleRate, rs: this.rs }, [pcm.buffer]);
          this.pcm = new Float32Array(${BLOCK} * 2); this.n = 0; this.rs = false;
        }
      }
      return true;
    }
  }
  registerProcessor('vext-tap', VextTap);`;

  // Gives the worklet a MessageChannel to the Worker (the main thread then is off the audio path).
  function linkWorklet() {
    if (!workletNode || workletLinked || !workerUp()) return;
    try {
      const channel = new MessageChannel();
      worker.postMessage({ t: 'port', port: channel.port2 }, [channel.port2]);
      workletNode.port.postMessage({ out: channel.port1 }, [channel.port1]);
      workletLinked = true;
    } catch { /* stays on the main-thread path */ }
  }

  function tryUpgradeWorklet(c, mute) {
    if (!c.audioWorklet || typeof AudioWorkletNode !== 'function'
      || typeof Blob !== 'function' || typeof URL?.createObjectURL !== 'function') return;
    let blobUrl = '';
    try { blobUrl = URL.createObjectURL(new Blob([WORKLET_SOURCE], { type: 'text/javascript' })); } catch { return; }
    c.audioWorklet.addModule(blobUrl).then(() => {
      URL.revokeObjectURL(blobUrl);
      if (ctx !== c) return;
      const node = new AudioWorkletNode(c, 'vext-tap', { numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [2] });
      node.port.onmessage = (ev) => {
        const { pcm, at, sr, rs } = ev.data;
        if (pcm) deliver(pcm, at, sr, pcm.length >> 1, rs);
      };
      const oldTap = tap;
      if (tapConnected) {
        try { if (rawDisconnect) rawDisconnect.call(oldTap, mute); else oldTap.disconnect(mute); } catch {}
        if (rawConnect) rawConnect.call(node, mute); else node.connect(mute);
      }
      for (const s of tapSources) {
        try { if (rawDisconnect) rawDisconnect.call(s, oldTap); else s.disconnect(oldTap); } catch {}
        try { if (rawConnect) rawConnect.call(s, node); else s.connect(node); } catch {}
      }
      oldTap.onaudioprocess = null;
      tap = node;
      workletNode = node;
      workletLinked = false;
      linkWorklet();
      reportCapture();
    }).catch(() => { try { URL.revokeObjectURL(blobUrl); } catch {} /* CSP refused the blob worklet: keep ScriptProcessor */ });
  }

  function ensureContext() {
    if (ctx) return ctx;
    // Native hardware sampleRate (never forced to VEXT's ASIO rate): audible speaker
    // playback and bridged site AudioContexts run 1:1 with Windows' mixer without glitches.
    ctx = new AudioContext({ latencyHint: 'playback' });
    syncSink();
    reportSampleRate();
    dry = ctx.createGain();
    dry.gain.value = routed ? 0 : 1;
    if (rawConnect) rawConnect.call(dry, ctx.destination);
    else dry.connect(ctx.destination);
    tap = ctx.createScriptProcessor(SCRIPT_CHUNK, 2, 2);
    tap.onaudioprocess = (e) => {
      const sr = ctx.sampleRate;
      deliver(
        () => frames(e.inputBuffer.getChannelData(0), e.inputBuffer.getChannelData(1)),
        Math.round(e.playbackTime * sr), sr, SCRIPT_CHUNK, false);
    };
    const mute = ctx.createGain();
    mute.gain.value = 0;  // the tap only runs while connected to the output
    tapOutput = mute;
    updateTap();
    if (rawConnect) rawConnect.call(mute, ctx.destination);
    else mute.connect(ctx.destination);
    tryUpgradeWorklet(ctx, mute);
    return ctx;
  }

  // The native capture failed (VEXT unmuted the browser): capture here, as script mode does.
  function leaveNative() {
    native = false;
    installBridges();
    if (ws && ws.readyState === 1) ws.send(JSON.stringify({ role: 'page' }));
    // What plays now is taken over once the backend's rate and route are known (flushWaiting).
    for (const el of document.querySelectorAll('video, audio')) {
      if (!el.paused && !el.ended) waiting.add(el);
    }
  }

  function hook(el) {
    if (native) return;  // native mode: the page's audio is never touched
    if (hooked.has(el) || pageMedia.has(el) || el.mediaKeys) return;
    if (!rate || !(routed || tapped)) {
      // Plays natively through the browser's hardware media pipeline until a plugin or Analyzer needs it.
      waiting.add(el);
      connect();
      return;
    }
    const c = ensureContext();
    try {
      const src = c.createMediaElementSource(el);
      if (rawConnect) rawConnect.call(src, dry); else src.connect(dry);
      connectTapSource(src);
      hooked.add(el);
    } catch { /* already owned by the page's own audio graph */ }
    if (c.state === 'suspended') c.resume();
  }

  // SoundCloud and other players own their AudioContext: taking their media
  // element again throws, while AudioBufferSourceNode players have no element
  // at all. Capture the final graph output instead. A MediaStream bridge mixes
  // every page context into our one capture context and one stream, preserving
  // the site's effects and avoiding a second audible path around the plugin.
  // Weak keys let replaced player graphs be collected on long-lived SPA pages.
  const bridges = new WeakMap();
  let bridgesInstalled = false;
  function installBridges() {
    if (bridgesInstalled || typeof AudioNode === 'undefined') return;
    bridgesInstalled = true;
    const nativeConnect = AudioNode.prototype.connect;
    const nativeDisconnect = AudioNode.prototype.disconnect;
    const nativeMedia = AudioContext.prototype.createMediaElementSource;
    AudioContext.prototype.createMediaElementSource = function (el) {
      const source = nativeMedia.call(this, el);
      if (this !== ctx) pageMedia.add(el);
      return source;
    };
    function outputFor(destination) {
      const site = destination && destination.context;
      if (!(site instanceof AudioContext) || site === ctx || destination !== site.destination
        || typeof site.createMediaStreamDestination !== 'function') return destination;
      let bridge = bridges.get(site);
      if (!bridge) {
        const capture = ensureContext();
        const sink = site.createMediaStreamDestination();
        const source = capture.createMediaStreamSource(sink.stream);
        nativeConnect.call(source, dry);
        connectTapSource(source);
        bridge = { sink, source };
        bridges.set(site, bridge);
        site.addEventListener('statechange', () => {
          if (site.state === 'closed') {
            nativeDisconnect.call(source);
            for (const track of sink.stream.getTracks()) track.stop();
            bridges.delete(site);
          }
        });
        connect();
        if (capture.state === 'suspended') capture.resume().catch(() => {});
      }
      return bridge.sink;
    }
    AudioNode.prototype.connect = function (destination, ...args) {
      let output = destination;
      try { output = outputFor(destination); } catch { /* keep the site's native output if unsupported */ }
      const result = nativeConnect.call(this, output, ...args);
      return output === destination ? result : destination;
    };
    AudioNode.prototype.disconnect = function (...args) {
      if (args.length && args[0] && args[0].context) {
        const site = args[0].context;
        const bridge = bridges.get(site);
        if (bridge && args[0] === site.destination) args[0] = bridge.sink;
      }
      return nativeDisconnect.apply(this, args);
    };
  }
  if (!native) installBridges();
  // browser.rs calls this when it could not attach the native capture to this webview.
  window.__vextLeaveNative = () => { if (native) leaveNative(); };

  // ---- the player ----

  function mediaState() {
    const el = player;
    if (!el) return null;
    const d = isFinite(el.duration) ? el.duration : 0;
    return { playing: !el.paused && !el.ended, t: el.currentTime || 0, d, rate: el.playbackRate || 1,
      loop, title: document.title || '' };
  }

  function sendMedia() {
    const m = mediaState();
    if (m && ws && ws.readyState === 1) ws.send(JSON.stringify({ media: m }));
  }

  function control(c) {
    const el = player;
    if (!el) return;
    const play = () => { const p = el.play(); if (p && p.catch) p.catch(() => { /* refused: stays paused */ }); };
    if (c.action === 'play') play();
    else if (c.action === 'pause') el.pause();
    else if (c.action === 'toggle') { if (el.paused || el.ended) play(); else el.pause(); }
    else if (c.action === 'seek' && typeof c.t === 'number' && isFinite(c.t)) el.currentTime = Math.max(0, c.t);
    sendMedia();
  }

  // Past the loop's end (or, for 'all', the media's end, before the site moves on to something else),
  // back to its start. Checked every 20 ms while a loop is set.
  function checkLoop() {
    const el = player;
    if (!el || !loop || el.paused) return;
    const d = isFinite(el.duration) ? el.duration : 0;
    const [a, b] = loop === 'all' ? [0, d - 0.12] : loop;
    if (b > a && el.currentTime >= b) {
      el.currentTime = a;
      sendMedia();
    }
  }

  function setLoop(value) {
    loop = value === 'all' || (Array.isArray(value) && value.length === 2 && value[1] > value[0]) ? value : null;
    clearInterval(loopTimer);
    loopTimer = loop ? setInterval(checkLoop, 20) : 0;
    sendMedia();
  }

  function onMediaEvent(e) {
    const el = e.target;
    if (!(el instanceof HTMLMediaElement)) return;
    if (e.type === 'play' || !player) player = el;
    if (el !== player) return;
    if (e.type === 'ended' && loop) {  // looping: the end goes back to the start (and plays on)
      el.currentTime = loop === 'all' ? 0 : loop[0];
      const p = el.play();
      if (p && p.catch) p.catch(() => { /* refused */ });
    }
    if (!mediaTimer) mediaTimer = setInterval(() => { if (player && !player.paused) sendMedia(); }, 250);
    if (!ws) connect();
    sendMedia();
  }

  document.addEventListener('play', (e) => {
    // Give the site's play handler a chance to claim its media source first.
    if (e.target instanceof HTMLMediaElement) Promise.resolve().then(() => hook(e.target));
  }, true);
  for (const type of ['play', 'pause', 'seeked', 'ended', 'durationchange', 'ratechange', 'emptied']) {
    document.addEventListener(type, onMediaEvent, true);
  }
})();
