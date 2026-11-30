// The Analyzer section: one place to look at every sound VEXT plays. A bar picks the view
// (Spectrum, Spectrogram, Correlation, Imager), which signal (Before the plugin, After it, or
// Both) and the layout (both in one window, or Before | After side by side); a floating settings
// window (the Settings button) shows only what the view uses, Freq and Range as knobs
// (js/analyzer-knob.js); level meters sit on the right. Above the bar: the timeline with Play /
// Pause before it (js/analyzer-timeline.js).
//
// Frames come from VEXT.audioBus (the backend's analysis stream, or the Playground's in-page
// player); this file never fetches audio itself. It keeps a short history of each signal (so a
// new view starts with the last half second already in it) and feeds every view instance BOTH
// signals; the Signal selector only changes what is drawn.
//
// The views plug in through VEXT.AnalyzerViews (js/analyzer-dsp.js): Spectrum and Spectrogram
// are here, Correlation and Imager in js/analyzer-stereo.js. A view is created per pane:
//   create(pane, ctx) -> { feed(sig, frames, n, rate), draw(now), hover(x, y), reset(),
//                          snapshot(signals, w, h), destroy() }
//   pane: { el, canvas }  the shell sizes the canvas (device pixels) and clears it on a resize
//   ctx:  { dsp, params(), color(sig), signals(), dpr(), hasBefore(), theme() }
// The canvas's CSS `color` is the text colour; theme() is {version, font, line, grid, text, ...}.
// The shell draws the hover box, titles, badges and messages; a view draws inside its canvas.
//
// Drawing follows the transport clock at the configured refresh rate, even
// when the input is silent or a frame is delayed. Pause and manual Freeze
// preserve the picture; audio blocks are added only while the clock is running.
(function () {
  const V = globalThis.VEXT;
  if (!V || typeof V.registerSection !== 'function' || V.AnalyzerSection) return;
  const D = V.AnalyzerDSP;
  const Views = V.AnalyzerViews;
  const bus = V.audioBus;
  const K = V.AnalyzerKnob;
  if (!D || !Views || !bus || !K) { console.error('[analyzer] analyzer-dsp.js / audio-bus.js / analyzer-knob.js did not load'); return; }
  V.AnalyzerSection = true;

  const KEY = 'pa-analyzer';
  const SIGS = ['before', 'after'];
  const SIG_LABEL = { before: 'Before', after: 'After' };
  const SIG_BEFORE = ['before'];
  const SIG_AFTER = ['after'];
  const SIG_BOTH = ['before', 'after'];
  const SIG_NONE = [];
  const VIEW_ORDER = ['spectrum', 'spectrogram', 'correlation', 'imager'];
  const HAIRLINES = new Set(['spectrum', 'spectrogram']);
  const RING = 32768;               // frames each view keeps per signal (a power of two)
  const HIST_RING = 16384;          // frames the shell keeps to start a new view with
  const SLICE = 8192;               // the spectrogram takes new frames in pieces of at most this
  const MAX_COL_RATE = 60;          // standard spectrogram sampling rate (detail settings can use more)
  const WATCH_MS = 100;
  const FLOOR = 1e-20;
  const MINUS = D.MINUS;
  const SETWIN_KEY = 'pa-analyzer-setwin';
  const SETWIN_EDGE = 8;            // px in from the views' top right corner (the default place)
  // The four knobs of the settings window: the parameter, its steps, the caption under it, its format.
  const KNOBS = [
    { key: 'freqLo', steps: K.STEPS.freqLo, label: 'Lo', aria: 'Frequency low (Hz)', fmt: K.fmtFreq },
    { key: 'freqHi', steps: K.STEPS.freqHi, label: 'Hi', aria: 'Frequency high (Hz)', fmt: K.fmtFreq },
    { key: 'rangeLo', steps: K.STEPS.range, label: 'Lo', aria: 'Range low (dB)', fmt: K.fmtDb },
    { key: 'rangeHi', steps: K.STEPS.range, label: 'Hi', aria: 'Range high (dB)', fmt: K.fmtDb },
  ];

  const clamp = (v, lo, hi) => {
    if (v < lo) return lo;
    return Math.min(v, hi);
  };
  const esc = (v) => V.escHtml(v);
  const tauri = () => globalThis.__TAURI__ || null;
  const errText = (e) => (e && e.message) || String(e);
  const winLabel = (id) => (D.WINDOWS.find((w) => w[0] === id) || D.WINDOWS[0])[1];

  // ======================================================================================
  // Spectrum
  // ======================================================================================
  // The newest `block` frames of each signal, windowed, FFT, power-averaged over the Avg time
  // (RMS meter) or held per bin and falling (Peak meter); a thin max-hold line per signal.
  // The FFT runs at the draw rate, on whatever the ring holds then, and only when new frames
  // arrived since the last one.

  const fminOf = (p) => Math.max(p.freqLo, 1);
  const fhiOf = (p) => Math.max(p.freqHi, fminOf(p) * 1.01);

  // Log frequency grid (1-2-5 per decade) and dB grid with labels, over a W x H device-pixel canvas.
  function drawSpectrumGrid(c2d, W, H, p, t, dpr) {
    const fmin = fminOf(p);
    const fhi = fhiOf(p);
    const line = Math.max(1, Math.round(dpr));
    const logR = Math.log(fhi / fmin);
    c2d.font = `${10.5 * dpr}px ${t.font}`;
    c2d.fillStyle = t.grid;
    const xs = D.freqTicks(fmin, fhi, p.freqLo).map((tk) => ({ ...tk, x: Math.round((Math.log(tk.f / fmin) / logR) * W) }));
    for (const tk of xs) c2d.fillRect(Math.min(W - line, tk.x), 0, line, H);
    const range = p.rangeHi - p.rangeLo;
    let step = 6;
    while (step < 48 && (H / dpr) * (step / range) < 14) step *= 2;
    const ys = [];
    for (let db = Math.ceil(p.rangeLo / step) * step; db <= p.rangeHi + 1e-9; db += step) {
      ys.push({ db, y: Math.round(((p.rangeHi - db) / range) * H) });
    }
    for (const tk of ys) c2d.fillRect(0, Math.min(H - line, tk.y), W, line);
    c2d.fillStyle = t.text;
    c2d.textBaseline = 'bottom';
    drawSpectrumFrequencyLabels(c2d, xs, W, H, dpr);
    for (const tk of ys) {
      if (tk.y > H - 16 * dpr) continue;
      if (tk.y < 12 * dpr) { c2d.textBaseline = 'top'; c2d.fillText(D.fmtDb(tk.db, 0), 4 * dpr, tk.y + 2 * dpr); }
      else { c2d.textBaseline = 'bottom'; c2d.fillText(D.fmtDb(tk.db, 0), 4 * dpr, tk.y - 2 * dpr); }
    }
  }

  function drawSpectrumFrequencyLabels(c2d, xs, W, H, dpr) {
    let right = -1e9;
    for (const tk of xs) {
      const w = c2d.measureText(tk.label).width;
      // A label that would run past the right edge (the 20k at the default top) ends at the edge instead.
      let x = tk.x + 3 * dpr;
      if (x + w > W) x = W - 2 * dpr - w;
      if (x < right + 6 * dpr) continue;   // still dropped when it would overlap the one before it
      c2d.fillText(tk.label, x, H - 3 * dpr);
      right = x + w;
    }
  }

  // A small legend chip row ("Before ▬  After ▬") at the top left.
  function drawLegend(c2d, sigs, t, dpr) {
    c2d.font = `600 ${11.5 * dpr}px ${t.font}`;
    c2d.textBaseline = 'middle';
    let x = 40 * dpr;
    const y = 6 * dpr;
    const h = 19 * dpr;
    for (const sig of sigs) {
      const label = SIG_LABEL[sig];
      const w = c2d.measureText(label).width + 36 * dpr;
      c2d.fillStyle = t.chip;
      c2d.fillRect(x, y, w, h);
      c2d.fillStyle = t.line[sig];
      c2d.fillRect(x + 7 * dpr, y + h / 2 - dpr, 14 * dpr, 2 * dpr);
      c2d.fillText(label, x + 27 * dpr, y + h / 2 + 0.5 * dpr);
      x += w + 6 * dpr;
    }
  }

  // The curve in dB for one signal's current state.
  function refreshCurve(s, p) {
    const h = s.curve.length;
    if (p.meter === 'rms') for (let k = 0; k < h; k++) s.curve[k] = 10 * Math.log10(s.avg[k] + FLOOR);
    else s.curve.set(s.pk);
  }

  function updateSpectrumAverages(s, p, h, dt, FLOOR) {
    if (s.fresh || !s.have) {
      for (let k = 0; k < h; k++) {
        const d = 10 * Math.log10(s.pow[k] + FLOOR);
        s.db[k] = d; s.avg[k] = s.pow[k]; s.pk[k] = d; s.hold[k] = d;
      }
      s.fresh = false;
    } else {
      const alpha = 1 - Math.exp(-dt / p.avgTime);
      const fall = ((p.rangeHi - p.rangeLo) / p.avgTime) * dt;
      for (let k = 0; k < h; k++) {
        const d = 10 * Math.log10(s.pow[k] + FLOOR);
        s.db[k] = d;
        s.avg[k] += (s.pow[k] - s.avg[k]) * alpha;
        const fallen = s.pk[k] - fall;
        s.pk[k] = Math.max(d, fallen);
        s.hold[k] = Math.max(d, s.hold[k] - fall);
      }
    }
  }

  function drawTrace(g, sig, out, { W, H, p, t, dpr }) {
    const k = H / (p.rangeHi - p.rangeLo);
    const top = p.rangeHi;
    const px = out.px;
    let first = -1;
    let last = -1;
    for (let x = 0; x < W; x++) if (!Number.isNaN(px[x])) { if (first < 0) { first = x; } last = x; }
    if (first < 0) return;
    g.lineJoin = 'round';
    // One selected RMS/Peak curve per signal, with a filled area below it.
    g.fillStyle = t.fill[sig];
    g.beginPath();
    g.moveTo(first + 0.5, H);
    drawTraceFillPoints(g, first, last, top, px, k, H);
    g.lineTo(last + 0.5, H);
    g.closePath();
    g.fill();
    g.strokeStyle = t.line[sig];
    g.lineWidth = 1.5 * dpr;
    g.beginPath();
    for (let x = first; x <= last; x++) {
      let y = (top - px[x]) * k;
      if (y < -1) y = -1;
      else if (y > H + 1) y = H + 1;
      if (x === first) g.moveTo(x + 0.5, y); else g.lineTo(x + 0.5, y);
    }
    g.stroke();
  }

  function drawTraceFillPoints(g, first, last, top, px, k, H) {
    for (let x = first; x <= last; x++) {
      let y = (top - px[x]) * k;
      if (y < -1) y = -1;
      else if (y > H + 1) y = H + 1;
      g.lineTo(x + 0.5, y);
    }
  }

  function spectrumView(pane, ctx) {
    const c2d = pane.canvas.getContext('2d');
    const rings = { before: D.createRing(RING), after: D.createRing(RING) };
    let rate = 0;

    const newSpec = () => ({
      n: 0, rate: 0, fresh: true, have: false, last: 0, seen: -1, win: '', meter: '',
      pow: null, db: null, avg: null, pk: null, hold: null, curve: null, L: null, R: null, ch: null,
      map: null, mapW: 0, mapN: 0, mapRate: 0, mapFmin: 0, mapFhi: 0, px: null, hpx: null,
    });
    const st = { before: newSpec(), after: newSpec() };

    // Takes the newest block of one signal into its averages (nothing happens without new frames).
    function update(sig, now) {
      const p = ctx.params();
      const r = rings[sig];
      const s = st[sig];
      if (!r.total || !rate) { s.have = false; return; }
      const n = p.block;
      const h = (n >> 1) + 1;
      if (s.n !== n) {
        s.n = n;
        s.pow = new Float64Array(h);
        s.db = new Float32Array(h);
        s.avg = new Float64Array(h);
        s.pk = new Float32Array(h);
        s.hold = new Float32Array(h);
        s.curve = new Float32Array(h);
        s.L = new Float32Array(n);
        s.R = new Float32Array(n);
        s.ch = [s.L, s.R];
        s.map = null;
        s.fresh = true;
        s.have = false;
      }
      if (s.rate !== rate) { s.rate = rate; s.map = null; s.fresh = true; }
      if (s.win !== p.window || s.meter !== p.meter) { s.win = p.window; s.meter = p.meter; s.fresh = true; }
      if (!s.fresh && s.have && s.seen === r.total) {
        // Advance the decay during playback even if the audio source sent no
        // new frames; paused analyzers keep their last picture untouched.
        const dt = Math.min(0.5, Math.max(0, (now - s.last) / 1000));
        s.last = now;
        if (ctx.clock().playing && dt > 0) {
          const decay = Math.exp(-dt / p.avgTime);
          const fall = ((p.rangeHi - p.rangeLo) / p.avgTime) * dt;
          for (let k = 0; k < h; k++) {
            s.avg[k] *= decay;
            s.pk[k] = Math.max(-200, s.pk[k] - fall);
            s.hold[k] = Math.max(-200, s.hold[k] - fall);
          }
          refreshCurve(s, p);
        }
        return;
      }
      r.latest(n, s.L, s.R);
      D.power(s.ch, n, p.window, s.pow);
      const dt = Math.min(0.5, Math.max(0, (now - s.last) / 1000));
      s.last = now;
      updateSpectrumAverages(s, p, h, dt, FLOOR);
      refreshCurve(s, p);
      s.seen = r.total;
      s.have = true;
    }

    // The curve and the hold line on the display columns of a canvas W wide: into `out`'s px / hpx.
    function fillPx(s, out, W, fmin, fhi) {
      if (!out.map || out.mapW !== W || out.mapN !== s.n || out.mapRate !== s.rate || out.mapFmin !== fmin || out.mapFhi !== fhi) {
        out.map = D.buildMap(W, s.n, s.rate, fmin, fhi);
        out.mapW = W; out.mapN = s.n; out.mapRate = s.rate; out.mapFmin = fmin; out.mapFhi = fhi;
      }
      if (!out.px || out.px.length !== W) out.px = new Float32Array(W);
      D.applyMap(out.map, s.curve, out.px);
    }

    // `outs`: where each signal's display columns live (the signal's own state when live, scratch for a snapshot).
    function viewParams() {
      const p = ctx.params(), v = ctx.viewport();
      const lo = fminOf(p), hi = fhiOf(p), ratio = hi / lo, db = p.rangeHi - p.rangeLo;
      return {...p, freqLo: lo * Math.pow(ratio, v.x0), freqHi: lo * Math.pow(ratio, v.x1),
        rangeLo: p.rangeHi - db * v.y1, rangeHi: p.rangeHi - db * v.y0};
    }
    function paint(g, W, H, sigs, outs) {
      const p = viewParams();
      const t = ctx.theme();
      const dpr = ctx.dpr();
      g.clearRect(0, 0, W, H);
      drawSpectrumGrid(g, W, H, p, t, dpr);
      const fmin = fminOf(p);
      const fhi = fhiOf(p);
      for (const sig of sigs) {
        const s = st[sig];
        if (!s.have) continue;
        fillPx(s, outs[sig], W, fmin, fhi);
        drawTrace(g, sig, outs[sig], { W, H, p, t, dpr });
      }
      if (sigs.length > 1) drawLegend(g, sigs, t, dpr);
    }

    return {
      feed(sig, frames, n, r) {
        if (r !== rate) rate = r;
        rings[sig].push(frames, n);
      },
      draw(now) {
        const W = pane.canvas.width;
        const H = pane.canvas.height;
        if (!W || !H) return;
        const sigs = ctx.signals();
        for (const sig of sigs) update(sig, now);
        paint(c2d, W, H, sigs, st);
      },
      hover(x, y) {
        const w = pane.canvas.clientWidth;
        const h = pane.canvas.clientHeight;
        const sigs = ctx.signals();
        if (!w || !h || !rate || !sigs.length) return null;
        const p = viewParams();
        const f = fminOf(p) * Math.pow(fhiOf(p) / fminOf(p), x / w);
        const note = D.noteOf(f);
        const lines = [note ? `${D.fmtHz(f)} · ${note}` : D.fmtHz(f)];
        lines.push(`cursor ${D.fmtDb(p.rangeHi - (y / h) * (p.rangeHi - p.rangeLo))} dB`);
        for (const sig of sigs) {
          const s = st[sig];
          let v = Number.NaN;
          if (s.have && s.px) v = s.px[clamp(Math.floor((x / w) * s.px.length), 0, s.px.length - 1)];
          const level = Number.isNaN(v) ? '—' : `${D.fmtDb(v)} dB`;
          lines.push(`${SIG_LABEL[sig]} ${level}`);
        }
        return lines;
      },
      reset(hard = true) { if (hard) for (const sig of SIGS) { st[sig].fresh = true; st[sig].have = false; } },
      snapshot(signals, w, h) {
        const c = document.createElement('canvas');
        c.width = w;
        c.height = h;
        const now = performance.now();
        const outs = {};
        for (const sig of signals) {
          outs[sig] = {};
          if (!st[sig].have) update(sig, now);   // never computed (it was not the one drawn): take its block now
        }
        paint(c.getContext('2d'), w, h, signals, outs);
        return c;
      },
      destroy() { rings.before = rings.after = null; },
    };
  }

  Views.register('spectrum', {
    label: 'Spectrum',
    settings: ['block', 'window', 'avgTime', 'meter', 'freq', 'range'],
    create: spectrumView,
  });

  // ======================================================================================
  // Spectrogram
  // ======================================================================================
  // Store timestamped, full-band FFT bins in absolute dB. Frequency and level controls are
  // display transforms; changing them, the FFT settings or the page size never erases history.

  // Ensures the raster canvas and its backing buffers match the requested size, reallocating
  // only when the size actually changed. Returns the canvas's 2D context for putImageData.
  // Pure in its arguments (no spectrogramView closure state), so it lives at module scope
  // instead of being redefined on every pane's create().
  function ensureRasterCache(cache, canvas, W, H) {
    if (canvas.width !== W || canvas.height !== H) { canvas.width = W; canvas.height = H; }
    const g = canvas.getContext('2d');
    if (!cache.image || cache.image.width !== W || cache.image.height !== H) {
      cache.image = g.createImageData(W, H);
      cache.pixels = new Uint32Array(cache.image.data.buffer);
      cache.levels = new Float32Array(W * H);
      cache.row = new Float32Array(H);
    }
    return g;
  }

  // Release the raster portion which has fallen out of the retained FFT domain. Returns the
  // dirty range to repaint, or null when nothing has aged out yet.
  function evictOldColumns(levels, W, H, win, span, oldest, cacheOldest) {
    if (!(oldest > cacheOldest && oldest > win.start)) return null;
    const clearEnd = clamp(Math.floor((oldest - win.start) / span * W), 0, W);
    for (let r = 0; r < H; r++) levels.fill(0, r * W, r * W + clearEnd);
    return [0, clearEnd];
  }

  // How often this signal takes a fresh FFT, in frames: at least every 64, and tighter at
  // higher spectrogram detail settings (more overlap, a higher cap on columns per second).
  function detailHop(p, rate, detailRate, detailOverlap) {
    return Math.max(64, Math.round(rate / (detailRate[p.spectrogramDetail] || MAX_COL_RATE)),
      Math.round(p.block / (detailOverlap[p.spectrogramDetail] || 2)));
  }

  function resetSpectrogramForRateChange(d, ring, rate) {
    if (d.rate === rate) return;
    ring.clear();
    d.next = 0;
    d.lastTime = d.lastStamp = d.lastEndFrame = null;
    d.rate = rate;
  }

  // Timestamps describe packet delivery/playback position and can jitter by milliseconds. Once
  // continuity with the previous packet is established, sample counts define the interval
  // exactly: merely accepting the jitter while anchoring every column to it leaves black
  // stripes at zoom. `pkt` groups {p, rate, n, meta, replay} to stay under the parameter limit.
  // The packet's own timestamp: in replay, from meta.time (or extrapolated past the replay
  // page's start); live, the clock's own time (or meta.time when it is given and later).
  function resolvePacketStamp(d, ring, now, pkt) {
    const { p, rate, n, meta, replay } = pkt;
    if (!replay) return Math.max(n / rate, Number.isFinite(meta?.time) ? meta.time : now);
    if (d.replayStart === null) d.replayStart = Math.max(0, Math.ceil(now / p.history) - 1) * p.history;
    return Number.isFinite(meta?.time) ? Math.max(0, meta.time) : d.replayStart + (ring.total + n) / rate;
  }

  // Whether this packet picks up exactly where the last one ended: by sample count when both
  // carry an endFrame, else by how closely its timestamp lines up with the last one's end.
  function isContiguousPacket(d, endFrame, n, packetStart, duration) {
    if (endFrame !== null && d.lastEndFrame !== null) return endFrame - n === d.lastEndFrame;
    return d.lastStamp !== null && Math.abs(packetStart - d.lastStamp) < Math.max(.025, duration / 2);
  }

  // Timestamps describe packet delivery/playback position and can jitter by milliseconds. Once
  // continuity with the previous packet is established, sample counts define the interval
  // exactly: merely accepting the jitter while anchoring every column to it leaves black
  // stripes at zoom.
  function resolveColumnEndTime(d, contiguous, advance, rate, duration, stamp) {
    if (contiguous) return d.lastTime + duration;
    if (advance > 0 && advance <= rate * 160) return d.lastTime + advance / rate;
    return stamp;
  }

  // `pkt` groups {p, rate, n, meta, replay} to stay under the parameter limit.
  function resolvePacketTiming(d, ring, now, pkt) {
    const { rate, n, meta } = pkt;
    const stamp = resolvePacketStamp(d, ring, now, pkt);
    const duration = n / rate, packetStart = Math.max(0, stamp - duration);
    const endFrame = Number.isSafeInteger(meta?.endFrame) ? meta.endFrame : null;
    const contiguous = isContiguousPacket(d, endFrame, n, packetStart, duration);
    const advance = endFrame !== null && d.lastEndFrame !== null ? endFrame - d.lastEndFrame : 0;
    const endTime = resolveColumnEndTime(d, contiguous, advance, rate, duration, stamp);
    return { stamp, endFrame, contiguous, endTime };
  }

  // Aggregate time bins in encoded dB before applying the display range. Taking the maximum
  // keeps a brief transient visible when several captures share a screen pixel.
  function mergeColumnLevels(levels, row, H, W, x0, x1) {
    for (let r = 0; r < H; r++) {
      const value = row[r];
      if (!Number.isFinite(value)) continue; // no invented energy above Nyquist
      const base = (H - 1 - r) * W;
      for (let x = x0; x < x1; x++) if (value > levels[base + x]) levels[base + x] = value;
    }
  }

  function spectrogramView(pane, ctx) {
    const c2d = pane.canvas.getContext('2d');
    const rings = { before: D.createRing(RING), after: D.createRing(RING) };
    const data = Object.fromEntries(SIGS.map(sig => [sig, { columns: [], bytes: 0, version: 0, serial: 0, epoch: 0, next: 0, lastTime: null, lastStamp: null, lastEndFrame: null, replayStart: null, rate: 0 }]));
    // The bin arrays consume at most 24 MiB per signal, plus bounded column metadata and
    // screen-sized raster caches. High detail increases time samples, never canvas dimensions.
    const BYTE_BUDGET = 24 * 1024 * 1024, MAX_COLUMNS = 180 * 160, MAX_SECONDS = 160;
    const DB_MIN = -200, DB_STEP = 0.01;
    const DETAIL_RATE = { standard: 60, high: 120, ultra: 180 };
    const DETAIL_OVERLAP = { standard: 2, high: 4, ultra: 8 };
    const work = { n: 0, pow: null, L: null, R: null, ch: null };
    const raster = Object.fromEntries(SIGS.map(sig => [sig, { canvas: document.createElement('canvas'), key: '', maps: new Map() }]));
    let pageSpan = null, lastHistory = 0, lastLiveX = '', frozen = null, frozenX = '';
    let currentWindow = { start: 0, end: 1, live: true };
    const liveBtn = document.createElement('button');
    liveBtn.type = 'button';
    liveBtn.className = 'an-wave-live an-wave-live-solo';
    liveBtn.textContent = 'Live';
    liveBtn.title = 'Jump to the page being analyzed now';
    pane.el.append(liveBtn);
    liveBtn.addEventListener('click', () => {
      pageSpan = null; frozen = null; lastLiveX = '';
      ctx.setViewport({ x0: 0, x1: 1 });
      draw();
    });

    function now() {
      return Math.max(0, ctx.clock().time, ...SIGS.map(sig => data[sig].columns.at(-1)?.end || 0));
    }

    function windowOf() {
      const p = ctx.params(), v = ctx.viewport(), time = now();
      const oldest = Math.min(time, ...SIGS.map(sig => data[sig].columns[0]?.start ?? time));
      const domainEnd = Math.max(p.history, Math.ceil(time / p.history) * p.history);
      const domainSpan = Math.max(1 / 180, domainEnd - oldest);
      const xkey = `${v.x0},${v.x1}`;
      if (v.x1 > 0.999) {
        frozen = null;
        if (pageSpan === null || lastHistory !== p.history) pageSpan = p.history;
        else if (lastLiveX && lastLiveX !== xkey) pageSpan = Math.max(1 / 180, (v.x1 - v.x0) * domainSpan);
        lastLiveX = xkey;
        lastHistory = p.history;
        const start = Math.max(0, Math.ceil(time / pageSpan) - 1) * pageSpan;
        return { start, end: start + pageSpan, live: true };
      }
      lastLiveX = '';
      if (!frozen || frozenX !== xkey) {
        frozen = { start: oldest + v.x0 * domainSpan, end: oldest + v.x1 * domainSpan, live: false };
        frozenX = xkey;
      }
      return frozen;
    }

    function ensureWork(n) {
      if (work.n === n) return;
      work.n = n;
      work.pow = new Float64Array((n >> 1) + 1);
      work.L = new Float32Array(n); work.R = new Float32Array(n); work.ch = [work.L, work.R];
    }

    function capture(sig, end, startTime, endTime, p, rate) {
      const d = data[sig], block = p.block;
      ensureWork(block);
      rings[sig].block(end, block, work.L, work.R);
      D.power(work.ch, block, p.window, work.pow);
      const bins = new Uint16Array(work.pow.length);
      for (let k = 0; k < bins.length; k++) {
        bins[k] = clamp(Math.round((10 * Math.log10(work.pow[k] + FLOOR) - DB_MIN) / DB_STEP), 0, 65535);
      }
      d.columns.push({ id: ++d.serial, start: startTime, end: endTime, bins, block, rate });
      d.bytes += bins.byteLength;
      let trim = 0;
      while (trim < d.columns.length && (d.bytes > BYTE_BUDGET || d.columns.length - trim > MAX_COLUMNS
        || d.columns[trim].end < endTime - MAX_SECONDS)) d.bytes -= d.columns[trim++].bins.byteLength;
      if (trim) d.columns.splice(0, trim);
      d.version++;
    }

    function effectiveRange(p) {
      const fmin = fminOf(p), fhi = fhiOf(p), v = ctx.viewport(), ratio = fhi / fmin;
      return [fmin * Math.pow(ratio, 1 - v.y1), fmin * Math.pow(ratio, 1 - v.y0)];
    }

    // Maps a column's bins onto band rows for its FFT settings, reusing a bounded cache so
    // view and FFT changes never grow it without bound.
    function columnFreqMap(cache, col, H, lo, hi) {
      const mapKey = `${col.block}|${col.rate}|${H}|${lo}|${hi}`;
      let map = cache.maps.get(mapKey);
      if (!map) {
        if (cache.maps.size >= 12) cache.maps.clear();
        map = D.buildMap(H, col.block, col.rate, lo, hi);
        cache.maps.set(mapKey, map);
      }
      return map;
    }

    // bandDims groups {W, H, lo, hi} and dirtyRange the [dirtyX0, dirtyX1] pair, keeping this
    // under the 7-parameter limit without changing what each column paint actually touches.
    function paintColumns(d, cache, win, span, bandDims, rebuild, dirtyRange) {
      const { W, H, lo, hi } = bandDims;
      let [dirtyX0, dirtyX1] = dirtyRange;
      for (const col of d.columns) {
        if (!rebuild && col.id < cache.lastId) continue;
        if (col.end < win.start || col.start >= win.end) continue;
        const x0 = clamp(Math.floor((col.start - win.start) / span * W), 0, W - 1);
        const x1 = clamp(Math.max(x0 + 1, Math.ceil((col.end - win.start) / span * W)), 0, W);
        dirtyX0 = Math.min(dirtyX0, x0); dirtyX1 = Math.max(dirtyX1, x1);
        D.applyMap(columnFreqMap(cache, col, H, lo, hi), col.bins, cache.row);
        mergeColumnLevels(cache.levels, cache.row, H, W, x0, x1);
      }
      return [dirtyX0, dirtyX1];
    }

    function writeRasterPixels(cache, p, t, W, H, dirtyX0, dirtyX1) {
      const { pixels, levels } = cache;
      const scale = 255 / (p.rangeHi - p.rangeLo);
      for (let r = 0; r < H; r++) {
        const end = r * W + dirtyX1;
        for (let i = r * W + dirtyX0; i < end; i++) pixels[i] = t.lut[clamp(Math.round((DB_MIN + levels[i] * DB_STEP - p.rangeLo) * scale), 0, 255)];
      }
    }

    // Mapping is built for the actual visible frequency band, directly from the retained bins.
    // Zoom therefore reveals the original FFT resolution instead of stretching a saved bitmap.
    function paintBand(g2, sig, { W, y0, H, p, t, win, lo, hi }) {
      const d = data[sig], cache = raster[sig];
      const targetW = W, targetH = H;
      W = Math.min(W, 2048); H = Math.min(H, 1024);
      const key = [W, H, win.start, win.end, lo, hi, p.rangeLo, p.rangeHi, t.version, d.epoch].join('|');
      if (cache.key !== key || cache.version !== d.version) {
        const g = ensureRasterCache(cache, cache.canvas, W, H);
        const rebuild = cache.key !== key;
        let dirtyX0 = W, dirtyX1 = 0;
        if (rebuild) { cache.levels.fill(0); cache.pixels.fill(t.lut[0]); dirtyX0 = 0; dirtyX1 = W; }
        const span = win.end - win.start;
        const oldest = d.columns[0]?.start ?? win.start;
        if (!rebuild) {
          const evicted = evictOldColumns(cache.levels, W, H, win, span, oldest, cache.oldest);
          if (evicted) [dirtyX0, dirtyX1] = evicted;
        }
        [dirtyX0, dirtyX1] = paintColumns(d, cache, win, span, { W, H, lo, hi }, rebuild, [dirtyX0, dirtyX1]);
        writeRasterPixels(cache, p, t, W, H, dirtyX0, dirtyX1);
        if (dirtyX1 > dirtyX0) g.putImageData(cache.image, 0, 0, dirtyX0, 0, dirtyX1 - dirtyX0, H);
        cache.key = key; cache.version = d.version; cache.lastId = d.serial; cache.oldest = oldest;
      }
      g2.drawImage(cache.canvas, 0, y0, targetW, targetH);
    }

    function drawBandGrid(g2, { W, y0, h, p, t, dpr, name, lo, hi }) {
      const logR = Math.log(hi / lo), line = Math.max(1, Math.round(dpr));
      g2.font = `${10.5 * dpr}px ${t.font}`;
      g2.textBaseline = 'middle';
      let lastY = 1e9;
      for (const tk of D.freqTicks(lo, hi, p.freqLo)) {
        const y = y0 + Math.round(h - Math.log(tk.f / lo) / logR * h);
        g2.fillStyle = t.grid; g2.fillRect(0, clamp(y, y0, y0 + h - line), W, line);
        if (Math.abs(lastY - y) < 14 * dpr) continue;
        lastY = y;
        const ly = Math.min(y0 + h - 7 * dpr, Math.max(y0 + 7 * dpr, y)), w = g2.measureText(tk.label).width;
        g2.fillStyle = t.floor; g2.fillRect(2 * dpr, ly - 7 * dpr, w + 6 * dpr, 14 * dpr);
        g2.fillStyle = t.text; g2.fillText(tk.label, 5 * dpr, ly);
      }
      if (name) {
        g2.font = `600 ${11.5 * dpr}px ${t.font}`;
        const w = g2.measureText(name).width;
        g2.fillStyle = t.chip; g2.fillRect(40 * dpr, y0 + 5 * dpr, w + 36 * dpr, 19 * dpr);
        g2.fillStyle = t.line[name === SIG_LABEL.before ? 'before' : 'after'];
        g2.fillRect(47 * dpr, y0 + 14 * dpr, 14 * dpr, 2 * dpr);
        g2.fillText(name, 67 * dpr, y0 + 15 * dpr);
      }
    }

    function paintAll(g2, W, H, sigs) {
      if (!W || !H) return;
      const p = ctx.params(), t = ctx.theme(), dpr = ctx.dpr(), win = currentWindow = windowOf();
      const [lo, hi] = effectiveRange(p), n = Math.max(1, sigs.length), time = now();
      g2.clearRect(0, 0, W, H);
      sigs.forEach((sig, i) => {
        const y0 = Math.round(i * H / n), h = Math.round((i + 1) * H / n) - y0;
        paintBand(g2, sig, { W, y0, H: h, p, t, win, lo, hi });
        drawBandGrid(g2, { W, y0, h, p, t, dpr, name: sigs.length > 1 ? SIG_LABEL[sig] : '', lo, hi });
        if (win.live) {
          const x = (time - win.start) / (win.end - win.start) * W;
          g2.fillStyle = t.text; g2.fillRect(clamp(Math.round(x), 0, W - Math.max(1, dpr)), y0, Math.max(1, dpr), h);
        }
      });
      liveBtn.disabled = win.live;
      liveBtn.classList.toggle('is-current', win.live);
    }

    function draw() { paintAll(c2d, pane.canvas.width, pane.canvas.height, ctx.signals()); }

    // Captures every hop inside the incoming packet (not just its final slot, which would
    // leave most of the interval blank whenever audio packets arrive slower than the
    // display) by pushing into the ring piece by piece and draining whatever hops it has
    // crossed after each piece. `state` groups {d, ring, rate, p, endTime, total}.
    function captureHops(sig, frames, n, hop, state) {
      const { d, ring, rate, p, endTime, total } = state;
      let previous = total - n;
      for (let off = 0; off < n; off += SLICE) {
        ring.push(frames, Math.min(SLICE, n - off), off);
        while (d.next <= ring.total) {
          capture(sig, d.next, Math.max(0, endTime - (total - previous) / rate), Math.max(0, endTime - (total - d.next) / rate), p, rate);
          previous = d.next; d.next += hop;
        }
      }
      return previous;
    }

    return {
      feed(sig, frames, n, rate, meta) {
        if (!(n > 0 && rate > 0)) return;
        const replay = !!meta?.replay;
        if (!replay && !ctx.clock().playing) return;
        const p = ctx.params(), d = data[sig], ring = rings[sig];
        const hop = detailHop(p, rate, DETAIL_RATE, DETAIL_OVERLAP);
        resetSpectrogramForRateChange(d, ring, rate);
        const timing = resolvePacketTiming(d, ring, ctx.clock().time, { p, rate, n, meta, replay });
        // A genuine discontinuity starts a fresh FFT window; pre-gap samples must not leak
        // into a new transient or supply energy in the missing interval.
        if (!timing.contiguous) { ring.clear(); d.next = 0; }
        const total = ring.total + n;
        if (!timing.contiguous || d.next <= ring.total || d.next > total + hop) d.next = ring.total + Math.min(hop, n);
        const previous = captureHops(sig, frames, n, hop, { d, ring, rate, p, endTime: timing.endTime, total });
        // Hold the latest FFT over the packet's sub-hop tail. This covers the real audio
        // interval without running another FFT for every small transport packet.
        if (previous < total && d.columns.length) { d.columns.at(-1).end = timing.endTime; d.version++; }
        d.lastTime = timing.endTime; d.lastStamp = timing.stamp; d.lastEndFrame = timing.endFrame;
      },
      draw,
      hover(x, y) {
        const W = pane.canvas.clientWidth, H = pane.canvas.clientHeight, sigs = ctx.signals();
        if (!W || !H || !sigs.length) return null;
        const p = ctx.params(), [lo, hi] = effectiveRange(p), n = sigs.length;
        const i = clamp(Math.floor(y / H * n), 0, n - 1), sig = sigs[i];
        const f = lo * Math.pow(hi / lo, clamp(1 - (y - i * H / n) / (H / n), 0, 1));
        const win = currentWindow, time = win.start + x / W * (win.end - win.start), ago = Math.max(0, now() - time);
        const timeLabel = ago < 0.05 ? 'now' : `${MINUS}${ago.toFixed(1)} s`;
        let text = `${timeLabel} · ${D.fmtHz(f)}`;
        const col = data[sig].columns.findLast(c => c.start <= time + 1e-7 && c.end >= time - 1e-7);
        if (col && f <= col.rate / 2) {
          const k = clamp(Math.round(f * col.block / col.rate), 0, col.bins.length - 1), db = DB_MIN + col.bins[k] * DB_STEP;
          text += db <= p.rangeLo ? ` · ${D.fmtDb(p.rangeLo)} dB (floor)` : ` · ${D.fmtDb(db)} dB`;
        } else text += time > now() + 1e-7 ? ' · no data yet' : ` · ${D.fmtDb(p.rangeLo)} dB (floor)`;
        return n > 1 ? [SIG_LABEL[sig], text] : [text];
      },
      reset(hard = true) {
        if (!hard) { for (const sig of SIGS) { rings[sig].clear(); data[sig].next = 0; data[sig].lastTime = data[sig].lastStamp = data[sig].lastEndFrame = null; } return; }
        for (const sig of SIGS) {
          rings[sig].clear(); Object.assign(data[sig], { columns: [], bytes: 0, next: 0, lastTime: null, lastStamp: null, lastEndFrame: null, replayStart: null }); data[sig].version++; data[sig].epoch++;
        }
        pageSpan = null; frozen = null; lastLiveX = '';
      },
      snapshot(signals, w, h) {
        const canvas = document.createElement('canvas'); canvas.width = w; canvas.height = h;
        paintAll(canvas.getContext('2d'), w, h, signals); return canvas;
      },
      destroy() {
        for (const sig of SIGS) { data[sig].columns = []; raster[sig].maps.clear(); raster[sig].canvas.width = raster[sig].canvas.height = 0; rings[sig] = null; }
        liveBtn.remove();
      },
    };
  }

  Views.register('spectrogram', {
    label: 'Spectrogram',
    settings: ['block', 'window', 'freq', 'range', 'history'],
    create: spectrogramView,
  });

  // ======================================================================================
  // The section
  // ======================================================================================

  let params = (() => {
    try { return D.normalize(JSON.parse(localStorage.getItem(KEY) || '{}')); } catch { return D.normalize({}); }
  })();
  const VIEW_SETTING_KEYS = ['block', 'window', 'avgTime', 'meter', 'freqLo', 'freqHi', 'rangeLo', 'rangeHi', 'history', 'fps'];
  const VIEW_SETTINGS_KEY = 'pa-analyzer-view-settings';
  const viewSettings = (() => {
    try { const value = JSON.parse(localStorage.getItem(VIEW_SETTINGS_KEY) || '{}'); return value && typeof value === 'object' && !Array.isArray(value) ? value : {}; }
    catch { return {}; }
  })();
  const copyViewSettings = (p) => Object.fromEntries(VIEW_SETTING_KEYS.map((key) => [key, p[key]]));
  if (viewSettings[params.view]) params = D.normalize(viewSettings[params.view], params);
  else {
    if (params.view === 'waveform') params = D.normalize({ fps: 60 }, params);
    viewSettings[params.view] = copyViewSettings(params);
  }
  const saveParams = () => { try { localStorage.setItem(KEY, JSON.stringify(params)); localStorage.setItem(VIEW_SETTINGS_KEY, JSON.stringify(viewSettings)); } catch { /* storage unavailable */ } };

  let shown = false;
  let rootEl = null;
  let els = null;
  let panes = [];
  let paneState = { view: '', split: null };
  let meterKey = '';
  let meters = [];                  // [{sig, el, canvas, c2d, val, clips}]
  let theme = null;
  let themeVersion = 0;
  let dpr = window.devicePixelRatio || 1;
  let manualFreeze = false;
  let autoFrozen = false;
  let everFed = false;
  let lastFlags = 1;
  let lastRate = 0;
  let lastRun = '';                 // the run key of the frames being shown (audio-bus: a new run = a new source)
  let pageSame = false;             // the page's Before and After are the same samples (no plugin between them)
  let lastSource = '';
  let raf = 0;
  let lastDraw = 0;
  let dirty = true;
  let clockSeconds = 0;
  let clockAt = 0;
  let clockWasPlaying = false;
  let watchTimer = 0;
  let hover = null;                 // {pane, x, y} css px in the pane
  let ro = null;
  let timeline = null;   // the strip on top (js/analyzer-timeline.js)
  let knobs = [];        // [{key, k}]: the Freq and Range knobs of the settings window
  // The settings window's state: open, and its place (x, y relative to the section; null = the default).
  let setwin = (() => {
    try {
      const s = JSON.parse(localStorage.getItem(SETWIN_KEY) || 'null');
      if (s && typeof s === 'object') return { open: !!s.open, x: Number.isFinite(s.x) ? s.x : null, y: Number.isFinite(s.y) ? s.y : null };
    } catch { /* nothing stored, or not readable */ }
    return { open: false, x: null, y: null };
  })();
  let setDrag = null;    // {id, dx, dy} while the header is dragged
  let themeObs = null;
  let mq = null;
  let unStatus = null;
  const hist = { before: D.createRing(HIST_RING), after: D.createRing(HIST_RING) };
  const tmp = { l: new Float32Array(HIST_RING), r: new Float32Array(HIST_RING), il: new Float32Array(HIST_RING * 2) };
  // The Peak meter's true peak, one stream per signal and channel (see analyzer-dsp.js truePeakStream).
  const tpOf = {
    before: [D.truePeakStream(), D.truePeakStream()],
    after: [D.truePeakStream(), D.truePeakStream()],
  };
  const resetTruePeak = () => { for (const sig of SIGS) for (const t of tpOf[sig]) t.reset(); };

  function transportPlaying() {
    const status = bus.status();
    // Instruments have no transport to pause. Keep their time window moving
    // while the instrument is the active source, even between notes.
    if (status.source === 'instrument') return true;
    try {
      const pg = V.playground;
      if (pg && typeof pg.playing === 'function') {
        // Some sites play through Web Audio without a detectable media
        // element. In that case there is no transport state to consult.
        if (status.source === 'browser' && typeof pg.canPlay === 'function' && !pg.canPlay()) return !!status.playing;
        return !!pg.playing();
      }
    } catch { /* fall back to the audio bus */ }
    return !!status.playing;
  }
  function analyzerClock(now = performance.now()) {
    if (clockAt && clockWasPlaying) clockSeconds += Math.max(0, now - clockAt) / 1000;
    clockAt = now;
    clockWasPlaying = !manualFreeze && transportPlaying();
    return { time: clockSeconds, playing: clockWasPlaying };
  }
  const hasBefore = () => (lastFlags & 1) !== 0;
  const hasAfter = () => !(lastFlags & 4) || !!(lastFlags & 8);
  const registeredViews = () => {
    const have = Views.list().map((e) => e.name);
    return [...VIEW_ORDER.filter((n) => have.includes(n)), ...have.filter((n) => !VIEW_ORDER.includes(n))];
  };
  // The view in use: the stored one when it is registered, else the first that is (Spectrum).
  const activeView = () => (Views.get(params.view) ? params.view : (registeredViews()[0] || 'spectrum'));
  const wantSplit = () => params.layout === 'split' && params.signal === 'both' && hasBefore() && hasAfter();
  const drawnSignals = () => {
    if (params.signal === 'before') return hasBefore() ? SIG_BEFORE : SIG_NONE;
    if (params.signal === 'after') return hasAfter() ? SIG_AFTER : SIG_NONE;
    if (hasBefore()) return hasAfter() ? SIG_BOTH : SIG_BEFORE;
    return hasAfter() ? SIG_AFTER : SIG_NONE;
  };

  // ---------- colours ----------

  function readTheme() {
    const probe = (cls, prop) => {
      const el = els.probes.querySelector(cls);
      return D.rgbaOf(D.colorOf(getComputedStyle(el)[prop], 'rgba(128, 128, 128, 1)'));
    };
    const before = D.rgbaOf(D.colorOf(params.colorBefore, D.DEFAULTS.colorBefore));
    const after = D.rgbaOf(D.colorOf(params.colorAfter, D.DEFAULTS.colorAfter));
    const bg = probe('.an-probe-bg', 'color');
    const danger = probe('.an-probe-danger', 'color');
    const ok = probe('.an-probe-ok', 'color');
    const warn = probe('.an-probe-warn', 'color');
    const gridEl = getComputedStyle(els.probes.querySelector('.an-probe-grid'));
    const cs = getComputedStyle(els.root);
    const ramp = ['--an-c0', '--an-c1', '--an-c2', '--an-c3', '--an-c4'];
    const fb = ['rgba(242, 244, 243, 1)', 'rgba(223, 230, 245, 1)', 'rgba(138, 123, 216, 1)', 'rgba(224, 112, 43, 1)', 'rgba(58, 21, 0, 1)'];
    const palettes = {
      fire: ['#100012', '#3b0b56', '#a92749', '#ff8b29', '#fff4aa'],
      ice: ['#06101b', '#06365a', '#127a9c', '#5edbd4', '#f1ffff'],
      gray: ['#000000', '#404040', '#808080', '#c0c0c0', '#ffffff'],
    };
    const stops = params.spectrogramPalette === 'theme'
      ? ramp.map((n, i) => D.rgbaOf(D.colorOf(cs.getPropertyValue(n).trim(), fb[i])))
      : palettes[params.spectrogramPalette].map(c => D.rgbaOf(D.colorOf(c, c)));
    theme = {
      version: ++themeVersion,
      font: gridEl.fontFamily || 'sans-serif',
      line: { before: D.rgba(before, 1), after: D.rgba(after, 1) },
      fill: { before: D.rgba(before, 0.18), after: D.rgba(after, 0.18) },
      hold: { before: D.rgba(before, 0.55), after: D.rgba(after, 0.55) },
      solid: { before, after },
      grid: D.colorOf(gridEl.outlineColor, 'rgba(128, 128, 128, 0.25)'),
      text: D.colorOf(gridEl.columnRuleColor, 'rgba(128, 128, 128, 1)'),
      floor: D.rgba(stops[0], 0.62),
      floor0: D.rgba(stops[0], 1),
      chip: D.rgba(bg, 0.72),
      bg: D.rgba(bg, 1),
      danger: D.rgba(danger, 1),
      ok: D.rgba(ok, 1),
      warn: D.rgba(warn, 1),
      lut: D.buildLut(stops),
    };
    return theme;
  }
  const getTheme = () => theme || readTheme();

  // ---------- the DOM ----------

  const CHEV = '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M4 6.2l4 4 4-4"/></svg>';
  const CAM = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M2.4 5.6c0-.6.4-1 1-1h1.9l1-1.6h3.4l1 1.6h1.9c.6 0 1 .4 1 1v6.4c0 .6-.4 1-1 1H3.4c-.6 0-1-.4-1-1z"/><circle cx="8" cy="8.6" r="2.3"/></svg>';
  const PLAY = '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path fill="currentColor" d="M5 2.9v10.2a.6.6 0 0 0 .92.5l8-5.1a.6.6 0 0 0 0-1l-8-5.1A.6.6 0 0 0 5 2.9z"/></svg>';
  const GEAR = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="2.1"/><path d="M8 1.8v1.6M8 12.6v1.6M1.8 8h1.6M12.6 8h1.6M3.6 3.6l1.15 1.15M11.25 11.25l1.15 1.15M3.6 12.4l1.15-1.15M11.25 4.75l1.15-1.15"/></svg>';
  const PAUSE = '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><rect fill="currentColor" x="3.6" y="2.8" width="3" height="10.4" rx="1"/><rect fill="currentColor" x="9.4" y="2.8" width="3" height="10.4" rx="1"/></svg>';
  const ZOOM_IN = '<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><circle cx="6.8" cy="6.8" r="4.3"/><path d="M9.9 9.9L14 14"/><path d="M6.8 4.8v4M4.8 6.8h4"/></svg>';
  const ZOOM_OUT = '<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><circle cx="6.8" cy="6.8" r="4.3"/><path d="M9.9 9.9L14 14"/><path d="M4.8 6.8h4"/></svg>';
  const ZOOM_RESET = '<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M13.3 8A5.3 5.3 0 1 1 11.7 4.1"/><path d="M13.3 2.6v3.6h-3.6"/></svg>';
  const PALETTE_ICON = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M8 1.6A6.4 6.4 0 1 0 8 14.4c.9 0 1.6-.72 1.6-1.6 0-.4-.15-.8-.4-1.1-.24-.3-.4-.64-.4-1 0-.9.72-1.6 1.6-1.6H12A2.4 2.4 0 0 0 14.4 7 6.4 6.4 0 0 0 8 1.6Z"/><circle cx="5" cy="6.2" r=".8" fill="currentColor" stroke="none"/><circle cx="8" cy="4.6" r=".8" fill="currentColor" stroke="none"/><circle cx="11" cy="6.2" r=".8" fill="currentColor" stroke="none"/><circle cx="5.3" cy="9.6" r=".8" fill="currentColor" stroke="none"/></svg>';
  const HELP_ICON = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="6.3"/><path d="M6.1 6.3a2 2 0 1 1 2.75 1.85c-.6.28-.95.72-.95 1.35v.2"/><circle cx="8" cy="11.3" r=".15" fill="currentColor" stroke="currentColor"/></svg>';

  const segHtml = (key, label, items) => {
    const buttons = items.map(([val, text]) =>
      `<button type="button" data-val="${val}" aria-pressed="false">${text}</button>`).join('');
    return `
    <div class="segmented an-seg" role="group" aria-label="${label}" data-seg="${key}">${buttons}</div>`;
  };

  function shellHtml() {
    const colorRows = ['Before', 'After'].map(label => {
      const swatches = D.PALETTE.map(hex => `<button type="button" data-val="${hex}" aria-pressed="false" style="--sw:${hex}" title="${hex}"></button>`).join('');
      return `<div class="an-colorrow"><span class="an-color-sub">${label}</span><div class="an-seg an-swatchseg" role="group" aria-label="${label} signal color" data-seg="color${label}">${swatches}</div></div>`;
    }).join('');
    return `
      <div class="an" id="an-root">
        <div class="an-timeline"></div>
        <div class="an-bar" role="toolbar" aria-label="Analyzer controls">
          <div class="an-seg-view" data-views></div>
          <div class="an-field"><span class="an-label">Signal</span>${segHtml('signal', 'Signal', [['before', 'Before'], ['after', 'After'], ['both', 'Both']])}</div>
          <div class="an-field"><span class="an-label">Layout</span>${segHtml('layout', 'Layout', [['overlay', 'One window'], ['split', 'Split']])}</div>
          <span class="an-spacer"></span>
          <div class="an-cap">
            <button type="button" class="an-btn an-colorsbtn" data-act="colors" aria-haspopup="menu" aria-expanded="false"
              title="Set the Before and After signal colors">${PALETTE_ICON}<span>Colors</span>${CHEV}</button>
            <div class="an-colormenu" role="menu" aria-label="Signal colors" hidden>
              ${colorRows}
            </div>
          </div>
          <button type="button" class="an-btn" data-act="freeze" aria-pressed="false" title="Hold the picture as it is (Space still plays and pauses the Playground's sound)">Freeze</button>
          <button type="button" class="an-btn" data-act="reset" title="Clear the averages, the history, the hold lines and the meters' maxima">Reset</button>
          <div class="an-cap">
            <button type="button" class="an-btn an-capbtn" data-act="capture" aria-haspopup="menu" aria-expanded="false"
              title="Save a picture of what is shown">${CAM}<span>Capture</span>${CHEV}</button>
            <div class="an-capmenu" role="menu" aria-label="Capture and save" hidden>
              <button type="button" role="menuitem" data-act="capture-before">Before</button>
              <button type="button" role="menuitem" data-act="capture-after">After</button>
              <button type="button" role="menuitem" data-act="capture-both">Both</button>
            </div>
          </div>
          <div class="an-cap">
            <button type="button" class="an-btn an-helpbtn" data-act="help" aria-haspopup="menu" aria-expanded="false"
              title="Mouse and keyboard shortcuts">${HELP_ICON}</button>
            <div class="an-helpmenu" role="menu" aria-label="Mouse and keyboard shortcuts" hidden>
              <div class="an-helprow"><b>Scroll</b><span>Pan vertically</span></div>
              <div class="an-helprow"><b>Shift + Scroll</b><span>Pan horizontally</span></div>
              <div class="an-helprow"><b>Ctrl/Cmd + Scroll</b><span>Zoom horizontally</span></div>
              <div class="an-helprow"><b>Alt + Scroll</b><span>Zoom vertically</span></div>
              <div class="an-helprow"><b>Ctrl/Cmd + “+” / “−” / “0”</b><span>Zoom in / out / reset</span></div>
              <div class="an-helprow"><b>Left-drag</b><span>Zoom to a selection</span></div>
              <div class="an-helprow"><b>Right-drag</b><span>Pan</span></div>
              <div class="an-helprow"><b>Double right-click</b><span>Reset zoom</span></div>
              <div class="an-helprow"><b>Drag a scrollbar's middle</b><span>Pan</span></div>
              <div class="an-helprow"><b>Drag a scrollbar's edge</b><span>Resize that side</span></div>
              <div class="an-helprow"><b>Drag a scrollbar's bare track</b><span>Zoom, equally on both sides</span></div>
            </div>
          </div>
        </div>
        <div class="an-source">
          <span class="an-dot" aria-hidden="true"></span>
          <span class="an-source-text"></span>
          <span class="an-source-note"></span>
          <span class="an-spacer"></span>
          <button type="button" class="an-btn an-transport" data-act="transport"></button>
        </div>
        <div class="an-main">
          <div class="an-vwrap"><div class="an-views"></div></div>
          <div class="an-meters" role="group" aria-label="Level meters"></div>
        </div>
        <div class="an-setwin" id="an-setwin" role="dialog" aria-modal="false" aria-labelledby="an-setwin-title" hidden>
          <div class="an-setwin-head">
            <span class="an-setwin-title" id="an-setwin-title">Analyzer settings</span>
            <span class="an-setwin-view"></span>
            <span class="an-spacer"></span>
            <button type="button" class="an-setwin-x" data-act="settings-close" aria-label="Close the settings" title="Close">&times;</button>
          </div>
          <div class="an-settings" role="group" aria-label="Analyzer settings"></div>
        </div>
        <div class="an-probes" aria-hidden="true">
          <i class="an-probe-bg"></i>
          <i class="an-probe-danger"></i><i class="an-probe-ok"></i><i class="an-probe-warn"></i><i class="an-probe-grid"></i>
        </div>
      </div>`;
  }

  // ---------- settings row ----------

  const field = (id, label, control) => `<div class="an-field"><label class="an-label" for="${id}">${label}</label>${control}</div>`;
  const selectHtml = (key, label, options, value) => {
    const optionHtml = options.map(([v, text]) =>
      `<option value="${v}"${String(v) === String(value) ? ' selected' : ''}>${text}</option>`).join('');
    return `
    <select class="an-sel" id="an-set-${key}" data-key="${key}" aria-label="${label}">${optionHtml}</select>`;
  };
  // The view's fields, and its Freq and Range knobs in one row (a knob is mounted into its placeholder).
  function settingsFieldParts(want, p, avgOpts) {
    const parts = [];
    if (want.has('block')) parts.push(field('an-set-block', 'Block', selectHtml('block', 'Block size (samples)', D.BLOCKS.map((b) => [b, b]), p.block)));
    if (want.has('window')) parts.push(field('an-set-window', 'Window', selectHtml('window', 'Window function', D.WINDOWS, p.window)));
    if (want.has('avgTime')) parts.push(field('an-set-avgTime', 'Avg', selectHtml('avgTime', 'Averaging time', avgOpts.map((a) => [a, `${a} s`]), p.avgTime)));
    if (want.has('meter')) parts.push(`<div class="an-field"><span class="an-label">Meter</span>${segHtml('meter', 'Meter: RMS or peak', [['rms', 'RMS'], ['peak', 'Peak']])}</div>`);
    parts.push(field('an-set-fps', 'Refresh', selectHtml('fps', 'Refresh rate', D.FPS.map((f) => [f, `${f} fps`]), p.fps)));
    return parts;
  }

  // One knob group per selected capability (Freq, Range): '' when the view uses neither.
  function settingsKnobGroupsHtml(want) {
    const groups = [];
    if (want.has('freq')) groups.push(['Freq · Hz', ['freqLo', 'freqHi']]);
    if (want.has('range')) groups.push(['Range · dB', ['rangeLo', 'rangeHi']]);
    if (!groups.length) return '';
    const groupHtml = groups.map(([cap, keys]) => {
      const knobHtml = keys.map((key) => `<span data-knob="${key}"></span>`).join('');
      return `
      <div class="an-knobgrp" role="group" aria-label="${cap}"><span class="an-label">${cap}</span><div class="an-knobs">${knobHtml}</div></div>`;
    }).join('');
    return `<div class="an-knobrow">${groupHtml}</div>`;
  }

  function settingsSpectrogramParts(view, p) {
    if (view !== 'spectrogram') return [];
    return [
      field('an-set-spectrogramPalette', 'Colors', selectHtml('spectrogramPalette', 'Spectrogram colors', [['theme','Theme'],['fire','Fire'],['ice','Ice'],['gray','Grayscale']], p.spectrogramPalette)),
      field('an-set-spectrogramDetail', 'Detail', selectHtml('spectrogramDetail', 'How many real pixels it keeps to zoom into (higher uses more memory and CPU)', [['standard','Standard'],['high','High'],['ultra','Ultra']], p.spectrogramDetail)),
    ];
  }

  function mountSettingsKnobs(container, p) {
    for (const def of KNOBS) {
      const holder = container.querySelector(`[data-knob="${def.key}"]`);
      if (!holder) continue;
      const k = K.create({
        label: def.label, ariaLabel: def.aria, values: def.steps, value: p[def.key],
        min: D.LIMITS[def.key][0], max: D.LIMITS[def.key][1], format: def.fmt, reset: D.DEFAULTS[def.key],
        // setParam keeps the Lo / Hi gap; syncControls shows the value that was kept.
        onChange: (val) => setParam({ [def.key]: val }),
      });
      holder.replaceWith(k.el);
      knobs.push({ key: def.key, k });
    }
  }

  function renderSettings() {
    destroyKnobs();
    const v = Views.get(activeView());
    const want = new Set((v?.settings) || []);
    if (want.has('freqLo') || want.has('freqHi')) want.add('freq');
    els.setwinView.textContent = v ? `· ${v.label}` : '';
    const avgOpts = D.AVG_TIMES.includes(params.avgTime) ? D.AVG_TIMES : [...D.AVG_TIMES, params.avgTime].sort((a, b) => a - b);
    const parts = settingsFieldParts(want, params, avgOpts);
    parts.push(settingsKnobGroupsHtml(want), ...settingsSpectrogramParts(activeView(), params));
    if (want.has('history')) parts.push(field('an-set-history', 'History', selectHtml('history', 'History (seconds)', (activeView() === 'spectrogram' ? [1, 2, 5, 10, 20] : D.HISTORIES).map((h) => [h, `${h} s`]), params.history)));
    els.settings.innerHTML = parts.join('');
    mountSettingsKnobs(els.settings, params);
    syncControls();
  }

  function destroyKnobs() {
    for (const { k } of knobs) k.destroy();
    knobs = [];
  }

  // The controls show the (normalized) parameters.
  function syncControls() {
    const view = activeView();
    syncSegmentButtons(els, params);
    for (const b of els.viewSeg.querySelectorAll('button')) {
      const on = b.dataset.val === view;
      b.setAttribute('aria-pressed', String(on));
      b.classList.toggle('active', on);
    }
    for (const c of els.settings.querySelectorAll('[data-key]')) {
      const val = String(params[c.dataset.key]);
      if (c.value !== val && document.activeElement !== c) c.value = val;
    }
    for (const { key, k } of knobs) k.set(params[key]);
    const split = els.root.querySelector('[data-seg="layout"]');
    const can = params.signal === 'both' && hasBefore() && hasAfter();
    for (const b of split.querySelectorAll('button')) {
      b.disabled = !can && b.dataset.val === 'split';
      if (b.disabled) b.title = hasBefore() ? 'Split needs Signal = Both' : 'An instrument has no input: there is nothing to put beside the output';
      else b.title = '';
    }
    els.freeze.setAttribute('aria-pressed', String(manualFreeze));
    els.freeze.classList.toggle('is-on', manualFreeze);
  }

  function syncSegmentButtons(els, params) {
    for (const seg of els.root.querySelectorAll('[data-seg]')) {
      const key = seg.dataset.seg;
      for (const b of seg.querySelectorAll('button')) {
        const on = b.dataset.val === params[key];
        b.setAttribute('aria-pressed', String(on));
        b.classList.toggle('active', on);
      }
    }
  }

  function renderViewSwitch() {
    const names = registeredViews();
    els.viewSeg.innerHTML = `<div class="segmented an-seg" role="group" aria-label="View" data-seg="view">${names.map((n) => {
      const def = Views.get(n);
      return `<button type="button" data-val="${n}" aria-pressed="false">${esc((def?.label) || n)}</button>`;
    }).join('')}</div>`;
  }

  // ---------- the settings window: a floating panel over the section ----------
  // Not modal (the views stay live behind it) and not closed by outside clicks: a tool window.

  // Where the panel sits when nothing is stored yet: the views' top right corner, a little in.
  function defaultSetwin() {
    const root = els.root;
    const rr = root.getBoundingClientRect();
    const vr = els.views.getBoundingClientRect();
    return {
      x: vr.right - rr.left + root.scrollLeft - els.setwin.offsetWidth - SETWIN_EDGE,
      y: vr.top - rr.top + root.scrollTop + SETWIN_EDGE,
    };
  }

  // Kept inside the section's box, as the section is scrolled and sized right now.
  function clampSetwin(x, y) {
    const root = els.root;
    const minX = root.scrollLeft;
    const minY = root.scrollTop;
    const maxX = Math.max(minX, root.scrollLeft + root.clientWidth - els.setwin.offsetWidth);
    const maxY = Math.max(minY, root.scrollTop + root.clientHeight - els.setwin.offsetHeight);
    return { x: clamp(x, minX, maxX), y: clamp(y, minY, maxY) };
  }

  function placeSetwin() {
    const at = setwin.x === null ? defaultSetwin() : setwin;
    const c = clampSetwin(at.x, at.y);
    els.setwin.style.left = `${c.x}px`;
    els.setwin.style.top = `${c.y}px`;
  }

  // Shows or hides the panel, and the Settings button that says so. Focus inside a panel that
  // closes goes back to the button.
  function showSetwin(open) {
    const inside = els.setwin.contains(document.activeElement);
    setwin.open = open;
    els.setwin.hidden = !open;
    const btn = els.views.querySelector('[data-pane-action="settings"]');
    if (btn) {
      btn.setAttribute('aria-pressed', String(open));
      btn.setAttribute('aria-expanded', String(open));
    }
    if (open) placeSetwin();
    else if (inside && btn) btn.focus();
  }

  function setSettingsOpen(open) {
    showSetwin(open);
    try { localStorage.setItem(SETWIN_KEY, JSON.stringify(setwin)); } catch { /* storage unavailable */ }
  }

  // The header drags the panel (a button in it keeps its own click).
  function onSetwinDown(e) {
    if (e.button !== 0 || e.target.closest('button')) return;
    const r = els.setwin.getBoundingClientRect();
    setDrag = { id: e.pointerId, dx: e.clientX - r.left, dy: e.clientY - r.top };
    try { els.setwinHead.setPointerCapture(e.pointerId); } catch { /* released already */ }
    e.preventDefault();
  }

  function onSetwinMove(e) {
    if (!setDrag || setDrag.id !== e.pointerId) return;
    const root = els.root;
    const rr = root.getBoundingClientRect();
    const c = clampSetwin(e.clientX - rr.left - setDrag.dx + root.scrollLeft, e.clientY - rr.top - setDrag.dy + root.scrollTop);
    setwin.x = c.x;
    setwin.y = c.y;
    placeSetwin();
  }

  function onSetwinUp(e) {
    if (!setDrag || setDrag.id !== e.pointerId) return;
    setDrag = null;
    try { localStorage.setItem(SETWIN_KEY, JSON.stringify(setwin)); } catch { /* storage unavailable */ }
  }

  // A window resize keeps the panel inside the section.
  function onResize() {
    if (setwin.open && els) placeSetwin();
  }

  function setParam(partial) {
    const prev = params;
    if (partial.view && partial.view !== prev.view) {
      viewSettings[prev.view] = copyViewSettings(prev);
      const initial = initialViewSettings(partial, D, copyViewSettings);
      params = D.normalize({ ...initial, ...viewSettings[partial.view], ...partial }, prev);
    } else params = D.normalize(partial, prev);
    if (params.view === 'spectrogram' && params.history > 20) params = D.normalize({history: 20}, params);
    viewSettings[params.view] = copyViewSettings(params);
    saveParams();
    if (prev.view === params.view) syncControls();
    else renderSettings();
    // The meter rows follow the signal shown; their state stays. A new meter (RMS or Peak) measures
    // something else, so its maxima and lights start again.
    if (prev.signal !== params.signal) meterKey = '';
    if (prev.meter !== params.meter) { meterKey = ''; resetMeters(); resetTruePeak(); }
    if (prev.colorBefore !== params.colorBefore || prev.colorAfter !== params.colorAfter || prev.spectrogramPalette !== params.spectrogramPalette) theme = null;
    dirty = true;
    renderSource();
    kick();
  }

  function initialViewSettings(partial, D, copyViewSettings) {
      let initial;
      if (partial.view === 'spectrogram') initial = { ...copyViewSettings(D.DEFAULTS), freqLo: 0, freqHi: 30000 };
      else initial = partial.view === 'waveform' ? { ...copyViewSettings(D.DEFAULTS), fps: 60 } : copyViewSettings(D.DEFAULTS);
      return initial;
  }

  // ---------- panes (the views' homes) ----------

  function destroyPanes() {
    for (const p of panes) {
      try { if (p.view) p.view.destroy(); } catch (e) { console.error('[analyzer] view destroy failed:', e); }
      // Pane listeners close over p; do not keep the view's buffers alive with it.
      p.view = null;
      p.canvas.width = p.canvas.height = 0;
    }
    panes = [];
    hover = null;
  }

  const paneSignals = (id) => {
    if (id === 'before') return SIG_BEFORE;
    return id === 'after' ? SIG_AFTER : drawnSignals();
  };

  function makeCtx(p) {
    return {
      dsp: D,
      clock: analyzerClock,
      viewport: () => p.viewport,
      // Also refreshes the crystal scrollbars' own thumbs: they otherwise only move from their
      // own drag/wheel handlers, not from a view setting the viewport programmatically (the
      // Waveform's Live button, a reset).
      setViewport: (patch) => { Object.assign(p.viewport, patch); if (p.refreshViewport) { p.refreshViewport(); } dirty = true; kick(); },
      params: () => params,
      setParam,
      color: (sig) => getTheme().line[sig] || getTheme().line.after,
      signals: () => paneSignals(p.id),
      dpr: () => dpr,
      hasBefore,
      theme: getTheme,
    };
  }

  // Feeds a new view the last stretch of both signals, so it starts with something to show.
  function replay(view) {
    if (!lastRate) return;
    const replayEnd = analyzerClock().time;
    for (const sig of SIGS) {
      const r = hist[sig];
      const n = Math.min(r.total, HIST_RING);
      if (!n || (sig === 'before' && !hasBefore()) || (sig === 'after' && !hasAfter())) continue;
      r.latest(n, tmp.l, tmp.r);
      for (let i = 0, k = 0; i < n; i++, k += 2) { tmp.il[k] = tmp.l[i]; tmp.il[k + 1] = tmp.r[i]; }
      for (let off = 0; off < n; off += 4096) {
        const m = Math.min(4096, n - off);
        try { view.feed(sig, tmp.il.subarray(off * 2, (off + m) * 2), m, lastRate, { replay: true, time: Math.max(0, replayEnd - (n - off - m) / lastRate) }); } catch (e) { console.error('[analyzer] replay failed:', e); }
      }
    }
  }

  // View coordinates are fractions of the full data domain, not a CSS-scaled bitmap.
  function wireViewport(p) {
    const v = p.viewport, box = p.el.querySelector('.an-zoom-box');
    const proportional = p.el.dataset.view === 'imager';
    // Waveform's retained domain has up to 4,194,304 samples. Permit a
    // two-sample window so individual points can be inspected at any rate.
    const minSpan = axis => p.el.dataset.view === 'waveform' && axis === 'x' ? 2 / 4194304 : 0.01;
    const bars = { x: p.el.querySelector('.an-cbar-x'), y: p.el.querySelector('.an-cbar-y') };
    for (const bar of Object.values(bars)) {
      bar.innerHTML = '<div class="an-cbar-track"><div class="an-cbar-thumb"><div class="an-cbar-grip an-cbar-grip-a"></div><div class="an-cbar-grip an-cbar-grip-b"></div></div></div>';
    }
    let drag = null;
    const bounds = (axis, start, span, otherCenter) => {
      span = clamp(span, minSpan(axis), 1); start = clamp(start, 0, 1 - span);
      v[axis + '0'] = start; v[axis + '1'] = start + span;
      if (proportional) {
        const other = axis === 'x' ? 'y' : 'x';
        const center = otherCenter ?? (v[other + '0'] + v[other + '1']) / 2;
        v[other + '0'] = clamp(center - span / 2, 0, 1 - span);
        v[other + '1'] = v[other + '0'] + span;
      }
    };
    const refresh = () => {
      for (const [axis, bar] of [['x', bars.x], ['y', bars.y]]) {
        const thumb = bar.querySelector('.an-cbar-thumb');
        const a = v[axis + '0'] * 100, b = v[axis + '1'] * 100;
        if (axis === 'x') { thumb.style.left = a + '%'; thumb.style.width = (b - a) + '%'; }
        else { thumb.style.top = a + '%'; thumb.style.height = (b - a) + '%'; }
      }
      dirty = true; kick();
    };
    p.refreshViewport = refresh;
    const pan = (axis, amount) => { const span = v[axis + '1'] - v[axis + '0']; bounds(axis, v[axis + '0'] + amount * span, span); };
    const zoom = (axis, factor, center = 0.5) => {
      const start = v[axis + '0'], span = v[axis + '1'] - start;
      const next = clamp(span * factor, minSpan(axis), 1);
      bounds(axis, start + center * (span - next), next);
    };
    p.zoomViewport = (dir) => { if (dir) { zoom('x', dir > 0 ? .75 : 1/.75); if (!proportional) zoom('y', dir > 0 ? .75 : 1/.75); } else { bounds('x', 0, 1); bounds('y', 0, 1); } refresh(); };

    // The scrollbar: drag its body to pan, either edge to resize just that side, or the bare
    // track to zoom -- shrinking or growing the thumb the same amount on both sides at once.
    for (const [axis, bar] of [['x', bars.x], ['y', bars.y]]) {
      const track = bar.querySelector('.an-cbar-track');
      const thumb = bar.querySelector('.an-cbar-thumb');
      const gripA = bar.querySelector('.an-cbar-grip-a'), gripB = bar.querySelector('.an-cbar-grip-b');
      let cdrag = null;
      const posFrac = (e) => {
        const r = track.getBoundingClientRect();
        return clamp(axis === 'x' ? (e.clientX - r.left) / r.width : (e.clientY - r.top) / r.height, 0, 1);
      };
      const begin = (mode) => (e) => {
        e.preventDefault(); e.stopPropagation();
        const other = axis === 'x' ? 'y' : 'x';
        cdrag = { mode, start: posFrac(e), initA: v[axis + '0'], initB: v[axis + '1'], otherCenter: (v[other + '0'] + v[other + '1']) / 2 };
        track.setPointerCapture(e.pointerId);
      };
      thumb.addEventListener('pointerdown', (e) => { if (e.target !== gripA && e.target !== gripB) begin('pan')(e); });
      gripA.addEventListener('pointerdown', begin('a'));
      gripB.addEventListener('pointerdown', begin('b'));
      track.addEventListener('pointerdown', (e) => { if (e.target === track) begin('zoom')(e); });
      track.addEventListener('pointermove', (e) => {
        if (!cdrag) return;
        const delta = posFrac(e) - cdrag.start;
        if (cdrag.mode === 'pan') bounds(axis, cdrag.initA + delta, cdrag.initB - cdrag.initA, cdrag.otherCenter);
        else if (cdrag.mode === 'a') { const a = clamp(cdrag.initA + delta, 0, cdrag.initB - minSpan(axis)); bounds(axis, a, cdrag.initB - a, cdrag.otherCenter); }
        else if (cdrag.mode === 'b') { const b = clamp(cdrag.initB + delta, cdrag.initA + minSpan(axis), 1); bounds(axis, cdrag.initA, b - cdrag.initA, cdrag.otherCenter); }
        else { const c = (cdrag.initA + cdrag.initB) / 2, span = clamp((cdrag.initB - cdrag.initA) + delta * 2, minSpan(axis), 1); bounds(axis, c - span / 2, span, cdrag.otherCenter); }
        refresh();
      });
      const endDrag = () => { cdrag = null; };
      track.addEventListener('pointerup', endDrag);
      track.addEventListener('pointercancel', endDrag);
      track.addEventListener('lostpointercapture', endDrag);
    }

    // Include the scrollbars: moving the pointer over a thumb must not hand the wheel back to
    // the section. Form fields and pane buttons keep their own wheel behaviour.
    p.el.addEventListener('wheel', e => {
      if (e.target !== p.canvas && !(e.target instanceof Element && e.target.closest('.an-cbar'))) return;
      const rect = p.canvas.getBoundingClientRect();
      const delta = e.deltaY || e.deltaX;
      if (!rect.width || !rect.height || !Number.isFinite(delta) || !delta) return;
      e.preventDefault();
      const pageScale = e.deltaMode === 2 ? rect.height : 1;
      const pixels = delta * (e.deltaMode === 1 ? 16 : pageScale);
      const factor = Math.exp(clamp(pixels, -100, 100) * .003);
      if (e.ctrlKey || e.metaKey) zoom('x', factor, clamp((e.clientX - rect.left) / rect.width, 0, 1));
      else if (e.altKey) zoom('y', factor, clamp((e.clientY - rect.top) / rect.height, 0, 1));
      else pan(e.shiftKey || (!e.deltaY && e.deltaX) ? 'x' : 'y', Math.sign(delta) * .12);
      refresh();
    }, { passive: false });
    p.canvas.addEventListener('contextmenu', e => e.preventDefault());
    // The Imager always crops equal fractions of its two axes, preserving the circle's shape.
    const selection = e => {
      const result = {};
      for (const [axis, start, end, origin, size] of [['x', drag.x, e.clientX, drag.r.left, drag.r.width], ['y', drag.y, e.clientY, drag.r.top, drag.r.height]]) {
        const a = clamp((start - origin) / size, 0, 1), b = clamp((end - origin) / size, 0, 1);
        result[axis] = { start: Math.min(a, b), span: Math.abs(b - a) };
      }
      if (proportional) {
        const span = Math.max(.01, result.x.span, result.y.span);
        for (const axis of ['x', 'y']) result[axis] = { start: clamp(result[axis].start + (result[axis].span - span) / 2, 0, 1 - span), span };
      }
      return result;
    };
    let lastRightClick = 0;
    p.canvas.addEventListener('pointerdown', e => {
      if (e.button !== 0 && e.button !== 2) return;
      const r = p.canvas.getBoundingClientRect();
      drag = { button: e.button, x: e.clientX, y: e.clientY, r, initial: {...v} };
      p.canvas.setPointerCapture(e.pointerId); e.preventDefault();
    });
    p.canvas.addEventListener('pointermove', e => {
      if (!drag) return;
      const dx = (e.clientX - drag.x) / drag.r.width, dy = (e.clientY - drag.y) / drag.r.height;
      if (drag.button === 2) {
        bounds('x', drag.initial.x0 - dx * (drag.initial.x1 - drag.initial.x0), drag.initial.x1 - drag.initial.x0);
        bounds('y', drag.initial.y0 - dy * (drag.initial.y1 - drag.initial.y0), drag.initial.y1 - drag.initial.y0); refresh();
      } else {
        const s = selection(e);
        Object.assign(box.style, {left: `${s.x.start * drag.r.width}px`, top: `${s.y.start * drag.r.height}px`, width: `${s.x.span * drag.r.width}px`, height: `${s.y.span * drag.r.height}px`}); box.hidden = false;
      }
    });
    const end = e => {
      if (!drag) return;
      const moved = Math.abs(e.clientX - drag.x) > 5 || Math.abs(e.clientY - drag.y) > 5;
      if (drag.button === 0 && moved) {
        const s = selection(e);
        for (const axis of ['x', 'y']) {
          const span = drag.initial[axis+'1'] - drag.initial[axis+'0'];
          bounds(axis, drag.initial[axis+'0'] + s[axis].start * span, s[axis].span * span);
        } refresh();
      } else if (drag.button === 2 && !moved) {
        // A double right-click (two quick, near-still right clicks) resets the zoom.
        const now = performance.now();
        if (now - lastRightClick < 400) { p.zoomViewport(0); lastRightClick = 0; }
        else lastRightClick = now;
      }
      box.hidden = true; drag = null;
    };
    const cancelDrag = () => { box.hidden = true; drag = null; };
    p.canvas.addEventListener('pointerup', end);
    p.canvas.addEventListener('pointercancel', cancelDrag);
    p.canvas.addEventListener('lostpointercapture', cancelDrag);
  }

  function ensurePanes() {
    const view = activeView();
    const split = wantSplit();
    if (view === paneState.view && split === paneState.split) return;
    paneState = { view, split };
    destroyPanes();
    const ids = split ? SIGS : ['main'];
    els.views.classList.toggle('is-split', split);
    // Zoom tools sit on every pane; the Settings gear (view === 'spectrum' only, for now) is never
    // duplicated, so Split still shows just the one.
    const toolsHtml = (i) => {
      const settings = (view === 'spectrum' || view === 'spectrogram' || view === 'waveform') && i === 0
        ? `<button type="button" class="an-pane-icon-btn" data-pane-action="settings" aria-pressed="false" aria-expanded="false" aria-controls="an-setwin" title="View settings" aria-label="View settings">${GEAR}</button>` : '';
      return `<div class="an-pane-tools">
        <button type="button" class="an-pane-icon-btn" data-pane-zoom="out" title="Zoom out" aria-label="Zoom out">${ZOOM_OUT}</button>
        <button type="button" class="an-pane-icon-btn" data-pane-zoom="in" title="Zoom in" aria-label="Zoom in">${ZOOM_IN}</button>
        <button type="button" class="an-pane-icon-btn" data-pane-zoom="reset" title="Reset zoom" aria-label="Reset zoom">${ZOOM_RESET}</button>
        ${settings}
      </div>`;
    };
    els.views.innerHTML = ids.map((id, i) => `
      <div class="an-pane has-tools" data-pane="${id}" data-view="${view}">
        <div class="an-plot">
          <canvas class="an-canvas" aria-hidden="true"></canvas>
          <div class="an-zoom-box" hidden></div>
          <div class="an-hx" hidden></div><div class="an-hy" hidden></div>
          ${toolsHtml(i)}
          <div class="an-side"><div class="an-title" hidden></div><div class="an-badge" hidden></div></div>
          <div class="an-hover" hidden></div>
          <div class="an-msg" hidden></div>
        </div>
        <div class="an-cbar an-cbar-x" role="group" aria-label="Horizontal position and zoom"></div>
        <div class="an-cbar an-cbar-y" role="group" aria-label="Vertical position and zoom"></div>
      </div>`).join('');
    const def = Views.get(view);
    panes = ids.map((id, i) => {
      const el = els.views.children[i];
      const p = {
        id, el, plot: el.querySelector('.an-plot'), viewport: { x0: 0, x1: 1, y0: 0, y1: 1 }, canvas: el.querySelector('canvas'), hx: el.querySelector('.an-hx'), hy: el.querySelector('.an-hy'),
        hoverEl: el.querySelector('.an-hover'), titleEl: el.querySelector('.an-title'), badgeEl: el.querySelector('.an-badge'),
        msgEl: el.querySelector('.an-msg'), view: null, hairlines: HAIRLINES.has(view), shown: { title: '', badge: '', msg: '', hover: '' },
      };
      wireViewport(p);
      p.plot.addEventListener('pointermove', (e) => {
        const r = p.canvas.getBoundingClientRect();
        hover = { pane: p, x: e.clientX - r.left, y: e.clientY - r.top };
        updateHover(p);
      });
      p.plot.addEventListener('pointerleave', () => { if (hover?.pane === p) { hover = null; hideHover(p); } });
      return p;
    });
    sizePanes();
    for (const p of panes) {
      try {
        p.view = def.create({ el: p.plot, canvas: p.canvas }, makeCtx(p));
        replay(p.view);
      } catch (e) {
        console.error(`[analyzer] the ${view} view failed to start:`, e);
        p.view = null;
      }
    }
    dirty = true;
  }

  // Canvas pixels follow the pane's CSS size (resizing clears a canvas: the next draw is forced).
  function sizePanes() {
    dpr = window.devicePixelRatio || 1;
    let changed = false;
    for (const p of panes) {
      const w = Math.max(1, Math.round(p.canvas.clientWidth * dpr));
      const h = Math.max(1, Math.round(p.canvas.clientHeight * dpr));
      if (p.canvas.width !== w || p.canvas.height !== h) { p.canvas.width = w; p.canvas.height = h; changed = true; }
    }
    return changed;
  }

  // ---------- hover ----------

  function hideHover(p) {
    p.hx.hidden = true;
    p.hy.hidden = true;
    p.hoverEl.hidden = true;
  }

  function updateHover(p) {
    const h = hover;
    if (!h || h.pane !== p || !p.view) { hideHover(p); return; }
    let lines = null;
    const zx = p.zoom > 1 ? (h.x - p.panX) / p.zoom : h.x;
    try { lines = p.view.hover(zx, h.y); } catch (e) { console.error('[analyzer] hover failed:', e); }
    if (!lines?.length) { hideHover(p); return; }
    const text = lines.join('\n');
    p.hoverEl.hidden = false;
    p.hx.hidden = !p.hairlines;
    p.hy.hidden = !p.hairlines;
    if (p.hairlines) { p.hx.style.left = `${h.x}px`; p.hy.style.top = `${h.y}px`; }
    if (p.shown.hover !== text) { p.shown.hover = text; p.hoverEl.textContent = text; }
    const w = p.canvas.clientWidth;
    const hh = p.canvas.clientHeight;
    const bw = p.hoverEl.offsetWidth;
    const bh = p.hoverEl.offsetHeight;
    const left = h.x + 12 + bw > w ? h.x - 12 - bw : h.x + 12;
    const top = h.y + 12 + bh > hh ? h.y - 12 - bh : h.y + 12;
    p.hoverEl.style.left = `${Math.max(0, left)}px`;
    p.hoverEl.style.top = `${Math.max(0, top)}px`;
  }

  // ---------- titles, badges, messages ----------

  const badgeText = () => {
    if (manualFreeze) return 'Frozen';
    return autoFrozen ? 'Frozen (stopped)' : '';
  };

  function paneMessage(p) {
    const sigs = paneSignals(p.id);
    if (!sigs.length) return 'An instrument has no input';
    if (!everFed) return 'Nothing is playing. Play the Audio tab\'s file, or the Playground\'s browser, and it shows here.';
    return '';
  }

  function decoratePanes() {
    const bt = badgeText();
    for (const p of panes) {
      const sigs = paneSignals(p.id);
      const title = (sigs.length === 1 && hasBefore()) || panes.length > 1 ? SIG_LABEL[sigs[0] || 'before'] : '';
      const shownTitle = sigs.length ? title : '';
      if (p.shown.title !== shownTitle) {
        p.shown.title = shownTitle;
        p.titleEl.textContent = shownTitle;
        p.titleEl.hidden = !shownTitle;
        p.titleEl.dataset.sig = sigs[0] || '';
      }
      if (p.shown.badge !== bt) { p.shown.badge = bt; p.badgeEl.textContent = bt; p.badgeEl.hidden = !bt; }
      const msg = paneMessage(p);
      if (p.shown.msg !== msg) { p.shown.msg = msg; p.msgEl.textContent = msg; p.msgEl.hidden = !msg; }
    }
  }

  // ---------- level meters ----------

  const MET = { LAB: 22, PAD: 4, GAP: 4, LO: -60, HI: 6, FALL: 40, HOLD_MS: 1500, HOLD_FALL: 20, FLOOR: -90 };
  const newMeter = () => ({ pk: [0, 0], tp: [0, 0], ms: [0, 0], bar: [MET.FLOOR, MET.FLOOR], hold: [MET.FLOOR, MET.FLOOR], holdAt: [0, 0], max: [MET.FLOOR, MET.FLOOR], clip: [false, false] });
  const meterState = { before: newMeter(), after: newMeter() };

  function resetMeters() {
    for (const sig of SIGS) meterState[sig] = newMeter();
    for (const m of meters) { m.val.textContent = ''; m.shownVal = ''; for (const c of m.clips) { c.classList.remove('is-on'); } }
  }

  // New frames: the sample peak and the true peak (Peak meter) since the last draw, the mean square
  // over the Avg time. Every fed sample is checked, whatever the draw rate.
  function meterFeed(sig, frames, n, rate) {
    const m = meterState[sig];
    let pl = 0;
    let pr = 0;
    let sl = 0;
    let sr = 0;
    for (let i = 0, k = 0; i < n; i++, k += 2) {
      const a = frames[k];
      const b = frames[k + 1];
      const aa = a < 0 ? -a : a;
      const bb = b < 0 ? -b : b;
      if (aa > pl) pl = aa;
      if (bb > pr) pr = bb;
      sl += a * a;
      sr += b * b;
    }
    if (pl > m.pk[0]) m.pk[0] = pl;
    if (pr > m.pk[1]) m.pk[1] = pr;
    if (params.meter === 'peak') {
      const tp = tpOf[sig];
      m.tp[0] = Math.max(m.tp[0], tp[0].push(frames, n, 0));
      m.tp[1] = Math.max(m.tp[1], tp[1].push(frames, n, 1));
    }
    const alpha = 1 - Math.exp(-(n / rate) / params.avgTime);
    m.ms[0] += (sl / n - m.ms[0]) * alpha;
    m.ms[1] += (sr / n - m.ms[1]) * alpha;
  }

  const toDb = (lin) => (lin > 3.2e-5 ? 20 * Math.log10(lin) : MET.FLOOR);

  // One draw's step of a signal's meter: new peak, fall, hold, maximum, clip.
  function meterStep(sig, now, dt, live) {
    if (!live) return;
    const m = meterState[sig];
    for (let c = 0; c < 2; c++) {
      let pdb = toDb(m.pk[c]);
      m.pk[c] = 0;
      if (params.meter === 'peak') pdb = Math.max(pdb, toDb(m.tp[c]));
      m.tp[c] = 0;
      m.bar[c] = Math.max(pdb, m.bar[c] - MET.FALL * dt);
      if (pdb >= m.hold[c]) { m.hold[c] = pdb; m.holdAt[c] = now; }
      else if (now - m.holdAt[c] > MET.HOLD_MS) m.hold[c] = Math.max(m.bar[c], m.hold[c] - MET.HOLD_FALL * dt);
      if (pdb > m.max[c]) m.max[c] = pdb;
      if (pdb > 0) m.clip[c] = true;
    }
  }

  function buildMeters() {
    const sigs = drawnSignals();
    const key = sigs.join(',');
    if (key === meterKey) return;
    meterKey = key;
    els.meters.innerHTML = sigs.map((sig) => `
      <div class="an-mgroup" data-sig="${sig}">
        ${sigs.length > 1 ? `<div class="an-mtitle">${SIG_LABEL[sig]}</div>` : '<div class="an-mtitle">Level</div>'}
        <div class="an-mrow">
          <span></span>
          <button type="button" class="an-clip" data-ch="0" aria-label="${SIG_LABEL[sig]} left channel clipped: click to clear" title="Clipped: click to clear">L</button>
          <button type="button" class="an-clip" data-ch="1" aria-label="${SIG_LABEL[sig]} right channel clipped: click to clear" title="Clipped: click to clear">R</button>
        </div>
        <canvas class="an-mcanvas" aria-hidden="true"></canvas>
        <div class="an-mrow an-mmax"><span></span><output class="an-mval" aria-label="${SIG_LABEL[sig]} maximum since Reset, dB" title="Highest level since Reset"></output></div>
      </div>`).join('');
    meters = [...els.meters.querySelectorAll('.an-mgroup')].map((el) => {
      const sig = el.dataset.sig;
      const m = { sig, el, canvas: el.querySelector('canvas'), val: el.querySelector('.an-mval'), clips: [...el.querySelectorAll('.an-clip')], shownVal: '' };
      m.c2d = m.canvas.getContext('2d');
      m.clips.forEach((b, c) => b.addEventListener('click', clearMeterClip.bind(null, sig, c, b)));
      return m;
    });
    dirty = true;
  }

  function clearMeterClip(sig, c, button) {
    meterState[sig].clip[c] = false;
    button.classList.remove('is-on');
  }

  function drawMeter(m) {
    const t = getTheme();
    const st = meterState[m.sig];
    const cv = m.canvas;
    const W = Math.max(1, Math.round(cv.clientWidth * dpr));
    const H = Math.max(1, Math.round(cv.clientHeight * dpr));
    if (cv.width !== W || cv.height !== H) { cv.width = W; cv.height = H; }
    const g = m.c2d;
    g.clearRect(0, 0, W, H);
    const pad = MET.PAD * dpr;
    const gap = MET.GAP * dpr;
    const x0 = pad + MET.LAB * dpr + gap;
    const bw = (W - x0 - pad - gap) / 2;
    const top = 6 * dpr;
    const bot = H - 6 * dpr;
    const yOf = (db) => top + ((MET.HI - clamp(db, MET.LO, MET.HI)) / (MET.HI - MET.LO)) * (bot - top);
    // The scale: a faint line every 6 dB, a label every 6 or 12 dB, the part above 0 tinted.
    g.fillStyle = t.danger.replace(/[\d.]+\)$/, '0.12)');
    g.fillRect(x0, yOf(MET.HI), W - x0 - pad, yOf(0) - yOf(MET.HI));
    g.font = `${9.5 * dpr}px ${t.font}`;
    g.textBaseline = 'middle';
    g.textAlign = 'right';
    const every = (bot - top) / dpr / 11 >= 14 ? 6 : 12;
    for (let db = MET.HI; db >= MET.LO; db -= 6) {
      const y = Math.round(yOf(db));
      g.fillStyle = t.grid;
      g.fillRect(x0, y, W - x0 - pad, Math.max(1, Math.round(dpr * 0.5)));
      if ((db - MET.HI) % every === 0 || db === MET.LO) {
        g.fillStyle = t.text;
        g.fillText(D.fmtInt(db), pad + MET.LAB * dpr, y);
      }
    }
    g.textAlign = 'left';
    const col = t.solid[m.sig];
    for (let c = 0; c < 2; c++) {
      const x = x0 + c * (bw + gap);
      g.fillStyle = D.rgba(col, 0.1);
      g.fillRect(x, yOf(MET.HI), bw, bot - yOf(MET.HI));
      // The peak bar, the RMS bar inside it, the hold tick.
      const yp = yOf(st.bar[c]);
      g.fillStyle = D.rgba(col, 0.42);
      g.fillRect(x, yp, bw, bot - yp);
      const rms = st.ms[c] > 1e-9 ? 10 * Math.log10(st.ms[c]) : MET.FLOOR;
      const yr = yOf(rms);
      g.fillStyle = D.rgba(col, 0.95);
      g.fillRect(x + bw * 0.22, yr, bw * 0.56, bot - yr);
      if (st.hold[c] <= MET.LO) continue;
      g.fillStyle = t.line[m.sig];
      g.fillRect(x, Math.round(yOf(st.hold[c])) - dpr, bw, Math.max(2, Math.round(2 * dpr)));
    }
    // The text readouts change rarely: set them only when they do.
    const mx = Math.max(st.max[0], st.max[1]);
    const text = mx <= MET.FLOOR + 0.5 ? '' : D.fmtDb(mx);
    if (m.shownVal !== text) { m.shownVal = text; m.val.textContent = text; }
    for (let c = 0; c < 2; c++) m.clips[c].classList.toggle('is-on', st.clip[c]);
  }

  // ---------- the source line and the transport ----------

  const NO_PLUGIN = 'No plugin: Before and After are the same.';
  let lastWhat = '';
  function sourceInfo() {
    const s = bus.status();
    // The dry recording is played back without the plugin, whatever plugin the status names.
    const plugin = s.source === 'dry' ? null : s.plugin;
    const pg = V.playground;
    let what = '';
    let note = '';
    const throughPlugin = plugin ? ` through ${plugin}` : '';
    switch (s.source) {
      case 'file': what = `the Audio tab's file${throughPlugin}`; break;
      case 'dry': what = 'the Audio tab\'s recording (as recorded, no plugin)'; break;
      case 'browser': what = `the browser${throughPlugin}`; break;
      case 'instrument': what = plugin || 'an instrument'; break;
      case 'page': {
        let d = '';
        try { d = (pg?.describe?.()) || ''; } catch { /* the Playground is not ready */ }
        what = d || 'the Audio tab';
        break;
      }
      default: break;
    }
    if (what) {
      if (s.source === 'instrument') note = 'An instrument has no input.';
      else if (s.source === 'page') note = pageSame ? NO_PLUGIN : '';
      else if (!plugin) note = NO_PLUGIN;
      else if (s.bypass) note = 'The plugin is bypassed.';
    }
    return { what, note, playing: s.playing, source: s.source, plugin };
  }

  function renderSource() {
    if (!els) return;
    const info = sourceInfo();
    if (info.what) lastWhat = info.what;
    const live = info.playing && !!info.what;
    let text;
    if (live) text = `Listening to ${info.what}`;
    else text = everFed && lastWhat ? `Nothing is playing now (last: ${lastWhat})` : 'Nothing is playing';
    const note = live ? info.note : '';
    const key = `${text}|${note}|${live}`;
    if (key !== lastSource) {
      lastSource = key;
      els.sourceText.textContent = text;
      els.sourceNote.textContent = note;
      els.dot.classList.toggle('is-live', live);
    }
    renderTransport();
  }

  // Play / Pause of the Playground's tab: its Audio tab's file, or the browser's player.
  let transportKey = '';
  function renderTransport() {
    const pg = V.playground;
    let has = false;
    let playing = false;
    let tab = 'file';
    try { tab = pg.tab(); has = !!pg.canPlay(); playing = !!pg.playing(); } catch { /* not ready */ }
    const key = `${tab}|${has}|${playing}`;
    if (key === transportKey) return;
    transportKey = key;
    const what = tab === 'browser' ? 'the browser\'s video or song' : 'the Audio tab\'s file';
    els.transport.disabled = !has;
    els.transport.innerHTML = playing ? `${PAUSE}<span>Pause</span>` : `${PLAY}<span>Play</span>`;
    els.transport.setAttribute('aria-label', `${playing ? 'Pause' : 'Play'} ${what}`);
    if (has) els.transport.title = `${playing ? 'Pause' : 'Play'} ${what} (Space)`;
    else els.transport.title = tab === 'browser' ? 'Start a video or a song in the Playground\'s browser to control it here'
      : 'Open an audio file in the Playground\'s Audio tab to play it here';
  }

  async function toggleTransport() {
    const pg = V.playground;
    if (!pg?.canPlay()) return;
    try { await pg.playPause(); } catch (e) { V.toast(errText(e), true); }
    transportKey = '';
    renderTransport();
  }

  // ---------- feeding ----------

  // The views start over: averages, hold lines, history (and the replay buffer with clearHist).
  // The meters are left alone: their maxima and clip lights clear only on a click or Reset.
  // `hard` tells a view why: true for the Reset button or a genuine new source, false for what is
  // likely just a brief gap in the same stream (a backgrounded browser tab, a network stutter). The
  // Waveform and Spectrogram use it to keep their paged history across a hard=false reset instead
  // of throwing away minutes of it on every stutter; other views reset the same either way.
  function resetViews(clearHist, hard = true) {
    for (const p of panes) { try { if (p.view) p.view.reset(hard); } catch (e) { console.error('[analyzer] reset failed:', e); } }
    if (clearHist) for (const sig of SIGS) hist[sig].clear();
    dirty = true;
  }

  // The Reset button: the views and the meters (maxima, hold lines, clip lights).
  function resetAll() {
    clockSeconds = 0; clockAt = performance.now(); clockWasPlaying = !manualFreeze && transportPlaying();
    resetViews(false, true);
    resetMeters();
  }

  function applyFlags(flags) {
    if ((flags & 13) === (lastFlags & 13)) { lastFlags = flags; return; }
    const previousFlags = lastFlags;
    lastFlags = flags;
    SIG_LABEL.before = flags & 4 ? 'A' : 'Before'; SIG_LABEL.after = flags & 4 ? 'B' : 'After';
    const seg = els.root.querySelector('[data-seg=signal]');
    for (const b of seg.querySelectorAll('button')) if (b.dataset.val === 'before' || b.dataset.val === 'after') b.textContent = SIG_LABEL[b.dataset.val];
    // A transient missing before/after tap must not wipe the display.
    if ((flags & 4) !== (previousFlags & 4)) resetViews(true);
    syncControls(); dirty = true; kick();
  }
  function onBusStatus(s) {
    // Status can briefly lose tap metadata when playback stops or the local
    // page capture takes over. Keep the captured pane layout until new audio
    // supplies authoritative flags again.
    if (!everFed || (!manualFreeze && s.playing))
      applyFlags((s.has_before ? 1 : 0) | (s.bypass ? 2 : 0) | (s.patcher ? 4 : 0) | (s.patcher && s.has_after ? 8 : 0));
    renderSource();
  }
  function feedAnalyzerSignal(sig, frames, n, rate, time, endFrame) {
    hist[sig].push(frames, n);
    meterFeed(sig, frames, n, rate);
    for (const p of panes) {
      if (!p.view) continue;
      try { p.view.feed(sig, frames, n, rate, { time: time, endFrame: endFrame }); } catch (e) { console.error('[analyzer] feed failed:', e); }
    }
  }

  function onFrames(f) {
    // Presence and labels can change in a silent block or while the picture is frozen.
    const clock = analyzerClock();
    if (!clock.playing) return;
    applyFlags(f.flags);
    if (timeline) timeline.feed(f); // the browser's waveform is drawn from what plays
    const first = !everFed;
    everFed = true;
    // A new run (another source or stream, a new rate, a gap on the page side): averages and hold
    // lines start fresh, but it's `hard=false` -- most often this is just a stutter in the same
    // audio (a backgrounded browser tab, a network hiccup), not a real change of what's playing, so
    // the Waveform and Spectrogram keep the paged history they've built up rather than losing it.
    if (f.run !== lastRun) {
      lastRun = f.run;
      lastRate = f.rate;
      resetTruePeak();
      resetViews(true, false);
    }
    autoFrozen = false;
    pageSame = !!f.same;
    if (first) dirty = true;
    const n = f.n;
    for (const sig of SIGS) {
      const frames = sig === 'before' ? f.before : f.after;
      if (!frames) continue;
      feedAnalyzerSignal(sig, frames, n, f.rate, clock.time, f.endFrame);
    }
    kick();
  }

  // ---------- the loop ----------

  function kick() {
    if (!raf && shown) raf = requestAnimationFrame(tick);
  }

  function tick(now) {
    raf = 0;
    if (!shown) return;
    const live = analyzerClock(now).playing;
    autoFrozen = !live && everFed && !manualFreeze;
    const due = now - lastDraw >= 1000 / params.fps - 1;
    if (live ? due : dirty) {
      const dt = live ? Math.min(0.5, (now - lastDraw) / 1000) : 0;
      lastDraw = now;
      dirty = false;
      drawAll(now, dt, live);
    }
    if (live || dirty) kick();
  }

  function drawAll(now, dt, live) {
    ensurePanes();
    buildMeters();
    sizePanes();
    for (const p of panes) {
      if (p.view) { try { p.view.draw(now); } catch (e) { console.error('[analyzer] draw failed:', e); } }
    }
    decoratePanes();
    if (hover?.pane.view) updateHover(hover.pane);
    for (const m of meters) { meterStep(m.sig, now, dt, live); drawMeter(m); }
  }

  // Stopped frames freeze the picture; the source line and the transport follow along.
  function watch() {
    const now = performance.now();
    const playing = analyzerClock(now).playing;
    const stopped = !playing && everFed && !manualFreeze;
    if (autoFrozen !== stopped) {
      autoFrozen = stopped;
      dirty = true;
      kick();
    }
    if (playing) kick();
    renderSource();
  }

  // ---------- Colors and Help popups ----------

  function closeColorsMenu(focus) {
    if (!els) return;
    els.colorsMenu.hidden = true;
    els.colorsBtn.setAttribute('aria-expanded', 'false');
    if (focus) els.colorsBtn.focus();
  }
  function openColorsMenu() {
    closeCapMenu(); closeHelpMenu();
    els.colorsMenu.hidden = false;
    els.colorsBtn.setAttribute('aria-expanded', 'true');
  }
  function closeHelpMenu(focus) {
    if (!els) return;
    els.helpMenu.hidden = true;
    els.helpBtn.setAttribute('aria-expanded', 'false');
    if (focus) els.helpBtn.focus();
  }
  function openHelpMenu() {
    closeCapMenu(); closeColorsMenu();
    els.helpMenu.hidden = false;
    els.helpBtn.setAttribute('aria-expanded', 'true');
  }

  // ---------- Capture ----------

  function closeCapMenu(focus) {
    if (!els) return;
    els.capMenu.hidden = true;
    els.capBtn.setAttribute('aria-expanded', 'false');
    if (focus) els.capBtn.focus();
  }

  function openCapMenu() {
    closeColorsMenu(); closeHelpMenu();
    const items = { before: els.capMenu.querySelector('[data-act="capture-before"]'), after: els.capMenu.querySelector('[data-act="capture-after"]'), both: els.capMenu.querySelector('[data-act="capture-both"]') };
    const hasA = hist.after.total > 0 && hasAfter();
    const hasB = hist.before.total > 0 && hasBefore();
    items.before.disabled = !hasB;
    items.after.disabled = !hasA;
    items.both.disabled = !(hasA && hasB);
    if (hasB) items.before.title = '';
    else items.before.title = hasA ? 'There is no Before: an instrument has no input' : 'Nothing has played yet';
    items.after.title = hasA ? '' : 'Nothing has played yet';
    items.both.title = hasA && hasB ? '' : 'Needs both signals';
    els.capMenu.hidden = false;
    els.capBtn.setAttribute('aria-expanded', 'true');
    const first = els.capMenu.querySelector('button:not(:disabled)');
    if (first) first.focus();
  }

  // An opaque colour behind `el` (the first ancestor with a background), for a picture.
  function backdrop(el) {
    for (let n = el; n?.nodeType === 1; n = n.parentElement) {
      const c = getComputedStyle(n).backgroundColor;
      if (c && c !== 'transparent' && !/rgba\(.*,\s*0\)$/.test(c)) return c;
    }
    return getComputedStyle(document.body).backgroundColor || '#fff';
  }

  function paramLine() {
    const def = Views.get(activeView());
    const want = new Set((def?.settings) || []);
    const parts = [];
    if (want.has('block')) parts.push(`Block ${params.block}`);
    if (want.has('window')) parts.push(winLabel(params.window));
    if (want.has('avgTime')) parts.push(`Avg ${params.avgTime} s`);
    if (want.has('meter')) parts.push(params.meter === 'rms' ? 'RMS' : 'Peak');
    if (want.has('freq')) parts.push(`${D.fmtHzShort(params.freqLo)} – ${D.fmtHzShort(params.freqHi)}`);
    if (want.has('range')) parts.push(`${D.fmtInt(params.rangeLo)} … ${D.fmtInt(params.rangeHi)} dB`);
    if (want.has('history')) parts.push(`${params.history} s`);
    return parts.join(' · ');
  }

  // A short name for the source, for a file name: the plugin, else what plays.
  function sourceShort() {
    const info = sourceInfo();
    if (info.plugin) return info.plugin;
    const w = info.what || lastWhat || 'nothing';
    return w.replace(/^the /, '');
  }

  async function capture(which) {
    closeCapMenu(true);
    const view = panes.find((p) => p.view);
    if (!view) return;
    const list = which === 'both' ? SIGS : [which];
    const t = getTheme();
    dpr = window.devicePixelRatio || 1;
    const pw = which === 'both' ? Math.max(Math.round(360 * dpr), Math.round((els.views.clientWidth * dpr) / 2)) : Math.max(Math.round(360 * dpr), Math.round(els.views.clientWidth * dpr));
    const ph = Math.max(Math.round(240 * dpr), Math.round(els.views.clientHeight * dpr) / (panes.length > 1 && els.views.classList.contains('is-split') && els.views.clientWidth < 700 ? panes.length : 1));
    const headH = Math.round(40 * dpr);
    const out = document.createElement('canvas');
    out.width = pw * list.length;
    out.height = headH + Math.round(ph);
    const g = out.getContext('2d');
    g.fillStyle = backdrop(els.root);
    g.fillRect(0, 0, out.width, out.height);
    const viewLabel = Views.get(activeView())?.label || activeView();
    const source = sourceInfo().what || lastWhat || 'nothing';
    const line = paramLine();
    for (let i = 0; i < list.length; i++) {
      const sig = list[i];
      const x = i * pw;
      let snap = null;
      try { snap = view.view.snapshot([sig], pw, Math.round(ph)); } catch (e) { console.error('[analyzer] snapshot failed:', e); }
      if (snap) g.drawImage(snap, x, headH);
      if (i > 0) { g.fillStyle = t.grid; g.fillRect(x, 0, Math.max(1, Math.round(dpr)), out.height); }
      g.textBaseline = 'middle';
      g.textAlign = 'left';
      g.font = `600 ${12 * dpr}px ${t.font}`;
      g.fillStyle = t.line[sig];
      g.fillText(`${viewLabel} · ${SIG_LABEL[sig]}`, x + 10 * dpr, headH * 0.32);
      g.font = `${10.5 * dpr}px ${t.font}`;
      g.fillStyle = t.text;
      const sub = [line, source].filter(Boolean).join(' · ');
      g.fillText(sub, x + 10 * dpr, headH * 0.72, pw - 20 * dpr);
    }
    const blob = await new Promise((resolve) => out.toBlob(resolve, 'image/png'));
    if (!blob) { V.toast('Couldn\'t capture the picture', true); return; }
    await savePicture(blob, `Analyzer - ${viewLabel} - ${which === 'both' ? 'Before and After' : SIG_LABEL[which]} (${sourceShort()})`);
  }

  // Saves a picture: Windows' save dialog (the name suggested), then the bytes go to the backend,
  // which writes them (Pictures\VEXT when there is no dialog).
  async function savePicture(blob, baseName) {
    const name = baseName.replaceAll(/[<>:"/\\|?*]+/g, ' ');
    let path = null;
    const dialog = tauri()?.dialog;
    if (dialog && typeof dialog.save === 'function') {
      try {
        path = await dialog.save({ title: 'Save the picture', defaultPath: `${name}.png`, filters: [{ name: 'PNG picture', extensions: ['png'] }] });
        if (!path) return; // cancelled
      } catch {
        path = null; // this build can't show a save dialog: it goes to Pictures\VEXT
      }
    }
    const q = new URLSearchParams({ name });
    if (path) q.set('path', path);
    try {
      const r = await V.api(`/api/playground/audio/picture?${q}`, { method: 'POST', headers: { 'Content-Type': 'image/png' }, body: blob });
      V.toast(`Saved: ${r.path}`);
    } catch (err) {
      V.toast(errText(err), true);
    }
  }

  // ---------- events ----------

  function handlePaneSettingsClick(paneSet) {
    if (activeView() === 'waveform') {
      const first = panes[0]?.el.querySelector('.an-wave-controls');
      if (first) { first.hidden = !first.hidden; paneSet.setAttribute('aria-expanded', String(!first.hidden)); }
    } else setSettingsOpen(!setwin.open);
  }

  function handlePaneZoomClick(paneZoom) {
    const pane = panes.find((p) => p.el.contains(paneZoom));
    if (!pane?.zoomViewport) return;
    const zoomOut = paneZoom.dataset.paneZoom === 'out' ? -1 : 0;
    pane.zoomViewport(paneZoom.dataset.paneZoom === 'in' ? 1 : zoomOut);
    dirty = true;
    kick();
  }

  function handleSegClick(seg) {
    if (seg.disabled) return;
    setParam({ [seg.closest('[data-seg]').dataset.seg]: seg.dataset.val });
  }

  function handleFreezeAction() {
    analyzerClock();
    manualFreeze = !manualFreeze;
    analyzerClock();
    if (manualFreeze) autoFrozen = false;
    syncControls();
    dirty = true;
    kick();
  }

  function handleToolbarAction(action) {
    switch (action) {
      case 'freeze': handleFreezeAction(); break;
      case 'reset': resetAll(); kick(); break;
      case 'settings-close': setSettingsOpen(false); break;
      case 'capture': if (els.capMenu.hidden) openCapMenu(); else closeCapMenu(); break;
      case 'capture-before': capture('before'); break;
      case 'capture-after': capture('after'); break;
      case 'capture-both': capture('both'); break;
      case 'colors': if (els.colorsMenu.hidden) openColorsMenu(); else closeColorsMenu(); break;
      case 'help': if (els.helpMenu.hidden) openHelpMenu(); else closeHelpMenu(); break;
      case 'transport': toggleTransport(); break;
      default: break;
    }
  }

  function onClick(e) {
    const paneSet = e.target.closest('[data-pane-action="settings"]');
    if (paneSet) { handlePaneSettingsClick(paneSet); return; }
    const paneZoom = e.target.closest('[data-pane-zoom]');
    if (paneZoom) { handlePaneZoomClick(paneZoom); return; }
    const seg = e.target.closest('[data-seg] button');
    if (seg && els.root.contains(seg)) { handleSegClick(seg); return; }
    const btn = e.target.closest('[data-act]');
    if (btn) { handleToolbarAction(btn.dataset.act); return; }
    if (!e.target.closest('.an-cap')) { closeCapMenu(); closeColorsMenu(); closeHelpMenu(); }
  }

  function onChange(e) {
    const c = e.target.closest('[data-key]');
    if (!c || !els.settings.contains(c)) return;
    setParam({ [c.dataset.key]: c.value });
  }

  // Space plays and pauses the Playground's sound wherever the focus is in the section, a button included
  // (a clicked button kept the focus, and Space then did nothing, or pressed that button again), except
  // where Space is for typing or choosing, and the Capture menu.
  function spaceIsOurs(e) {
    if (!shown || (e.key !== ' ' && e.code !== 'Space') || e.ctrlKey || e.metaKey || e.altKey) return false;
    const t = e.target instanceof Element ? e.target : null;
    const tag = t?.tagName;
    if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA' || (t?.isContentEditable)) return false;
    if (t?.closest('a, .an-capmenu')) return false;
    return !V.overlayOpen?.();
  }

  function closeAnalyzerKeyboardPopup(e) {
    if (e.key === 'Escape' && !els.capMenu.hidden) { closeCapMenu(true); e.preventDefault(); return true; }
    if (e.key === 'Escape' && !els.colorsMenu.hidden) { closeColorsMenu(true); e.preventDefault(); return true; }
    if (e.key === 'Escape' && !els.helpMenu.hidden) { closeHelpMenu(true); e.preventDefault(); return true; }
    // Escape closes the settings window only when the focus is in it (a knob's typing box takes Escape first).
    if (e.key === 'Escape' && setwin.open && els.setwin.contains(document.activeElement)) { setSettingsOpen(false); e.preventDefault(); return true; }
    return false;
  }

  function analyzerZoomDirection(e) {
    let dir = null;
    if (e.key === '+' || e.key === '=' || e.code === 'NumpadAdd') dir = 1;
    else if (e.key === '-' || e.code === 'NumpadSubtract') dir = -1;
    else if (e.key === '0' || e.code === 'Numpad0') dir = 0;
    return dir;
  }

  function zoomAnalyzerKeyboard(e, target) {
    if (!e.defaultPrevented && (e.ctrlKey || e.metaKey) && !e.altKey &&
        !(target && (target.matches('input, select, textarea') || target.isContentEditable))) {
      const dir = analyzerZoomDirection(e);
      if (dir !== null) {
        const pane = (hover?.pane) || panes.find(p => target && p.el.contains(target)) || panes[0];
        if (pane?.zoomViewport) {
          e.preventDefault(); pane.zoomViewport(dir); dirty = true; kick(); return true;
        }
      }
    }
    return false;
  }

  function onKeyDown(e) {
    if (!shown) return;
    // Alt is a plot modifier here. Its native menu activation can otherwise take keyboard and
    // wheel focus away from the WebView as soon as an Alt+wheel gesture finishes on Windows.
    if (e.key === 'Alt') { e.preventDefault(); return; }
    if (closeAnalyzerKeyboardPopup(e)) return;
    const target = e.target instanceof Element ? e.target : null;
    if (zoomAnalyzerKeyboard(e, target)) return;
    if (e.defaultPrevented || !spaceIsOurs(e)) return;
    const pg = V.playground;
    if (!pg?.canPlay()) return;
    e.preventDefault();
    // A held key repeats: only the first press toggles (the Playground's Space does the same).
    if (!e.repeat) toggleTransport();
  }
  // A focused button clicks when Space comes back up: that must not happen either.
  function onKeyUp(e) {
    if (shown && e.key === 'Alt') { e.preventDefault(); return; }
    if (spaceIsOurs(e)) e.preventDefault();
  }
  // A button the mouse pressed doesn't keep the focus (the keyboard's Tab still moves it as usual).
  function onMouseUp(e) {
    const b = e.target instanceof Element ? e.target.closest('button') : null;
    if (b && els?.root.contains(b) && !b.closest('.an-capmenu')) b.blur();
  }

  function onDocPointer(e) {
    if (!els || e.target.closest('.an-cap')) return;
    if (!els.capMenu.hidden) closeCapMenu();
    if (!els.colorsMenu.hidden) closeColorsMenu();
    if (!els.helpMenu.hidden) closeHelpMenu();
  }

  function recolor() {
    theme = null;
    if (timeline) timeline.recolor();
    dirty = true;
    kick();
  }

  // ---------- lifecycle ----------

  function build(el) {
    rootEl = el;
    el.innerHTML = shellHtml();
    const q = (s) => el.querySelector(s);
    els = {
      root: q('#an-root'), viewSeg: q('[data-views]'), settings: q('.an-settings'), views: q('.an-views'), meters: q('.an-meters'),
      freeze: q('[data-act="freeze"]'), capBtn: q('.an-capbtn'), capMenu: q('.an-capmenu'), probes: q('.an-probes'),
      colorsBtn: q('.an-colorsbtn'), colorsMenu: q('.an-colormenu'), helpBtn: q('.an-helpbtn'), helpMenu: q('.an-helpmenu'),
      dot: q('.an-dot'), sourceText: q('.an-source-text'), sourceNote: q('.an-source-note'), transport: q('.an-transport'),
      setwin: q('.an-setwin'), setwinHead: q('.an-setwin-head'), setwinView: q('.an-setwin-view'),
    };
    timeline = V.AnalyzerTimeline ? V.AnalyzerTimeline.create(q('.an-timeline')) : null;
    // Play / Pause sits before the waveform (it stays on the source line without a timeline).
    if (timeline?.lead) timeline.lead.appendChild(els.transport);
    theme = null;
    paneState = { view: '', split: null };
    meterKey = '';
    meters = [];
    lastSource = '';
    transportKey = '';
    manualFreeze = false;
    autoFrozen = false;
    renderViewSwitch();
    renderSettings();
    showSetwin(setwin.open);   // the panel comes back as it was left (open or closed, and where)
    els.setwinHead.addEventListener('pointerdown', onSetwinDown);
    els.setwinHead.addEventListener('pointermove', onSetwinMove);
    els.setwinHead.addEventListener('pointerup', onSetwinUp);
    els.setwinHead.addEventListener('pointercancel', onSetwinUp);
    els.setwinHead.addEventListener('lostpointercapture', onSetwinUp);
    window.addEventListener('resize', onResize);
    el.addEventListener('click', onClick);
    el.addEventListener('change', onChange);
    ro = typeof ResizeObserver === 'function' ? new ResizeObserver(() => { if (shown) { dirty = true; kick(); } }) : null;
    if (ro) ro.observe(els.views);
    themeObs = new MutationObserver(recolor);
    themeObs.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class'] });
    if (window.matchMedia) {
      mq = window.matchMedia('(prefers-color-scheme: dark)');
      if (mq.addEventListener) mq.addEventListener('change', recolor);
    }
    document.addEventListener('keydown', onKeyDown);
    document.addEventListener('keyup', onKeyUp, true);
    el.addEventListener('mouseup', onMouseUp);
    document.addEventListener('pointerdown', onDocPointer, true);
  }

  function teardown() {
    shown = false;
    cancelAnimationFrame(raf);
    raf = 0;
    clearInterval(watchTimer);
    watchTimer = 0;
    bus.unsubscribe(onFrames);
    if (unStatus) { unStatus(); unStatus = null; }
    if (ro) { ro.disconnect(); ro = null; }
    if (themeObs) { themeObs.disconnect(); themeObs = null; }
    mq?.removeEventListener?.('change', recolor);
    mq = null;
    document.removeEventListener('keydown', onKeyDown);
    document.removeEventListener('keyup', onKeyUp, true);
    document.removeEventListener('pointerdown', onDocPointer, true);
    if (timeline) { timeline.destroy(); timeline = null; }
    destroyPanes();
    destroyKnobs();
    setDrag = null;
    window.removeEventListener('resize', onResize);
    if (els) {
      els.setwinHead.removeEventListener('pointerdown', onSetwinDown);
      els.setwinHead.removeEventListener('pointermove', onSetwinMove);
      els.setwinHead.removeEventListener('pointerup', onSetwinUp);
      els.setwinHead.removeEventListener('pointercancel', onSetwinUp);
      els.setwinHead.removeEventListener('lostpointercapture', onSetwinUp);
    }
    if (rootEl) {
      rootEl.removeEventListener('click', onClick);
      rootEl.removeEventListener('mouseup', onMouseUp);
      rootEl.removeEventListener('change', onChange);
      rootEl.replaceChildren(); // load() builds a fresh shell on the next visit
    }
    meters = [];
    els = rootEl = null;
  }

  function load(el) {
    if (shown && el === rootEl) return;   // a refresh in place: nothing to redo
    if (shown) teardown();
    build(el);
    shown = true;
    everFed = false;
    clockSeconds = 0; clockAt = performance.now(); clockWasPlaying = false;
    lastRun = '';
    lastRate = 0;
    lastFlags = 1;
    pageSame = false;
    for (const sig of SIGS) hist[sig].clear();
    resetMeters();
    resetTruePeak();
    dirty = true;
    ensurePanes();
    buildMeters();
    renderSource();
    bus.subscribe(onFrames);
    unStatus = bus.onStatus(onBusStatus);
    onBusStatus(bus.status());
    watchTimer = setInterval(watch, WATCH_MS);
    kick();
  }

  V.registerSection('analyzer', {
    load,
    // `next` is the section being opened (the Playground keeps playing when it is this one).
    unload() { teardown(); },
  });
})();
