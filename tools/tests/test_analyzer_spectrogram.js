// Run the production view with real DSP and inspect its captured FFTs without a browser.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { performance } = require('node:perf_hooks');
class Element {
  constructor() { this.listeners = {}; this.classList = { toggle() {} }; this.children = []; }
  append(child) { this.children.push(child); }
  addEventListener(type, fn) { this.listeners[type] = fn; }
  remove() {}
}
class Canvas extends Element {
  constructor() {
    super(); this.width = this.clientWidth = 800; this.height = this.clientHeight = 400;
    this.context = new Proxy({
      createImageData: (w, h) => ({ width: w, height: h, data: new Uint8ClampedArray(w * h * 4) }),
      measureText: text => ({ width: text.length * 6 }),
    }, { get: (obj, key) => key in obj ? obj[key] : () => {} });
  }
  getContext() { return this.context; }
}
const document = { createElement: tag => tag === 'canvas' ? new Canvas() : new Element() };
const V = {}, context = vm.createContext({ window: { VEXT: V }, VEXT: V, document });
vm.runInContext(fs.readFileSync('app/static/js/analyzer-dsp.js', 'utf8'), context);
const source = fs.readFileSync('app/static/js/analyzer.js', 'utf8');
// ensureRasterCache/evictOldColumns/mergeColumnLevels sit at module scope just above
// spectrogramView (they take every dependency as a parameter, so Sonar wants them out of the
// per-pane closure); pull them into the slice too so the view's raster path still resolves.
const a = source.indexOf('  function ensureRasterCache('), b = source.indexOf("  Views.register('spectrogram'", a);
Object.assign(context, { D: V.AnalyzerDSP, RING: 32768, SLICE: 8192, MAX_COL_RATE: 60, FLOOR: 1e-20,
  MINUS: V.AnalyzerDSP.MINUS, SIGS: ['before', 'after'], SIG_LABEL: { before: 'Before', after: 'After' },
  fminOf: p => Math.max(1, p.freqLo), fhiOf: p => p.freqHi });
// Keep this hot-path helper in the production VM's realm; crossing VM contexts for every
// bin/pixel would measure test instrumentation overhead instead of browser rendering cost.
vm.runInContext('function clamp(v, lo, hi) { return v < lo ? lo : v > hi ? hi : v; }', context);
vm.runInContext(source.slice(a, b).replace(/    return \{\r?\n      feed\(/, '    globalThis.inspect = { data, raster, windowOf };\n    return {\n      feed('), context);
assert(context.spectrogramView);
const params = { ...V.AnalyzerDSP.DEFAULTS, history: 1, block: 2048, freqLo: 0, freqHi: 30000 };
const clock = { time: 0, playing: true }, viewport = { x0: 0, x1: 1, y0: 0, y1: 1 };
const theme = { version: 1, lut: Uint32Array.from({ length: 256 }, (_, i) => i), floor0: '#000', grid: '#333', text: '#fff', line: {} };
const ctx = { params: () => params, clock: () => clock, viewport: () => viewport, signals: () => ['after'],
  theme: () => theme, dpr: () => 1, setViewport: v => Object.assign(viewport, v) };
const pane = { canvas: new Canvas(), el: new Element() }, view = context.spectrogramView(pane, ctx);
const sine = (n, rate, freq = 1000) => Float32Array.from({ length: 2 * n }, (_, i) => Math.sin(2 * Math.PI * freq * Math.floor(i / 2) / rate));
const frame = sine(4800, 48000);
for (let packet = 1; packet <= 8; packet++) { clock.time = packet / 10; view.feed('after', frame, 4800, 48000, { time: clock.time }); }
view.draw();
const d = context.inspect.data.after;
assert(d.columns.length >= 35, 'audio packets supply all analysis hops rather than isolated final columns');
for (let i = 1; i < d.columns.length; i++) assert(Math.abs(d.columns[i].start - d.columns[i - 1].end) < 1e-7, 'contiguous audio has no blank time stripes');
view.reset(true);
for (let packet = 1; packet <= 8; packet++) {
  clock.time = packet / 10 + (packet % 2 ? .008 : -.008);
  view.feed('after', frame, 4800, 48000, { time: clock.time });
}
for (let i = 1; i < d.columns.length; i++) assert(Math.abs(d.columns[i].start - d.columns[i - 1].end) < 1e-7, 'packet delivery jitter never creates false stripes');
view.reset(true);
for (let packet = 1; packet <= 8; packet++) {
  clock.time = packet / 10 + (packet % 2 ? .08 : -.02);
  view.feed('after', frame, 4800, 48000, { time: clock.time, endFrame: packet * 4800 });
}
for (let i = 1; i < d.columns.length; i++) assert(Math.abs(d.columns[i].start - d.columns[i - 1].end) < 1e-7, 'absolute sample positions survive severe delivery jitter');
const endBeforeLoss = d.columns.at(-1).end;
view.feed('after', frame, 4800, 48000, { time: clock.time, endFrame: 10 * 4800 });
assert(d.columns.at(-1).start - endBeforeLoss >= .099, 'a missing packet leaves a real gap even if delivered together');
const retained = d.columns.slice(), saved = Buffer.from(retained[10].bins.buffer).toString('hex');
for (const edit of [{ freqLo: 500, freqHi: 1500 }, { rangeLo: -110, rangeHi: 10 }, { block: 8192, window: 'blackman' },
  { spectrogramDetail: 'ultra' }, { history: 2 }, { freqLo: 0, freqHi: 30000 }]) {
  Object.assign(params, edit); view.draw();
  assert.equal(d.columns.length, retained.length, 'view and analysis settings preserve captured columns');
  assert.equal(d.columns[10], retained[10]);
  assert.equal(Buffer.from(d.columns[10].bins.buffer).toString('hex'), saved, 'absolute dB data remains intact');
}
clock.time = 2; view.feed('after', frame, 4800, 48000, { time: clock.time }); view.draw();
assert(d.columns.some((col, i) => i > 0 && col.start - d.columns[i - 1].end > .4), 'a genuine missing interval remains a gap');
const beforeReset = d.columns.length;
view.reset(false); view.draw(); assert.equal(d.columns.length, beforeReset, 'stream stutters retain history');
assert.equal(pane.el.children.length, 1, 'only the Live button is added; the crystal X scrollbar handles history');
Object.assign(viewport, { x0: .1, x1: .5 }); view.draw();
const frozen = { ...context.inspect.windowOf() };
clock.time = 2.4; view.draw();
assert.deepEqual({ ...context.inspect.windowOf() }, frozen, 'an inspected historical range stays fixed as the clock moves');
pane.el.children[0].listeners.click(); assert.equal(viewport.x1, 1); assert.equal(viewport.x0, 0);
assert(context.inspect.windowOf().live, 'Live returns to the current page');
const oldSpan = context.inspect.windowOf().end - context.inspect.windowOf().start;
viewport.x0 = .9; view.draw();
assert(context.inspect.windowOf().end - context.inspect.windowOf().start < oldSpan, 'the crystal scrollbar zooms live time');

// Very small transport packets must neither trigger one FFT each nor fill a genuine gap.
view.reset(true); Object.assign(params, { history: 1, block: 8192, spectrogramDetail: 'standard' });
for (let packet = 1; packet <= 100; packet++) {
  clock.time = packet * 128 / 48000;
  view.feed('after', sine(128, 48000), 128, 48000, { time: clock.time });
}
const small = context.inspect.data.after;
assert(small.columns.length <= 5, 'sub-hop transport tails do not create extra FFTs');
const gapEnd = small.columns.at(-1).end;
clock.time += 1;
view.feed('after', sine(128, 48000), 128, 48000, { time: clock.time });
assert.equal(small.columns.at(-2).end, gapEnd, 'a short packet after a gap never extends the old FFT across the gap');
assert(small.columns.at(-1).start - gapEnd > .9);

// Frequency changes reconstruct rows from original bins, including content hidden while recording.
view.reset(true); clock.time = .2;
Object.assign(params, { freqLo: 20, freqHi: 1000, block: 8192, history: 1 });
Object.assign(viewport, { x0: 0, x1: 1, y0: 0, y1: 1 });
view.feed('after', sine(9600, 96000, 28000), 9600, 96000, { time: .2 });
const hf = context.inspect.data.after.columns.at(-1);
const bin = Math.round(28000 * hf.block / hf.rate);
assert(-200 + hf.bins[bin] * .01 > -3, '28 kHz is captured even with the visible frequency limit at 1 kHz');
Object.assign(params, { freqLo: 27000, freqHi: 29000 }); view.draw();
assert(context.inspect.raster.after.maps.size > 0, 'the zoomed frequency view is reconstructed from FFT bins');
view.feed('after', sine(4800, 48000), 4800, 48000, { time: .3 });
view.draw();
const maps = [...context.inspect.raster.after.maps.values()];
assert(maps.some(map => [...map.k1].every(k => k === -1)), 'frequencies above a column’s Nyquist remain empty');

// Exercise memory eviction with cheap deterministic FFT powers; the production DSP was used
// above and is restored for the independent split/Ultra performance diagnostic below.
view.reset(true); Object.assign(params, { spectrogramDetail: 'ultra', block: 8192, history: 20, freqLo: 0, freqHi: 30000 });
const burst = sine(48000, 48000);
const productionPower = V.AnalyzerDSP.power;
V.AnalyzerDSP.power = (_channels, _n, _window, out) => out.fill(1);
for (let second = 1; second <= 80; second++) { clock.time = second; view.feed('after', burst, 48000, 48000, { time: second }); }
V.AnalyzerDSP.power = productionPower;
const bounded = context.inspect.data.after;
assert(bounded.bytes <= 24 * 1024 * 1024, 'FFT storage is bounded independently of capture duration and settings');
assert(bounded.columns[0].start > 0, 'oldest FFT columns are released when the budget is reached');
const drawStart = performance.now(); view.draw(); const fullDrawMs = performance.now() - drawStart;
const image = context.inspect.raster.after.image, levels = context.inspect.raster.after.levels;
const cachedStart = performance.now(); view.draw(); const cachedMs = performance.now() - cachedStart;
assert.equal(context.inspect.raster.after.image, image, 'image storage is reused across draws');
assert.equal(context.inspect.raster.after.levels, levels, 'level storage is reused across draws');
assert(context.inspect.raster.after.maps.size <= 12);
view.reset(true); pane.canvas.width = 2048; pane.canvas.height = 2048; ctx.signals = () => ['before', 'after'];
const packet = sine(1600, 48000), feedTimes = [], drawTimes = [];
for (let tick = 1; tick <= 90; tick++) {
  clock.time = tick / 30;
  const feedStart = performance.now();
  for (const sig of ['before', 'after']) view.feed(sig, packet, 1600, 48000, { time: clock.time });
  feedTimes.push(performance.now() - feedStart);
  const start = performance.now(); view.draw(); if (tick > 1) drawTimes.push(performance.now() - start);
}
const mean = xs => xs.reduce((a, b) => a + b, 0) / xs.length;
assert(context.inspect.data.after.columns.length <= 145, '8192/Ultra limits FFT overlap to eight');
console.log(`PASS: spectrogram continuity, retained settings, full-band capture, Nyquist, history and memory; full 20s render ${fullDrawMs.toFixed(1)} ms, cached ${cachedMs.toFixed(1)} ms; split 8192/Ultra at 2048×2048: mean feed ${mean(feedTimes).toFixed(1)} ms, incremental render ${mean(drawTimes).toFixed(1)} ms, max ${Math.max(...drawTimes).toFixed(1)} ms`);
