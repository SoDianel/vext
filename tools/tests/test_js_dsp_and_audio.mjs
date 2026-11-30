// Focused unit tests for pure/engine JS modules under app/static/js:
// analyzer-dsp.js, audio-bus.js, analyzer-tap-worklet.js, signal-player.js,
// startup.js, and bubble-mode.js. Loads each source with its real filename so
// NODE_V8_COVERAGE attributes line coverage directly to the production files.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

function runStatic(rel, sandbox) {
  const abs = path.join(root, rel);
  const src = fs.readFileSync(abs, 'utf8');
  return vm.runInNewContext(src, sandbox, { filename: abs });
}

// =========================================================================
// 1. app/static/js/analyzer-dsp.js
// =========================================================================
{
  const VEXT = {};
  const probePixels = new Map([
    ['#ff0000', [255, 0, 0, 255]],
    ['color-mix(in srgb, red 50%, blue)', [128, 0, 128, 255]],
  ]);
  const document = {
    createElement(tag) {
      assert.equal(tag, 'canvas');
      let fill = '#000000';
      return {
        width: 0,
        height: 0,
        getContext() {
          return {
            clearRect() {},
            set fillStyle(v) { fill = v; },
            get fillStyle() { return fill; },
            fillRect() {},
            getImageData() { return { data: probePixels.get(fill) || [10, 20, 30, 128] }; },
          };
        },
      };
    },
  };
  runStatic('app/static/js/analyzer-dsp.js', { globalThis: { VEXT }, VEXT, document, console });
  const dsp = VEXT.AnalyzerDSP;
  const views = VEXT.AnalyzerViews;

  // View registry: register, replace, get, list (returns shallow copies)
  views.register('spectrum', { label: 'Spectrum', order: 1 });
  views.register('imager', { label: 'Imager', order: 2 });
  views.register('spectrum', { label: 'Spectrum v2', order: 0 });
  assert.equal(views.get('spectrum').label, 'Spectrum v2');
  assert.equal(views.get('missing'), undefined);
  assert.deepEqual([...views.list().map((v) => v.name)], ['spectrum', 'imager']);

  // normalize & fitPair
  const d0 = dsp.normalize();
  assert.equal(d0.view, 'spectrum');
  assert.equal(d0.freqLo, 20);
  assert.equal(d0.freqHi, 20000);
  // Unknown/invalid choices fall back to current; edited freqHi pushes freqHi up when below freqLo
  const d1 = dsp.normalize({
    view: 'nope',
    fps: ' ',
    block: 123,
    history: 99,
    avgTime: 50,
    freqLo: 5000,
    freqHi: 4000,
    rangeLo: -20,
    rangeHi: -25,
    extra: 'ignored',
  }, d0);
  assert.equal(d1.view, 'spectrum');
  assert.equal(d1.fps, d0.fps);
  assert.equal(d1.block, d0.block);
  assert.equal(d1.avgTime, 10);
  assert.ok(d1.freqHi - d1.freqLo >= 1);
  assert.ok(d1.rangeHi - d1.rangeLo >= 6);
  assert.equal('extra' in d1, false);
  // Pushing against extreme limits clamps cleanly (the edited end gives way)
  const dHi = dsp.normalize({ freqLo: 30000 }, { freqLo: 20, freqHi: 25000 });
  assert.equal(dHi.freqHi, 25000);
  assert.equal(dHi.freqLo, 24999);
  const dMax = dsp.normalize({ freqHi: 30000 }, { freqLo: 30000, freqHi: 30000 });
  assert.equal(dMax.freqHi, 30000);
  assert.equal(dMax.freqLo, 29999);
  const dLo = dsp.normalize({ freqHi: 0 }, { freqLo: 5, freqHi: 100 });
  assert.equal(dLo.freqLo, 5);
  assert.equal(dLo.freqHi, 6);
  const dRangeHi = dsp.normalize({ rangeHi: -120 }, { rangeLo: -100, rangeHi: -40 });
  assert.equal(dRangeHi.rangeLo, -100);
  assert.equal(dRangeHi.rangeHi, -94);

  // FFT validation and accuracy
  assert.throws(() => dsp.fft(new Float64Array(3), new Float64Array(3), 3), /power of two/);
  const N = 256;
  const bin = 12;
  const sine = new Float64Array(N);
  for (let i = 0; i < N; i++) sine[i] = Math.sin((2 * Math.PI * bin * i) / N);

  // Windows & caching
  const wHann = dsp.windowOf('hann', N);
  const wBlackman = dsp.windowOf('blackman', N);
  const wDome = dsp.windowOf('dome', N);
  assert.equal(dsp.windowOf('unknown', N), wHann);
  assert.ok(wHann.sum > 0 && wBlackman.sum > 0 && wDome.sum > 0);

  // Power & powerDb calibration: full-scale bin-centered sine reads ~0 dB
  const dbMono = dsp.powerDb([sine], N, 'hann');
  assert.ok(Math.abs(dbMono[bin]) < 0.05, `expected ~0 dB at bin ${bin}, got ${dbMono[bin]}`);
  const dbStereo = dsp.powerDb([sine, sine], N, 'blackman');
  assert.ok(Math.abs(dbStereo[bin]) < 0.05);
  const dbEmpty = dsp.powerDb([], N, 'dome');
  assert.equal(dbEmpty[0], 10 * Math.log10(dsp.FLOOR_DB));

  // RMS calibration: full-scale sine reads ~-3.01 dBFS
  const sineRms = dsp.rms([sine]);
  assert.ok(Math.abs(sineRms - (-3.0103)) < 0.05, `expected ~-3.01 dBFS, got ${sineRms}`);
  assert.equal(dsp.rms([]), 10 * Math.log10(dsp.FLOOR_DB));

  // True peak (block FFT 4x upsampling) detects inter-sample peak > 0 dBTP
  // Classic +1, +1, -1, -1 (Fs/4 sine at 45 deg, samples at +/-1.0) has ~+3.01 dBTP inter-sample peak
  const tpN = 128;
  const interSample = new Float32Array(tpN);
  for (let i = 0; i < tpN; i++) interSample[i] = Math.SQRT2 * Math.sin((Math.PI / 2) * i + Math.PI / 4);
  const tpDb = dsp.truePeak([interSample, interSample]);
  assert.ok(tpDb > 2.5, `expected inter-sample peak > +2.5 dBTP, got ${tpDb}`);
  // Odd channel count & small non-power-of-two fallback
  assert.ok(dsp.truePeak([interSample]) > 2.5);
  assert.ok(Math.abs(dsp.truePeak([new Float32Array([-0.5, 0.25, -0.1])]) - (20 * Math.log10(0.5 + 1e-10))) < 1e-4);

  // True peak stream across block boundaries + buffer growth + reset + n=0
  const stream = dsp.truePeakStream();
  assert.equal(stream.push(new Float32Array(0), 0, 0), 0);
  const stereo = new Float32Array(64 * 2);
  for (let i = 0; i < 64; i++) {
    const v = Math.SQRT2 * Math.sin((Math.PI / 2) * i + Math.PI / 4);
    stereo[i * 2] = v;
    stereo[i * 2 + 1] = -v * 0.5;
  }
  const p1 = stream.push(stereo, 32, 0);
  const p2 = stream.push(stereo.subarray(64), 32, 0);
  assert.ok(Math.max(p1, p2) > 1.35, `expected stream true peak > 1.35 linear, got ${Math.max(p1, p2)}`);
  // Growth past initial 2048 buffer
  const big = new Float32Array(2500 * 2);
  big[2000] = 0.8;
  assert.ok(stream.push(big, 2500, 0) >= 0.7);
  stream.reset();
  assert.equal(stream.push(new Float32Array(64 * 2), 64, 0), 0);

  // buildMap & applyMap: covers max-in-column, interpolation (-2), and above-Nyquist (-1)
  const map = dsp.buildMap(40, 256, 48000, 20, 30000);
  const srcBins = new Float64Array(129);
  for (let k = 0; k < srcBins.length; k++) srcBins[k] = -80 + k * 0.5;
  const cols = dsp.applyMap(map, srcBins, new Float64Array(40));
  assert.ok(Number.isFinite(cols[0]));
  assert.ok(Number.isNaN(cols[39])); // above 24 kHz Nyquist

  // Formatters & noteOf & freqTicks
  assert.equal(dsp.fmtDb(-250), `${dsp.MINUS}∞`);
  assert.equal(dsp.fmtDb(-0.01, 1), '0.0');
  assert.equal(dsp.fmtDb(-3.25, 1), `${dsp.MINUS}3.3`);
  assert.equal(dsp.fmtDb(1.5, 1), '+1.5');
  assert.equal(dsp.fmtInt(-42), `${dsp.MINUS}42`);
  assert.equal(dsp.fmtInt(12), '12');
  assert.equal(dsp.fmtHz(44.56), '44.6 Hz');
  assert.equal(dsp.fmtHz(12500), '12 500 Hz');
  assert.equal(dsp.fmtHzShort(1500), '1.5 kHz');
  assert.equal(dsp.fmtHzShort(1250), '1250 Hz');
  assert.equal(dsp.noteOf(0), '');
  assert.equal(dsp.noteOf(1), '');
  assert.equal(dsp.noteOf(440), 'A4 0 ct');
  assert.ok(dsp.noteOf(440 * Math.pow(2, 0.25 / 12)).includes('+25 ct'));
  assert.ok(dsp.noteOf(440 * Math.pow(2, -0.25 / 12)).includes(`${dsp.MINUS}25 ct`));
  const ticks = dsp.freqTicks(1, 20000, 0);
  assert.equal(ticks[0].label, '0');
  assert.equal(ticks[ticks.length - 1].label, '20k');

  // Colours & LUT
  assert.equal(dsp.colorOf('', '#112233'), '#112233');
  assert.equal(dsp.colorOf('#ff0000', '#000'), 'rgba(255, 0, 0, 1.000)');
  assert.deepEqual([...dsp.rgbaOf('rgba(12, 34, 56, 0.5)')], [12, 34, 56, 0.5]);
  assert.deepEqual([...dsp.rgbaOf('rgb(1, 2, 3)')], [1, 2, 3, 1]);
  assert.deepEqual([...dsp.rgbaOf('not-a-color')], [136, 136, 136, 1]);
  assert.equal(dsp.rgba([10, 20, 30, 0.5], 0.5), 'rgba(10, 20, 30, 0.250)');
  const lut = dsp.buildLut([[0, 0, 0], [255, 128, 64]]);
  assert.equal(lut.length, 256);
  assert.equal(lut[0] & 0xff, 0);
  assert.equal(lut[255] & 0xff, 255);

  // Stereo ring buffer
  assert.throws(() => dsp.createRing(6), /power of two/);
  const ring = dsp.createRing(8);
  ring.push(new Float32Array([1, -1, 2, -2, 3, -3]), 3);
  const outL = new Float32Array(6), outR = new Float32Array(6);
  ring.latest(6, outL, outR);
  assert.deepEqual([...outL], [0, 0, 0, 1, 2, 3]);
  assert.deepEqual([...outR], [0, 0, 0, -1, -2, -3]);
  // Overflow > cap keeps only newest `cap` frames
  const over = new Float32Array(20);
  for (let i = 0; i < 10; i++) { over[i * 2] = 10 + i; over[i * 2 + 1] = -(10 + i); }
  ring.push(over, 10);
  assert.equal(ring.total, 13);
  const outL2 = new Float32Array(4), outR2 = new Float32Array(4);
  ring.block(15, 4, outL2, outR2); // 2 frames held (11,12), 2 frames past total -> zero
  assert.deepEqual([...outL2], [18, 19, 0, 0]);
  ring.clear();
  assert.equal(ring.total, 0);
}

// =========================================================================
// 2. app/static/js/audio-bus.js
// =========================================================================
{
  let nowMs = 1000;
  let throwWs = false;
  const sockets = [];
  const timers = new Map();
  let nextTimer = 1;
  class FakeWS {
    constructor(url) {
      if (throwWs) throw new Error('ws blocked');
      this.url = url;
      this.closed = false;
      sockets.push(this);
    }
    close() { this.closed = true; }
  }
  const VEXT = {
    API_BASE: 'http://127.0.0.1:9999',
    token: () => 'tok 1',
    playground: { isPatcher: () => false },
  };
  const errors = [];
  const busCtx = vm.createContext({
    VEXT,
    location: { origin: 'http://127.0.0.1:9999' },
    performance: { now: () => nowMs },
    WebSocket: FakeWS,
    setTimeout: (fn, ms) => { const id = nextTimer++; timers.set(id, { fn, ms }); return id; },
    clearTimeout: (id) => { timers.delete(id); },
    setInterval: (fn, ms) => { const id = nextTimer++; timers.set(id, { fn, ms, interval: true }); return id; },
    clearInterval: (id) => { timers.delete(id); },
    console: { error: (...a) => errors.push(a) },
  });
  busCtx.globalThis = busCtx;
  vm.runInContext(
    fs.readFileSync(path.join(root, 'app/static/js/audio-bus.js'), 'utf8'),
    busCtx,
    { filename: path.join(root, 'app/static/js/audio-bus.js') },
  );
  const RealmAB = vm.runInContext('ArrayBuffer', busCtx);
  const bus = VEXT.audioBus;

  assert.equal(bus.wanted(), false);
  bus.subscribe('not-a-fn');
  assert.equal(bus.wanted(), false);

  const frames = [];
  const statuses = [];
  const offStatus = bus.onStatus((s) => statuses.push(s));
  bus.onStatus('ignored')();
  const sub = (f) => frames.push(f);
  bus.subscribe(sub);
  assert.equal(bus.wanted(), true);
  assert.equal(sockets.length, 1);
  assert.match(sockets[0].url, /^ws:\/\/127\.0\.0\.1:9999\/api\/analysis\/stream\?token=tok%201$/);

  // Status message over WS
  sockets[0].onmessage({ data: 'not json' });
  sockets[0].onmessage({ data: JSON.stringify({ status: { source: 'file', plugin: 'EQ', rate: 48000, bypass: true } }) });
  assert.equal(statuses.at(-1).plugin, 'EQ');
  assert.equal(statuses.at(-1).bypass, true);

  // Binary VXAN frame helper (allocated in audio-bus realm so `instanceof ArrayBuffer` matches)
  function makeVxan({ magic = 0x4e415856, rate = 48000, mode = 1, flags = 1, gen = 2, end = 1024n, n = 4, beforeVal = 0.25, afterVal = 0.5 } = {}) {
    const buf = new RealmAB(32 + n * 16);
    const dv = new DataView(buf);
    dv.setUint32(0, magic, true);
    dv.setUint32(4, rate, true);
    dv.setUint32(8, mode, true);
    dv.setUint32(12, flags, true);
    dv.setUint32(16, gen, true);
    dv.setBigUint64(20, end, true);
    dv.setUint32(28, n, true);
    const b = new Float32Array(buf, 32, n * 2);
    const a = new Float32Array(buf, 32 + n * 8, n * 2);
    b.fill(beforeVal);
    a.fill(afterVal);
    return buf;
  }

  // Invalid binary frames ignored
  sockets[0].onmessage({ data: new ArrayBuffer(8) });
  sockets[0].onmessage({ data: makeVxan({ magic: 1234 }) });
  sockets[0].onmessage({ data: makeVxan({ n: 0 }) });
  assert.equal(frames.length, 0);

  // Valid stereo frame with before + after
  sockets[0].onmessage({ data: makeVxan({ mode: 1, flags: 1 }) });
  assert.equal(frames.length, 1);
  assert.equal(frames[0].source, 'file');
  assert.equal(frames[0].quiet, false);
  assert.equal(frames[0].endFrame, 1024);
  assert.equal(frames[0].run, 'stream:EQ:1:2:48000');

  // Quiet instrument frame (flags=0 -> before is null) + patcher frame (flags=4 -> after is null; flags=12 -> has after)
  sockets[0].onmessage({ data: makeVxan({ mode: 3, flags: 0, beforeVal: 0, afterVal: 0 }) });
  assert.equal(frames.at(-1).before, null);
  assert.equal(frames.at(-1).quiet, true);
  sockets[0].onmessage({ data: makeVxan({ mode: 6, flags: 4 }) });
  assert.equal(frames.at(-1).after, null);
  assert.equal(bus.status().patcher, true);
  sockets[0].onmessage({ data: makeVxan({ mode: 6, flags: 13 }) });
  assert.ok(frames.at(-1).after !== null);

  // Local frames preempt non-patcher stream frames for LOCAL_WINS_MS
  const localAfter = new Float32Array([0.4, -0.4, 0.2, -0.2]);
  bus.pushLocal({ rate: 44100, after: localAfter });
  assert.equal(frames.at(-1).source, 'page');
  assert.equal(frames.at(-1).same, true);
  assert.equal(bus.status().source, 'page');
  const beforeStreamCount = frames.length;
  sockets[0].onmessage({ data: makeVxan({ mode: 1, flags: 1 }) });
  assert.equal(frames.length, beforeStreamCount); // suppressed while local active

  // Rate change or gap bumps localGen; differing before/after -> same=false
  nowMs += 500;
  bus.pushLocal({ rate: 48000, before: new Float32Array([0.1, 0.1, 0.1, 0.1]), after: localAfter });
  assert.equal(frames.at(-1).same, false);
  assert.equal(frames.at(-1).gen, 3);

  // WebSocket onerror + onclose triggers reconnect timer; constructor throw retries too
  sockets[0].onerror();
  assert.equal(sockets[0].closed, true);
  sockets[0].onclose();
  const retryEntry = [...timers.values()].find((t) => !t.interval);
  assert.ok(retryEntry);
  throwWs = true;
  retryEntry.fn(); // hits catch branch and schedules another retry
  throwWs = false;

  // Subscriber / status error isolation
  bus.onStatus(() => { throw new Error('boom'); });
  bus.subscribe(() => { throw new Error('sub boom'); });
  nowMs += 500;
  bus.pushLocal({ rate: 48000, after: new Float32Array([0, 0, 0, 0]) });
  assert.ok(errors.length >= 1);

  offStatus();
  bus.unsubscribe(sub);
  assert.equal(bus.wanted(), true); // second failing subscriber still attached
}

// =========================================================================
// 3. app/static/js/analyzer-tap-worklet.js
// =========================================================================
{
  let Registered = null;
  class AudioWorkletProcessor {
    constructor() {
      this.posted = [];
      this.port = {
        onmessage: null,
        postMessage: (msg, transfer) => this.posted.push({ msg, transfer }),
      };
    }
  }
  runStatic('app/static/js/analyzer-tap-worklet.js', {
    AudioWorkletProcessor,
    registerProcessor(name, cls) { assert.equal(name, 'vext-analyzer-tap'); Registered = cls; },
  });
  const tap = new Registered();
  const block128 = new Float32Array(128).fill(0.5);
  const block128R = new Float32Array(128).fill(-0.25);
  // Idle while off
  assert.equal(tap.process([[block128, block128R], [block128]]), true);
  assert.equal(tap.posted.length, 0);
  // Unrelated message ignored; enabling resets counter
  tap.port.onmessage({ data: { other: 1 } });
  assert.equal(tap.on, false);
  tap.port.onmessage({ data: { on: true } });
  // 8 blocks of 128 = 1024 frames -> posts 1 interleaved stereo message
  for (let i = 0; i < 8; i++) {
    tap.process([[block128, block128R], [block128]]);
  }
  assert.equal(tap.posted.length, 1);
  assert.equal(tap.posted[0].msg.before[0], 0.5);
  assert.equal(tap.posted[0].msg.before[1], -0.25);
  assert.equal(tap.posted[0].msg.after[0], 0.5);
  assert.equal(tap.posted[0].msg.after[1], 0.5); // mono input duplicated to R
  assert.equal(tap.posted[0].transfer.length, 2);
}

// =========================================================================
// 4. app/static/js/signal-player.js
// =========================================================================
{
  const VEXT = {};
  runStatic('app/static/js/signal-player.js', { globalThis: { VEXT }, VEXT, setTimeout, clearTimeout, setInterval, clearInterval });
  const calls = [];
  const states = [];
  const previews = [];
  const errors = [];
  let failNext = false;
  let holdResolve = null;
  const host = {
    async live(patch, wanted) {
      calls.push({ patch, wanted });
      if (holdResolve) {
        const p = new Promise((r) => { holdResolve = r; });
        await p;
      }
      if (failNext) { failNext = false; throw new Error('device busy'); }
      return { on: wanted, patch };
    },
    async liveStatus() {
      return { on: true, preview: { rms: -12 } };
    },
  };
  const player = VEXT.SignalPlayer.create(host, (s) => states.push(s), (p) => previews.push(p), (e) => errors.push(e));

  // Coalesce update during in-flight start
  holdResolve = () => {};
  const startP = player.start({ freq: 440 });
  player.update({ freq: 880 });
  player.update({ freq: 1000 });
  const release = holdResolve;
  holdResolve = null;
  release();
  await startP;
  assert.equal(player.playing(), true);
  assert.equal(player.snapshot().patch.freq, 1000);
  assert.equal(calls.length, 2);

  // Toggle stops
  await player.toggle();
  assert.equal(player.playing(), false);

  // Polling via show(true) / refresh / show(false)
  player.show(true);
  await new Promise((r) => setTimeout(r, 20));
  player.show(false);
  assert.ok(previews.length >= 1);

  // Failure stops device via host.live(null, false) and reports error
  failNext = true;
  await player.start({ freq: 220 });
  assert.equal(player.playing(), false);
  assert.deepEqual(errors, ['device busy']);
  assert.deepEqual(calls.at(-1), { patch: null, wanted: false });

  await player.destroy();
}

// =========================================================================
// 5. app/static/js/startup.js & app/static/js/bubble-mode.js
// =========================================================================
{
  const VEXT = {
    isTauri: () => true,
    startupData: Promise.resolve(),
    toastCalls: [],
    toast(msg, isErr) { this.toastCalls.push({ msg, isErr }); },
  };
  const invoked = [];
  const docEvents = new Map();
  const dispatched = [];
  const document = {
    fonts: { ready: Promise.resolve() },
    querySelectorAll: () => [{ decode: () => Promise.reject(new Error('missing')) }, {}],
    getElementById: (id) => {
      if (id === 'dashboard-root') return { getBoundingClientRect: () => ({ width: 800, height: 600 }) };
      return null;
    },
    addEventListener(name, fn) { (docEvents.get(name) || docEvents.set(name, []).get(name)).push(fn); },
    dispatchEvent(ev) { dispatched.push(ev.type); (docEvents.get(ev.type) || []).forEach((fn) => fn(ev)); },
  };
  const __TAURI__ = {
    core: {
      invoke: async (cmd) => {
        invoked.push(cmd);
        if (cmd === 'startup_complete') return true;
        if (cmd === 'bubble_enter' && invoked.filter((c) => c === 'bubble_enter').length === 2) {
          throw new Error('bubble busy');
        }
        return undefined;
      },
    },
  };
  const ctx = {
    globalThis: { VEXT, __TAURI__ },
    VEXT,
    __TAURI__,
    document,
    Event: class { constructor(type) { this.type = type; } },
    requestAnimationFrame: (fn) => setTimeout(fn, 0),
    setTimeout: (fn) => { fn(); return 1; },
    console: { error() {} },
  };
  // Load startup.js
  runStatic('app/static/js/startup.js', ctx);
  // Load bubble-mode.js with a button
  const btnListeners = {};
  const btn = { hidden: true, disabled: false, addEventListener: (k, fn) => { btnListeners[k] = fn; } };
  const origGet = document.getElementById;
  document.getElementById = (id) => (id === 'bubble-enter' ? btn : origGet(id));
  runStatic('app/static/js/bubble-mode.js', ctx);
  assert.equal(btn.hidden, false);

  // revealStartup completes, dispatches vext:ready, warms bubble_prepare
  await VEXT.revealStartup();
  await VEXT.revealStartup(); // idempotent second call
  assert.deepEqual(invoked.slice(0, 3), ['startup_complete', 'startup_presented', 'bubble_prepare']);
  assert.deepEqual(dispatched, ['vext:ready']);

  // Clicking bubble-enter succeeds then reports error on second click
  await btnListeners.click();
  await btnListeners.click();
  assert.equal(VEXT.toastCalls.length, 1);
  assert.match(VEXT.toastCalls[0].msg, /bubble busy/);
}

console.log('PASS test_js_dsp_and_audio.mjs');
