// Playground › Signal tab: the test-signal designer (VEXT.PlaygroundSignal), drawn into the Signal
// tab's panel by js/playground.js. The designer's state is a patch (the schema of app/signal_gen.py):
// A native audio worker generates continuous blocks. Knob updates keep the same
// device and oscillator phase. Creating a finite WAV is an explicit, separate action.
// One oscillator, plus noise and impulses: the three are tabs (Oscillator · Noise · Impulse), and the
// scope (js/signal-scope.js) takes the panel's full height beside them. The patch is kept in sessionStorage
// (it lasts as long as the window; closing the app clears it); a patch saved before the single oscillator
// (an `oscillators` list) is migrated on load, and a saved `wavetable` wave falls back to sine.
// Alt + double-click on a knob, a segmented control or a select sets it back to its default.
// No control takes Space: it is the Playground's play / pause key, so it passes through.
(function () {
  const V = globalThis.VEXT;
  if (!V || V.PlaygroundSignal || !V.AnalyzerKnob) return;
  const K = V.AnalyzerKnob;

  const KEY = 'pa-pg-signal';
  const LIVE_KEY = 'pa-pg-signal-live';
  const REC_OK_KEY = 'pa-pg-signal-rec-ok';   // a preference, not a value: stays in localStorage
  const SRC_KEY = 'pa-pg-signal-src';   // the source tab shown: osc | noise | impulse
  const REC_POLL_MS = 300;         // a render waiting for Record to stop
  const MINUS = '−';
  // The values above moved from localStorage to sessionStorage: their old copies are removed once.
  for (const k of [KEY, LIVE_KEY, SRC_KEY]) {
    try { localStorage.removeItem(k); } catch { /* storage blocked: nothing to remove */ }
  }

  const LENGTHS = [1, 2, 5, 10, 20, 30, 60];
  const RATES = [[44100, '44.1 kHz'], [48000, '48 kHz'], [88200, '88.2 kHz'], [96000, '96 kHz']];
  const SEAMS = [[0, 'Off'], [10, '10 ms'], [20, '20 ms'], [50, '50 ms'], [100, '100 ms']];
  const CHANNELS = [['stereo', 'Stereo'], ['mono', 'Mono'], ['left', 'L'], ['right', 'R'], ['invert', 'Inverted']];
  const WAVES = [['sine', 'Sine'], ['triangle', 'Triangle'], ['saw', 'Saw'], ['square', 'Square'], ['pulse', 'Pulse']];
  const SLOPES = { white: 0, pink: -3, brown: -6, blue: 3, violet: 6 };
  const COLORS = [['white', 'White'], ['pink', 'Pink'], ['brown', 'Brown'], ['blue', 'Blue'], ['violet', 'Violet']];
  const SOURCES = [['osc', 'Oscillator'], ['noise', 'Noise'], ['impulse', 'Impulse']];

  // Knob steps (ascending lists; the knob draws a value between two steps where it falls).
  function range(a, b, step) {
    const out = [];
    for (let v = a; v <= b + 1e-9; v += step) out.push(Math.round(v * 1000) / 1000);
    return out;
  }
  const DB = range(-60, 0, 1);
  const MASTER = range(-24, 24, 1);
  const PERCENT_5 = range(0, 100, 5);
  const WIDTH = range(1, 99, 1);
  const PAN = range(-100, 100, 5);
  const SEMI = range(-48, 48, 1);
  const DETUNE = range(-100, 100, 1);
  const PHASE = range(0, 360, 15);
  const VOICES = range(1, 8, 1);
  const SPREAD = [0, 1, 2, 3, 5, 7, 10, 15, 20, 25, 30, 40, 50, 75, 100];
  const EVERY = [10, 20, 50, 100, 200, 250, 500, 1000, 2000, 5000];
  const TONE = K.STEPS.tone;

  const sgn = (v) => {
    if (v > 0) return `+${v}`;
    return v < 0 ? `${MINUS}${-v}` : '0';
  };
  const pct = (v) => `${v}%`;
  const panText = (v) => {
    if (v < 0) return `L${-v}`;
    return v > 0 ? `R${v}` : 'C';
  };
  const msText = (v) => (v >= 1000 ? `${v / 1000} s` : `${v} ms`);
  const ctText = (v) => `${v} ct`;
  const hzText = (v) => v >= 1000 ? `${Number((v / 1000).toFixed(3))} kHz` : `${v} Hz`;
  const degText = (v) => `${v}°`;
  const dbText = (v) => {
    if (v == null) return `${MINUS}∞`;
    return `${v < 0 ? MINUS : ''}${Math.abs(v).toFixed(1)}`;
  };
  const masterText = (v) => {
    const negativeSign = v < 0 ? MINUS : '';
    return `${v > 0 ? '+' : negativeSign}${Math.abs(v).toFixed(1)} dB`;
  };

  function chooseSegment(items, n, put, changed) {
    put(items[n][0]);
    changed();
  }

  function chooseGraphic(item, put, changed) {
    put(item.value);
    changed();
  }

  function syncSegments(items, buttons, get) {
    const cur = get();
    items.forEach(([v], n) => {
      const on = v === cur;
      buttons[n].classList.toggle('active', on);
      buttons[n].setAttribute('aria-checked', String(on));
    });
  }

  function onGraphicChoiceKey(items, get, put, changed, buttons, e) {
    const delta = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
    if (!delta && e.key !== 'Home' && e.key !== 'End') return;
    e.preventDefault();
    e.stopPropagation();
    const i = Math.max(0, items.findIndex((item) => item.value === get()));
    let next;
    if (e.key === 'Home') next = 0;
    else next = e.key === 'End' ? items.length - 1 : (i + delta + items.length) % items.length;
    put(items[next].value);
    changed();
    buttons[next].focus();
  }

  function syncGraphicChoices(items, buttons, get) {
    items.forEach((item, i) => {
      const active = get() === item.value;
      buttons[i].classList.toggle('active', active);
      buttons[i].setAttribute('aria-checked', String(active));
      buttons[i].tabIndex = active ? 0 : -1;
    });
  }

  function matchesChoice(value, [key]) { return key === value; }
  function matchesNoiseColor(noise, [key]) { return key === noise().color; }
  function choiceValue([key]) { return key; }

  function setupRecordingConfirmation(resolve) {
    const root = document.getElementById('confirm-root');
    root.innerHTML = '<div class="modal-backdrop" id="pgs-rec-backdrop"><div class="modal pgs-ask" role="dialog" aria-modal="true">'
      + '<p>Changing the signal clears the recording of the last one.</p>'
      + '<label class="switch-row pgs-ask-again"><input type="checkbox" class="switch" id="pgs-rec-again"><span>Don\'t ask again</span></label>'
      + '<div class="actions-row"><button type="button" id="pgs-rec-cancel">Cancel</button>'
      + '<button type="button" class="primary" id="pgs-rec-ok">OK</button></div></div></div>';
    const again = root.querySelector('#pgs-rec-again');
    const finish = (ok) => {
      document.removeEventListener('keydown', onKey, true);
      const remember = again.checked;
      root.innerHTML = '';
      resolve({ ok, again: remember });
    };
    const onKey = (e) => {
      if (e.key === 'Escape') { e.preventDefault(); finish(false); }
    };
    document.addEventListener('keydown', onKey, true);
    root.querySelector('#pgs-rec-ok').onclick = () => finish(true);
    root.querySelector('#pgs-rec-cancel').onclick = () => finish(false);
    root.querySelector('#pgs-rec-backdrop').onclick = (e) => { if (e.target.id === 'pgs-rec-backdrop') finish(false); };
    root.querySelector('#pgs-rec-ok').focus();
  }

  // Note names to Hz (scientific pitch: C4 = 261.63 Hz, A4 = 440). Sharps # or ♯, flats b or ♭.
  const NOTE_PC = { c: 0, d: 2, e: 4, f: 5, g: 7, a: 9, b: 11 };
  function parseNote(text) {
    const s = String(text).trim().replaceAll('−', '-');
    const m = /^([a-g])([#♯b♭]{1,2})?\s*(-?\d+)$/i.exec(s);
    // Double accidentals repeat one symbol; flats also accept uppercase B.
    if (!m || (m[2]?.length === 2 && m[2][0].toLowerCase() !== m[2][1].toLowerCase())) return Number.NaN;
    let acc = 0;
    if (m[2]) acc = (/[#♯]/.test(m[2]) ? 1 : -1) * m[2].length;
    const midi = (Number(m[3]) + 1) * 12 + NOTE_PC[m[1].toLowerCase()] + acc;
    return Math.round(440 * 2 ** ((midi - 69) / 12) * 1000) / 1000;
  }
  // The Freq knob's typed text: a note name first, then a number (1k, 440, 2,5k).
  function parseHz(text) {
    const n = parseNote(text);
    return Number.isFinite(n) ? n : K.parseText(text);
  }

  // ---------- the patch (app/signal_gen.py's schema; the backend fills and clamps anything missing) ----------
  function osc() {
    return {
      on: true, wave: 'sine', width: 0.5, freq: 1000, semitones: 0, detune: 0,
      phase: 0, unison: 1, unison_detune: 15, unison_spread: 0.5, random_phase: false, level_db: 0, pan: 0,
      invert: false,
    };
  }
  function base() {
    return {
      seconds: 10, rate: 48000, level_db: -18, master_db: 0, normalize: true, channels: 'stereo', seam_ms: 20,
      osc: osc(),
      noise: { on: false, color: 'pink', level_db: 0, stereo: 'same' },
      impulse: { on: false, every_ms: 1000, level_db: 0, polarity: 'positive' },
      dc: 0,
    };
  }
  // The defaults (read only): the values Alt + double-click resets a control to.
  const DEFAULT = base();

  // src's values where they have the type of the default, else the default (unknown keys dropped).
  function merge(def, src) {
    const out = {};
    for (const k of Object.keys(def)) {
      const d = def[k];
      const s = src && typeof src === 'object' ? src[k] : undefined;
      if (d && typeof d === 'object' && !Array.isArray(d)) out[k] = merge(d, s);
      else out[k] = typeof s === typeof d && s !== null ? s : d;
    }
    return out;
  }
  function fill(src) {
    const p = merge(base(), src);
    // A patch saved before the single oscillator had a list: its first item, or none when the list was empty.
    if (src && Array.isArray(src.oscillators) && !(src.osc && typeof src.osc === 'object')) {
      p.osc = src.oscillators.length ? merge(osc(), src.oscillators[0]) : { ...osc(), on: false };
    }
    // The Table wave is gone: a patch saved with it plays the sine.
    if (p.osc.wave === 'wavetable') p.osc.wave = 'sine';
    return p;
  }
  function loadPatch() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(KEY) || 'null');
      if (saved && typeof saved === 'object') return fill(saved);
    } catch { /* a damaged value: the default signal */ }
    return base();
  }

  // The presets: each one a whole patch (the defaults plus its own changes).
  const noise = (p, color) => {
    p.osc.on = false;
    Object.assign(p.noise, { on: true, color });
  };
  const PRESETS = [
    { group: 'Tones', name: 'Sine 1 kHz, −18 dBFS', edit: () => {} },
    { group: 'Tones', name: 'Sine 997 Hz, −1 dBFS (THD)', edit: (p) => { p.level_db = -1; p.osc.freq = 997; } },
    { group: 'Tones', name: 'Sine 100 Hz', edit: (p) => { p.osc.freq = 100; } },
    { group: 'Tones', name: 'Square 100 Hz', edit: (p) => { Object.assign(p.osc, { wave: 'square', freq: 100 }); } },
    { group: 'Tones', name: 'Saw 110 Hz', edit: (p) => { Object.assign(p.osc, { wave: 'saw', freq: 110 }); } },
    { group: 'Tones', name: 'Supersaw (saw 110 Hz, 7 voices)', edit: (p) => {
      Object.assign(p.osc, { wave: 'saw', freq: 110, unison: 7, unison_detune: 25, unison_spread: 0.8 });
    } },
    { group: 'Noise', name: 'Pink noise', edit: (p) => noise(p, 'pink') },
    { group: 'Noise', name: 'White noise', edit: (p) => noise(p, 'white') },
    { group: 'Noise', name: 'Brown noise', edit: (p) => noise(p, 'brown') },
    { group: 'Stereo', name: 'Stereo phase test (sine 1 kHz, inverted)', edit: (p) => { p.channels = 'invert'; } },
    { group: 'Other', name: 'Impulse train (1 per second)', edit: (p) => { p.osc.on = false; p.impulse.on = true; } },
    { group: 'Other', name: 'Silence (noise-floor test)', edit: (p) => { p.osc.on = false; } },
  ];
  const presetPatch = (edit) => {
    const p = base();
    edit(p);
    return p;
  };

  // ---------- DOM helpers ----------
  function make(tagName, cls, text) {
    const n = document.createElement(tagName);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  const btn = (text, cls) => {
    const b = make('button', cls, text);
    b.type = 'button';
    return b;
  };
  const lab = (text) => make('span', 'pgs-label', text);
  const row = (...kids) => {
    const r = make('div', 'pgs-row');
    r.append(...kids);
    return r;
  };
  const knobRow = (...kids) => {
    const r = make('div', 'pgs-knobs');
    r.append(...kids);
    return r;
  };
  // A control that copies the patch into itself: refresh() calls sync() after every change.
  function tag(n, sync) {
    n.classList.add('pgs-ctl');
    n.pgsSync = sync;
    return n;
  }

  // Small, deterministic diagrams of the generator settings, not sampled audio.
  const svg = (width, height, content, cls = '') =>
    `<svg class="${cls}" viewBox="0 0 ${width} ${height}" preserveAspectRatio="none" aria-hidden="true" fill="none">${content}</svg>`;
  const POWER = svg(24, 24, '<path d="M12 3v9M6.4 5.8a8 8 0 1 0 11.2 0"/>');
  const SHUFFLE = svg(24, 24, '<path d="M3 6h3c5 0 7 12 12 12h3m-4-4 4 4-4 4M3 18h3c2 0 4-3 6-6s4-6 6-6h3m-4-4 4 4-4 4"/>');
  const PHASE_ICON = svg(24, 24, '<circle cx="12" cy="12" r="7"/><path d="m5 21 14-18"/>');

  function wavePath(type, w, h, options = {}) {
    const phase = Number(options.phase || 0) / 360;
    const width = Math.max(.01, Math.min(.99, Number(options.width || .5)));
    const sign = options.invert ? -1 : 1;
    const points = [];
    for (let i = 0; i <= 512; i++) {
      const t = i / 512 * 4 + phase;
      const f = t - Math.floor(t);
      const s = Math.sin(t * Math.PI * 2);
      let y = s;
      if (type === 'triangle') y = 2 / Math.PI * Math.asin(s);
      else if (type === 'saw') y = 2 * f - 1;
      else if (type === 'square') y = f < .5 ? 1 : -1;
      else if (type === 'pulse') y = f < width ? 1 : -1;
      points.push(`${i ? 'L' : 'M'}${(i / 512 * w * 2).toFixed(2)},${(h / 2 - y * sign * h * .34).toFixed(2)}`);
    }
    return points.join(' ');
  }

  function waveGraphic(type, w = 80, h = 34, options = undefined) {
    return svg(w, h, `<path class="pgs-axis" d="M0 ${h / 2}H${w}"/><path class="pgs-wave-trace" d="${wavePath(type, w, h, options)}"/>`);
  }

  function spectrumGraphic(color, w = 80, h = 34) {
    const slope = SLOPES[color] || 0;
    const y1 = h / 2 + slope * h / 18;
    const y2 = h / 2 - slope * h / 18;
    return svg(w, h, `<path class="pgs-spectrum-fill" d="M4 ${y1}L${w - 4} ${y2}V${h - 2}H4Z"/><path class="pgs-spectrum-line" d="M4 ${y1}L${w - 4} ${y2}"/>`);
  }

  function section(title, ...children) {
    const el = make('section', 'pgs-section');
    el.append(make('h3', 'pgs-section-title', title), ...children);
    return el;
  }

  function liveSignalInfo(state) {
    const where = state.through ? `Through ${state.through}` : 'Direct output';
    return `Live · ${where} · ${state.rate / 1000} kHz · Peak ${dbText(state.peak_db)} dBFS`
      + ` · RMS ${dbText(state.rms_db)}`
      + (state.latency_ms == null ? '' : ` · Output ${Math.round(state.latency_ms)} ms`)
      + (state.xruns ? ` · ${state.xruns} dropouts` : '')
      + (state.clipped ? ' · clipped' : '') + (state.note ? ` · ${state.note}` : '');
  }

  // ---------- the designer ----------
  // The app's modal with a "Don't ask again" tick (V.confirmDialog has only OK and Cancel).
  function askRecording() {
    return new Promise(setupRecordingConfirmation);
  }

  function create(box, host) {
    let patch = loadPatch();
    let src = 'osc';            // the source tab shown
    try {
      const s = sessionStorage.getItem(SRC_KEY);
      if (SOURCES.some(([k]) => k === s)) src = s;
    } catch { /* storage blocked: Live on, the Oscillator tab */ }
    let busy = false;           // a render, or the question before it, is under way
    let queued = false;         // a change came in while busy: one render more after it
    let held = false;           // the user said no to replacing the file: only Render asks again
    let looped = false;         // the Playground's loop was set to All after the first render
    let recOk = false;          // the recording question was answered this session
    let recPending = false;     // a render waits for Record to stop
    let shown = false;
    let destroyed = false;
    let recTimer = null;
    let menuOpen = false;

    let presetBtn = null;
    let presetWrap = null;
    let menu = null;
    let renderBtn = null;
    let infoEl = null;
    let tabBtns = {};           // source key -> its tab button
    let panels = {};            // source key -> its tab panel
    let scroller = null;        // the tab panel region that scrolls
    let scope = null;
    let engine = null;
    let playBtn = null;
    const scopeBox = make('div', 'pgs-scope');

    function save() {
      try { sessionStorage.setItem(KEY, JSON.stringify(patch)); } catch { /* blocked: the patch is not kept */ }
    }

    // Keep edits and update the continuous source. No WAV is created here.
    function changed() {
      save();
      syncAll();
      if (engine) engine.update(structuredClone(patch));
    }
    function syncAll() {
      for (const n of box.querySelectorAll('.pgs-ctl')) n.pgsSync();
      syncRender();
    }
    function syncRender() {
      if (renderBtn) renderBtn.disabled = busy || !!(host.recording?.());
    }

    function liveState(state) {
      if (destroyed) return;
      if (playBtn) {
        playBtn.textContent = state.wanted ? 'Stop audio' : 'Start audio';
        playBtn.setAttribute('aria-pressed', String(!!state.wanted));
        playBtn.classList.toggle('is-on', !!state.wanted);
        playBtn.setAttribute('aria-busy', String(!!state.busy));
      }
      if (state.error) setInfo(state.error, 'error');
      else if (state.on) {
        setInfo(liveSignalInfo(state));
      } else if (!busy) setInfo('Ready. Start audio to hear changes immediately. WAV settings apply only to Create WAV.');
      if (host.liveChanged) host.liveChanged(state);
    }

    function setInfo(text, kind) {
      infoEl.className = kind ? `pgs-info is-${kind}` : 'pgs-info';
      infoEl.textContent = text;
      infoEl.title = '';
    }
    function showInfo(i) {
      infoEl.className = 'pgs-info';
      infoEl.textContent = [
        `Peak ${dbText(i.peak_db)} dBFS`,
        `RMS ${dbText(i.rms_db)}`,
        `Crest ${i.crest_db == null ? '–' : i.crest_db.toFixed(1)} dB`,
        `${i.seconds} s`,
        `${i.rate / 1000} kHz`,
      ].join(' · ');
      if (i.clipped) infoEl.append(' · ', make('span', 'pgs-clip', 'clipped'));
      if (i.note) infoEl.append(` · ${i.note}`);
      infoEl.title = i.summary || '';
    }

    // ---------- rendering ----------
    // Before a render: ask when it would replace a file that is not a signal, and when a recording
    // of the last signal would be cleared (once per session, or for good with "Don't ask again").
    async function confirmReplace() {
      const name = host.fileName();
      if (name && !host.fileIsSignal()) {
        return V.confirmDialog(`Replace the Audio tab's file “${name}” (and its recording) with the signal?`);
      }
      if (host.hasRecording() && !recOk && localStorage.getItem(REC_OK_KEY) !== '1') {
        const answer = await askRecording();
        if (!answer.ok) return false;
        recOk = true;
        if (answer.again) {
          try { localStorage.setItem(REC_OK_KEY, '1'); } catch { /* the question comes back next session */ }
        }
      }
      return true;
    }

    // The Audio tab's own Record is running: the render waits for it to stop. (A Signal Record
    // does not hold renders: the recording follows the new render.)
    function waitRecording() {
      recPending = true;
      setInfo('Recording: changes apply when it stops.');
      if (shown) startRecPoll();
    }
    function startRecPoll() {
      if (recTimer) return;
      recTimer = setInterval(() => {
        if (host.fileRecording()) return;
        stopRecPoll();
        recPending = false;
        render(false);
      }, REC_POLL_MS);
    }
    function stopRecPoll() {
      clearInterval(recTimer);
      recTimer = null;
    }

    function completeSignalRender(r) {
      if (r.info) showInfo(r.info);
      if (scope && r.preview) scope.setPreview(r.preview);
      if (!looped) {
        looped = true;
        // A test signal is meant to repeat.
        if (host.loopMode() === 'off') host.setLoop('all');
      }
    }

    async function render(explicit) {
      if (destroyed) return;
      if (host.recording?.()) { setInfo('Stop recording before creating a WAV.'); return; }
      if (busy) {
        if (explicit) held = false;
        queued = true;
        return;
      }
      if (explicit) held = false;
      if (held) return;
      if (host.fileRecording()) { waitRecording(); return; }
      busy = true;
      syncRender();
      const sent = JSON.stringify(patch);
      try {
        if (await confirmReplace()) {
          setInfo('Creating WAV…');
          const r = await host.render(JSON.parse(sent));
          completeSignalRender(r);
        } else {
          held = true;
          setInfo('Not rendered: press Render to replace the file.');
        }
      } catch (err) {
        const msg = (err?.message) || String(err);
        setInfo(`Not rendered: ${msg}`, 'error');
        V.toast(msg, true);
      } finally {
        busy = false;
      }
      syncRender();
      if (queued) {
        queued = false;
        render(false);
      }
    }

    // ---------- presets ----------
    function openMenu(on) {
      if (!menu) return;
      menuOpen = on;
      menu.hidden = !on;
      presetBtn.setAttribute('aria-expanded', String(on));
      if (on) {
        document.addEventListener('pointerdown', onMenuDown, true);
        document.addEventListener('keydown', onMenuKey, true);
        menu.querySelector('.pgs-menu-item').focus();
      } else {
        document.removeEventListener('pointerdown', onMenuDown, true);
        document.removeEventListener('keydown', onMenuKey, true);
      }
    }
    function onMenuDown(e) {
      if (!presetWrap.contains(e.target)) openMenu(false);
    }
    function onMenuKey(e) {
      if (e.key !== 'Escape') return;
      e.preventDefault();
      openMenu(false);
      presetBtn.focus();
    }
    function choosePreset(n) {
      openMenu(false);
      patch = presetPatch(PRESETS[n].edit);
      held = false;
      save();
      syncAll();
      if (engine) engine.update(structuredClone(patch));
    }

    // ---------- controls ----------
    // A knob bound to one patch field: get() reads its value, put(v) writes what the knob gives.
    // reset is the field's default (Alt + double-click); show() (optional) hides it while it doesn't apply.
    function knob(o) {
      let shownValue = o.get();
      const k = K.create({
        label: o.label,
        ariaLabel: o.aria || o.label,
        values: o.values,
        value: shownValue,
        min: o.min,
        max: o.max,
        bipolar: o.min < 0 && o.max > 0,
        format: o.format,
        parse: o.parse,
        reset: o.reset,
        onChange: (v) => { shownValue = v; o.put(v); changed(); },
      });
      k.el.classList.add('pgs-knob');
      const dial = k.el.querySelector('svg');
      const marks = document.createElementNS('http://www.w3.org/2000/svg', 'g');
      marks.setAttribute('class', 'pgs-knob-marks');
      for (let i = 0; i <= 20; i++) {
        const a = (i / 20 * 270 - 225) * Math.PI / 180;
        const tick = document.createElementNS('http://www.w3.org/2000/svg', 'line');
        const r = i % 5 === 0 ? 10.6 : 11;
        tick.setAttribute('x1', 12 + r * Math.cos(a));
        tick.setAttribute('y1', 12 + r * Math.sin(a));
        tick.setAttribute('x2', 12 + 11.8 * Math.cos(a));
        tick.setAttribute('y2', 12 + 11.8 * Math.sin(a));
        marks.append(tick);
      }
      dial.prepend(marks);
      tag(k.el, () => {
        const v = o.get();
        if (v !== shownValue) { shownValue = v; k.set(v); }
        if (o.show) k.el.hidden = !o.show();
        if (o.disabled) k.setDisabled(!!o.disabled());
      });
      return k.el;
    }

    // Alt + double-click on a control of one field sets the field back to its default (reset).
    function resetOnAlt(el, get, reset, put) {
      el.title = 'Alt + double-click: reset';
      el.addEventListener('dblclick', (e) => {
        if (!e.altKey) return;
        e.preventDefault();
        if (String(get()) === String(reset)) return;
        put(reset);
        changed();
      });
    }

    // Segmented buttons for one patch field; items are [value, text].
    function seg(name, items, get, put, reset) {
      const group = make('div', 'segmented pgs-seg');
      group.setAttribute('role', 'radiogroup');
      group.setAttribute('aria-label', name);
      const buttons = items.map(([, text], n) => {
        const b = btn(text, '');
        b.setAttribute('role', 'radio');
        b.addEventListener('click', chooseSegment.bind(null, items, n, put, changed));
        group.append(b);
        return b;
      });
      tag(group, syncSegments.bind(null, items, buttons, get));
      resetOnAlt(group, get, reset, put);
      return group;
    }

    // A dropdown for one patch field; options are [value, text]. The value is handed over as a string.
    function select(name, options, get, put, reset) {
      const sel = make('select', 'pgs-select');
      sel.setAttribute('aria-label', name);
      for (const [v, text] of options) sel.add(new Option(text, String(v)));
      sel.addEventListener('change', () => { put(sel.value); changed(); });
      tag(sel, () => { sel.value = String(get()); });
      resetOnAlt(sel, get, reset, put);
      return sel;
    }

    // A switch with its text, bound to one boolean. after() runs once the value is put (default: a change).
    function toggle(text, get, put, after = changed) {
      const lbl = make('label', 'switch-row pgs-toggle');
      const input = make('input', 'switch');
      input.type = 'checkbox';
      lbl.append(input, make('span', '', text));
      input.addEventListener('change', () => { put(input.checked); after(); });
      tag(lbl, () => { input.checked = !!get(); });
      return lbl;
    }

    function pressButton(text, icon, get, put, aria = text) {
      const b = btn('', 'pgs-press');
      b.innerHTML = icon;
      if (text) b.append(make('span', '', text));
      b.setAttribute('aria-label', aria);
      b.addEventListener('click', () => { put(!get()); changed(); });
      tag(b, () => {
        const on = !!get();
        b.classList.toggle('is-on', on);
        b.setAttribute('aria-pressed', String(on));
      });
      return b;
    }

    function graphicChoices(name, items, get, put, reset) {
      const group = make('div', 'pgs-choices');
      group.setAttribute('role', 'radiogroup');
      group.setAttribute('aria-label', name);
      const buttons = items.map((item) => {
        const b = btn('', 'pgs-choice');
        b.setAttribute('role', 'radio');
        b.setAttribute('aria-label', item.label);
        const picture = make('span', 'pgs-choice-picture');
        picture.innerHTML = item.picture;
        b.append(picture, make('span', 'pgs-choice-name', item.label));
        if (item.detail) b.append(make('span', 'pgs-choice-detail', item.detail));
        b.addEventListener('click', chooseGraphic.bind(null, item, put, changed));
        group.append(b);
        return b;
      });
      group.addEventListener('keydown', onGraphicChoiceKey.bind(null, items, get, put, changed, buttons));
      tag(group, syncGraphicChoices.bind(null, items, buttons, get));
      resetOnAlt(group, get, reset, put);
      return group;
    }

    function diagram(cls, title, draw) {
      const el = make('div', `pgs-diagram ${cls}`);
      el.setAttribute('role', 'img');
      el.setAttribute('aria-label', title);
      let previous = '';
      tag(el, () => {
        const next = draw(el);
        if (next !== previous) { el.innerHTML = next; previous = next; }
      });
      return el;
    }

    // Source power is a button; turning a source off keeps all of its settings editable.
    function sourcePanel(key, title, parts) {
      const c = make('section', 'pgs-card');
      c.id = `pgs-panel-${key}`;
      c.setAttribute('role', 'tabpanel');
      c.setAttribute('aria-labelledby', `pgs-tab-${key}`);
      const head = make('header', 'pgs-card-head');
      const power = pressButton('', POWER, () => patch[key].on,
        (v) => { patch[key].on = v; }, `${title} power`);
      power.classList.add('pgs-power');
      const heading = make('div', 'pgs-heading');
      heading.append(make('span', 'pgs-eyebrow', { osc: 'Tonal source', noise: 'Spectral source', impulse: 'Transient source' }[key]),
        make('h2', 'pgs-card-title', title));
      const status = make('span', 'pgs-source-state');
      tag(status, () => { status.textContent = patch[key].on ? 'Enabled' : 'Disabled'; });
      head.append(power, heading, status);
      const body = make('div', 'pgs-card-body');
      body.append(...parts);
      c.append(head, body);
      tag(c, () => c.classList.toggle('is-off', !patch[key].on));
      return c;
    }

    function oscParts() {
      const o = () => patch.osc;
      const wave = graphicChoices('Waveform', WAVES.map(([value, label]) => ({
        value, label, picture: waveGraphic(value),
      })), () => o().wave, (v) => { o().wave = v; }, DEFAULT.osc.wave);
      wave.classList.add('pgs-wave-choices');
      const preview = diagram('pgs-wave-preview', 'Oscillator cycle preview', (el) => {
        const s = o();
        const name = (WAVES.find(matchesChoice.bind(null, s.wave)) || WAVES[0])[1];
        el.setAttribute('aria-label', `${name} cycle preview, phase ${s.phase} degrees${s.invert ? ', polarity inverted' : ''}`);
        const phaseLabel = s.random_phase ? 'Random start phase' : `${s.phase}° start phase`;
        return `<div class="pgs-diagram-head"><strong>${name}</strong><span>Cycle preview</span></div>`
          + waveGraphic(s.wave, 480, 72, s)
          + `<div class="pgs-diagram-foot"><span>${phaseLabel}</span><span>${s.invert ? 'Ø Inverted' : 'Normal polarity'}</span></div>`;
      });

      const pitch = knobRow(
        knob({ label: 'Frequency', aria: 'Oscillator frequency, Hz', values: TONE, min: 1, max: 24000,
          format: hzText, parse: parseHz,
          get: () => o().freq, put: (v) => { o().freq = v; }, reset: DEFAULT.osc.freq }),
        knob({ label: 'Tune', aria: 'Oscillator tune, semitones', values: SEMI, min: -48, max: 48, format: (v) => `${sgn(v)} st`,
          get: () => o().semitones, put: (v) => { o().semitones = v; }, reset: DEFAULT.osc.semitones }),
        knob({ label: 'Fine', aria: 'Oscillator fine tune, cents', values: DETUNE, min: -100, max: 100, format: (v) => `${sgn(v)} ct`,
          get: () => o().detune, put: (v) => { o().detune = v; }, reset: DEFAULT.osc.detune }),
        knob({ label: 'Phase', values: PHASE, min: 0, max: 360, format: degText, disabled: () => o().random_phase,
          get: () => o().phase, put: (v) => { o().phase = v; }, reset: DEFAULT.osc.phase }),
        knob({ label: 'Level', aria: 'Oscillator level, dB', values: DB, min: -60, max: 0, format: (v) => `${K.fmtDb(v)} dB`,
          get: () => o().level_db, put: (v) => { o().level_db = v; }, reset: DEFAULT.osc.level_db }),
        knob({ label: 'Pan', values: PAN, min: -100, max: 100, format: panText,
          get: () => Math.round(o().pan * 100), put: (v) => { o().pan = v / 100; },
          reset: Math.round(DEFAULT.osc.pan * 100) }),
        knob({ label: 'Pulse width', values: WIDTH, min: 1, max: 99, format: pct,
          get: () => Math.round(o().width * 100), put: (v) => { o().width = v / 100; },
          reset: Math.round(DEFAULT.osc.width * 100), show: () => o().wave === 'pulse' }),
      );

      const flags = row(
        pressButton('Phase invert', PHASE_ICON, () => o().invert, (v) => { o().invert = v; }, 'Invert oscillator polarity'),
        pressButton('Random phase', SHUFFLE, () => o().random_phase, (v) => { o().random_phase = v; }),
      );
      const voiceDisplay = diagram('pgs-unison-display', 'Unison voice distribution', (el) => {
        const n = Math.max(1, Math.min(8, Math.round(o().unison)));
        const spread = Math.max(0, Math.min(100, o().unison_detune));
        const span = 12 + Math.sqrt(spread / 100) * 264;
        let bars = '';
        for (let i = 0; i < n; i++) {
          const x = 160 + (n > 1 ? i / (n - 1) - .5 : 0) * span;
          const center = i === (n - 1) / 2;
          bars += `<line class="pgs-voice${center ? ' is-center' : ''}" x1="${x.toFixed(2)}" x2="${x.toFixed(2)}" y1="${center ? 13 : 24}" y2="80"/>`;
        }
        el.setAttribute('aria-label', `${n} unison ${n === 1 ? 'voice' : 'voices'}, ${spread} cents spread, ${Math.round(o().unison_spread * 100)} percent stereo width`);
        const lowSpread = n > 1 ? `${MINUS}${spread / 2} ct` : 'Center';
        const highSpread = n > 1 ? `+${spread / 2} ct` : '0 ct';
        return `<div class="pgs-diagram-head"><strong>${n} ${n === 1 ? 'voice' : 'voices'}</strong><span>Detune spread</span></div>`
          + svg(320, 88, `<path class="pgs-axis" d="M12 80H308M160 7V80"/>${bars}`)
          + `<div class="pgs-diagram-foot"><span>${lowSpread}</span><span>${highSpread}</span></div>`;
      });
      const unison = make('div', 'pgs-unison');
      unison.append(voiceDisplay, knobRow(
          knob({ label: 'Voices', values: VOICES, min: 1, max: 8, format: String,
            get: () => o().unison, put: (v) => { o().unison = Math.round(v); }, reset: DEFAULT.osc.unison }),
          knob({ label: 'Spread', aria: 'Unison detune spread, cents', values: SPREAD, min: 0, max: 100, format: ctText,
            get: () => o().unison_detune, put: (v) => { o().unison_detune = v; }, reset: DEFAULT.osc.unison_detune }),
          knob({ label: 'Stereo width', values: PERCENT_5, min: 0, max: 100, format: pct,
            get: () => Math.round(o().unison_spread * 100), put: (v) => { o().unison_spread = v / 100; },
            reset: Math.round(DEFAULT.osc.unison_spread * 100) }),
        ));

      return [preview, wave, section('Pitch & output', pitch, flags), section('Unison', unison),
        make('p', 'pgs-control-hint', 'Drag or scroll to adjust · Double-click to type · Alt + double-click to reset')];
    }

    function noiseParts() {
      const n = () => patch.noise;
      const colors = graphicChoices('Noise color', COLORS.map(([value, label]) => ({
        value, label, detail: SLOPES[value] ? `${sgn(SLOPES[value])} dB/oct` : 'Flat', picture: spectrumGraphic(value),
      })), () => n().color, (v) => { n().color = v; }, DEFAULT.noise.color);
      const spectrum = diagram('pgs-noise-preview', 'Noise power spectrum schematic', (el) => {
        const slope = SLOPES[n().color] || 0;
        const label = (COLORS.find(matchesNoiseColor.bind(null, n)) || COLORS[0])[1];
        el.setAttribute('aria-label', `${label} noise, ${slope} dB per octave power spectrum schematic`);
        const slopeLabel = slope ? `${sgn(slope)} dB / octave` : 'Equal power per Hz';
        return `<div class="pgs-diagram-head"><strong>${label} noise</strong><span>${slopeLabel}</span></div>`
          + spectrumGraphic(n().color, 480, 100)
          + '<div class="pgs-diagram-foot"><span>Low frequencies</span><span>High frequencies</span></div>';
      });
      const stereo = graphicChoices('Noise stereo', [
        { value: 'same', label: 'Linked', detail: 'Identical L / R', picture: svg(100, 34,
          '<path class="pgs-spectrum-line" d="M5 10 15 5 25 13 35 8 45 11 55 4 65 13 75 7 85 10 95 6M5 26 15 21 25 29 35 24 45 27 55 20 65 29 75 23 85 26 95 22"/>') },
        { value: 'independent', label: 'Independent', detail: 'Uncorrelated L / R', picture: svg(100, 34,
          '<path class="pgs-spectrum-line" d="M5 10 15 5 25 13 35 8 45 11 55 4 65 13 75 7 85 10 95 6M5 21 15 29 25 20 35 27 45 24 55 30 65 22 75 28 85 21 95 27"/>') },
      ], () => n().stereo, (v) => { n().stereo = v; }, DEFAULT.noise.stereo);
      stereo.classList.add('pgs-stereo-choices');
      const output = make('div', 'pgs-noise-output');
      output.append(knob({ label: 'Level', aria: 'Noise level, dB', values: DB, min: -60, max: 0, format: (v) => `${K.fmtDb(v)} dB`,
        get: () => n().level_db, put: (v) => { n().level_db = v; }, reset: DEFAULT.noise.level_db }), stereo);
      return [
        spectrum, colors, section('Level & stereo', output),
        make('p', 'pgs-control-hint', 'Spectrum diagrams show the noise color; open Analyzer to inspect the routed waveform.')
      ];
    }

    function impulseParts() {
      const im = () => patch.impulse;
      const pattern = diagram('pgs-impulse-preview', 'Impulse pattern preview', (el) => {
        const seconds = Math.min(2, patch.seconds);
        const interval = Math.max(10, im().every_ms);
        const count = Math.ceil(patch.seconds * 1000 / interval);
        let pulses = '';
        for (let i = 0; i * interval < seconds * 1000; i++) {
          const x = 8 + i * interval / (seconds * 1000) * 464;
          const negative = im().polarity === 'negative' || im().polarity === 'alternate' && i % 2;
          pulses += `<path class="pgs-pulse" d="M${x.toFixed(2)} 46V${negative ? 79 : 13}V46"/>`;
        }
        el.setAttribute('aria-label', `Single-sample impulses every ${interval} milliseconds, ${im().polarity} polarity, ${count} impulses in ${patch.seconds} seconds`);
        return `<div class="pgs-diagram-head"><strong>${(1000 / interval).toFixed(interval < 1000 ? 1 : 2)} Hz</strong><span>Single-sample impulses</span></div>`
          + svg(480, 92, `<path class="pgs-axis" d="M0 46H480"/>${pulses}`)
          + `<div class="pgs-diagram-foot"><span>0 — ${seconds} s preview</span><span>${count} ${count === 1 ? 'pulse' : 'pulses'} / WAV</span></div>`;
      });
      const polarity = graphicChoices('Impulse polarity', [
        { value: 'positive', label: 'Positive', detail: '+', picture: svg(80, 32, '<path class="pgs-spectrum-line" d="M4 26H30V5V26H76"/>') },
        { value: 'negative', label: 'Negative', detail: MINUS, picture: svg(80, 32, '<path class="pgs-spectrum-line" d="M4 6H30V27V6H76"/>') },
        { value: 'alternate', label: 'Alternating', detail: '±', picture: svg(80, 32, '<path class="pgs-spectrum-line" d="M4 16H24V2V16H54V30V16H76"/>') },
      ], () => im().polarity, (v) => { im().polarity = v; }, DEFAULT.impulse.polarity);
      polarity.classList.add('pgs-polarity-choices');
      return [
        pattern, section('Polarity', polarity), section('Timing & output', knobRow(
          knob({ label: 'Interval', aria: 'Impulse interval, milliseconds', values: EVERY, min: 10, max: 5000, format: msText,
            get: () => im().every_ms, put: (v) => { im().every_ms = v; }, reset: DEFAULT.impulse.every_ms }),
          knob({ label: 'Level', aria: 'Impulse level, dB', values: DB, min: -60, max: 0, format: (v) => `${K.fmtDb(v)} dB`,
            get: () => im().level_db, put: (v) => { im().level_db = v; }, reset: DEFAULT.impulse.level_db }),
        )), make('p', 'pgs-control-hint', 'Each pulse is one sample. Interval sets the time between pulses.')
      ];
    }

    // ---------- the source tabs ----------
    // Shows the picked source's panel; the others are hidden.
    function applySource() {
      for (const key of Object.keys(panels)) panels[key].hidden = key !== src;
      if (scroller) scroller.scrollTop = 0;
    }
    function pickSource(key) {
      src = key;
      try { sessionStorage.setItem(SRC_KEY, key); } catch { /* the tab is not kept */ }
      applySource();
      syncAll();
    }
    // A tab per source (WAI tabs: arrow keys move between them; Space is not taken).
    function buildTabs() {
      const list = make('div', 'pgs-tabs');
      list.setAttribute('role', 'tablist');
      list.setAttribute('aria-label', 'Signal source');
      for (const [key, title] of SOURCES) {
        const b = btn('', 'pgs-tab');
        b.id = `pgs-tab-${key}`;
        b.setAttribute('role', 'tab');
        b.setAttribute('aria-controls', `pgs-panel-${key}`);
        const dot = make('span', 'pgs-dot');
        dot.setAttribute('aria-hidden', 'true');
        b.append(dot, make('span', '', title));
        b.addEventListener('click', () => pickSource(key));
        tag(b, () => {
          const on = key === src;
          b.classList.toggle('active', on);
          b.setAttribute('aria-selected', String(on));
          b.tabIndex = on ? 0 : -1;
          // The dot shows what sounds without opening the tab.
          dot.classList.toggle('is-on', !!patch[key].on);
          b.title = `${title} is ${patch[key].on ? 'on' : 'off'}`;
        });
        tabBtns[key] = b;
        list.append(b);
      }
      list.addEventListener('keydown', (e) => {
        if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
        e.preventDefault();
        const keys = SOURCES.map(choiceValue);
        const next = keys[(keys.indexOf(src) + (e.key === 'ArrowRight' ? 1 : keys.length - 1)) % keys.length];
        pickSource(next);
        tabBtns[next].focus();
      });
      return list;
    }

    // ---------- the page ----------
    function build() {
      box.textContent = '';
      box.classList.add('pgs-root');

      // Top bar: presets, the file's length, rate, level, master, normalize, channels, seam, Live and Render.
      const bar = make('div', 'pgs-bar');
      presetBtn = btn('Presets ▾', 'pgs-presets');
      presetBtn.setAttribute('aria-haspopup', 'menu');
      presetBtn.setAttribute('aria-expanded', 'false');
      presetBtn.addEventListener('click', () => openMenu(!menuOpen));
      menu = make('div', 'pgs-menu');
      menu.setAttribute('role', 'menu');
      menu.setAttribute('aria-label', 'Presets');
      menu.hidden = true;
      let group = '';
      PRESETS.forEach((p, n) => {
        if (p.group !== group) {
          group = p.group;
          const g = make('div', 'pgs-menu-group', group);
          g.setAttribute('role', 'presentation');
          menu.append(g);
        }
        const item = btn(p.name, 'pgs-menu-item');
        item.setAttribute('role', 'menuitem');
        item.addEventListener('click', choosePreset.bind(null, n));
        menu.append(item);
      });
      presetWrap = make('div', 'pgs-presets-wrap');
      presetWrap.append(presetBtn, menu);

      const levelKnob = knob({ label: 'Level', aria: 'Level, dBFS', values: DB, min: -80, max: 0, format: K.fmtDb,
        get: () => patch.level_db, put: (v) => { patch.level_db = v; }, reset: DEFAULT.level_db });
      // The master gain after the render: louder past 0 dBFS clips (the info line says so).
      const masterKnob = knob({ label: 'Master', aria: 'Master gain, dB', values: MASTER, min: -24, max: 24,
        format: masterText, get: () => patch.master_db, put: (v) => { patch.master_db = v; },
        reset: DEFAULT.master_db });
      const channels = seg('Channels', CHANNELS, () => patch.channels, (v) => { patch.channels = v; },
        DEFAULT.channels);
      const spacer = make('span', 'pgs-spacer');

      playBtn = btn('Start audio', 'pgs-live-play primary');
      playBtn.title = 'Continuous audio. Parameters change without rendering a file.';
      playBtn.setAttribute('aria-pressed', 'false');
      playBtn.addEventListener('click', () => { if (engine) engine.toggle(structuredClone(patch)); });

      renderBtn = btn('Create WAV', 'pgs-render');
      renderBtn.title = 'Create a finite audio file with these settings and open it in Audio';
      renderBtn.addEventListener('click', () => {
        render(true);
      });

      bar.append(
        presetWrap,
        field('WAV length', select('Length', LENGTHS.map((s) => [s, `${s} s`]),
          () => patch.seconds, (v) => { patch.seconds = Number(v); }, DEFAULT.seconds)),
        field('Rate', select('Rate', RATES, () => patch.rate, (v) => { patch.rate = Number(v); }, DEFAULT.rate)),
        levelKnob,
        masterKnob,
        toggle('Normalize WAV', () => patch.normalize, (v) => { patch.normalize = v; }),
        channels,
        field('WAV seam', select('Seam', SEAMS, () => patch.seam_ms, (v) => { patch.seam_ms = Number(v); },
          DEFAULT.seam_ms)),
        spacer,
        playBtn,
        renderBtn,
      );
      infoEl = make('div', 'pgs-info');
      infoEl.setAttribute('role', 'status');
      infoEl.setAttribute('aria-live', 'polite');
      setInfo('Ready. Start audio to hear changes immediately.');

      // The source panels: one of them shows at a time, in the scrolling region.
      panels = {
        osc: sourcePanel('osc', 'Oscillator', oscParts()),
        noise: sourcePanel('noise', 'Noise', noiseParts()),
        impulse: sourcePanel('impulse', 'Impulse', impulseParts()),
      };
      scroller = make('div', 'pgs-panel');
      scroller.append(panels.osc, panels.noise, panels.impulse);

      // The left column: the top bar, the info line, the source tabs, the panel. The scope is the right one.
      const main = make('div', 'pgs-main');
      main.append(bar, infoEl, buildTabs(), scroller);
      const bodyEl = make('div', 'pgs-body');
      bodyEl.append(main, scopeBox);

      box.append(bodyEl);

      // Routed waveforms are shown in Analyzer.
      scope = null;
      bodyEl.classList.toggle('no-scope', !scope);
      applySource();
      syncAll();
    }

    // A labelled top-bar control.
    function field(text, control) {
      const f = make('span', 'pgs-field');
      f.append(lab(text), control);
      return f;
    }

    // ---------- the public API ----------
    // The tab is shown or hidden: the scope draws only while shown, and the timers stop while hidden.
    function show(on) {
      if (destroyed) return;
      shown = !!on;
      if (scope) scope.show(shown);
      if (engine) engine.show(shown);
      if (!shown) {
        stopRecPoll();
        return;
      }
      if (recPending) startRecPoll();
    }

    function destroy() {
      destroyed = true;
      stopRecPoll();
      openMenu(false);
      if (scope) scope.destroy();
      if (engine) engine.destroy();
      scope = null;
      box.textContent = '';
    }

    build();
    if (V.SignalPlayer && host.live && host.liveStatus) {
      engine = V.SignalPlayer.create(host, liveState, (p) => { if (scope) scope.setPreview(p); }, (e) => V.toast(e, true));
      engine.update(structuredClone(patch));
    } else if (playBtn) {
      playBtn.disabled = true;
      playBtn.title = 'The real-time audio controller is unavailable. Reload VEXT.';
    }
    return {
      show, destroy,
      start: () => engine ? engine.start(structuredClone(patch)) : Promise.resolve(),
      stop: () => engine ? engine.stop() : Promise.resolve(),
      toggle: () => engine ? engine.toggle(structuredClone(patch)) : Promise.resolve(),
      isPlaying: () => !!(engine?.playing()),
      state: () => engine ? engine.snapshot() : { on: false },
      reroute: () => { if (engine?.playing()) engine.update(structuredClone(patch)); },
    };
  }

  V.PlaygroundSignal = {
    create(box, host) {
      return create(box, host);
    },
  };
})();
