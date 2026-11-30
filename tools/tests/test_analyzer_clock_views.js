// The production time views must advance without audio and retain their data while paused.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor() { this.children = new Map(); this.listeners = {}; this.classList = { toggle() {} }; }
  append() {}
  remove() {}
  querySelector(key) { if (!this.children.has(key)) this.children.set(key, new Element()); return this.children.get(key); }
  addEventListener(type, fn) { this.listeners[type] = fn; }
}
class Canvas extends Element {
  constructor() {
    super(); this.width = this.clientWidth = 400; this.height = this.clientHeight = 200;
    const calls = this.calls = [];
    this.context = new Proxy({
      createImageData(w, h) { return { width: w, height: h, data: new Uint8ClampedArray(w * h * 4) }; },
      measureText(text) { return { width: text.length * 6 }; },
      fillRect(x, y, w, h) { calls.push({ kind: 'fill', style: this.fillStyle, x, y, w, h }); },
      putImageData(data, x) { calls.push({ kind: 'column', x }); },
      drawImage() {},
    }, { get(target, key) { return key in target ? target[key] : () => {}; } });
  }
  getContext() { return this.context; }
}
const document = { createElement: tag => tag === 'canvas' ? new Canvas() : new Element(), documentElement: {} };
const V = { WaveView: { canvasColor: css => css } };
const sandbox = vm.createContext({ window: { VEXT: V }, VEXT: V, document, performance: { now: () => 1000 },
  getComputedStyle: () => ({ color: 'rgba(100, 100, 100, 1)', fontFamily: 'sans-serif', getPropertyValue: () => 'rgba(190, 20, 20, 1)' }) });
vm.runInContext(fs.readFileSync('app/static/js/analyzer-dsp.js', 'utf8'), sandbox);
vm.runInContext(fs.readFileSync('app/static/js/analyzer-stereo.js', 'utf8'), sandbox);
const source = fs.readFileSync('app/static/js/analyzer.js', 'utf8');
// ensureRasterCache/evictOldColumns/mergeColumnLevels sit at module scope just above
// spectrogramView (they take every dependency as a parameter, so Sonar wants them out of the
// per-pane closure); pull them into the slice too so the view's raster path still resolves.
const start = source.indexOf('  function ensureRasterCache(');
const end = source.indexOf("  Views.register('spectrogram'", start);
assert(start > 0 && end > start);
Object.assign(sandbox, { D: V.AnalyzerDSP, SIGS: ['before', 'after'], SIG_LABEL: { before: 'Before', after: 'After' },
  RING: 32768, SLICE: 8192, MAX_COL_RATE: 60, FLOOR: 1e-20, MINUS: V.AnalyzerDSP.MINUS,
  clamp: (v, lo, hi) => Math.min(hi, Math.max(lo, v)), fminOf: p => p.freqLo, fhiOf: p => p.freqHi });
vm.runInContext(source.slice(start, end), sandbox);
const clock = { time: 0, playing: true };
const params = { ...V.AnalyzerDSP.DEFAULTS, history: 1, block: 256, rangeLo: -100, rangeHi: 0 };
const theme = { version: 1, lut: new Uint32Array(256), floor0: '#000', floor: '#000', text: '#fff', grid: '#333', line: { before: '#aaa', after: '#fff' } };
const ctx = { params: () => params, signals: () => ['after'], clock: () => clock,
  dpr: () => 1, viewport: () => ({ x0: 0, x1: 1, y0: 0, y1: 1 }), theme: () => theme, color: () => 'rgba(255, 255, 255, 1)' };
const frames = new Float32Array(512);
for (let i = 0; i < 256; i++) frames[2 * i] = frames[2 * i + 1] = Math.sin(2 * Math.PI * 1000 * i / 48000);

const canvas = new Canvas(), pane = { canvas, el: new Element() };
const spectrogram = sandbox.spectrogramView(pane, ctx);
spectrogram.draw();
clock.time = 0.4; canvas.calls.length = 0; spectrogram.draw();
assert(canvas.calls.some(c => c.kind === 'fill' && c.h === 200 && c.w === 1 && Math.abs(c.x - 160) < 1), 'spectrogram playhead advances before its first audio');
spectrogram.feed('after', frames, 256, 48000);
assert(spectrogram.hover(160, 100)[0].includes('dB'), 'first audio lands at the advancing playhead');
assert(spectrogram.hover(320, 100)[0].includes('no data yet'));
clock.time = 0.8; spectrogram.draw();
assert(spectrogram.hover(160, 100)[0].includes('dB'), 'existing columns remain in place as time advances');
clock.playing = false;
const paused = spectrogram.hover(160, 100)[0];
spectrogram.reset(false); spectrogram.draw();
assert.equal(spectrogram.hover(160, 100)[0], paused, 'soft resets and paused redraws preserve the picture');
clock.playing = true; clock.time = 1.1; spectrogram.draw();
assert(spectrogram.hover(40, 100)[0].includes('floor'), 'a new page contains gaps until more signal arrives');
assert(spectrogram.hover(300, 100)[0].includes('no data yet'));
canvas.width = canvas.clientWidth = 32;
spectrogram.draw(); spectrogram.feed('after', frames, 256, 48000); spectrogram.draw();
assert(spectrogram.hover(3.2, 100)[0].includes('dB'), 'resizing retains the clock position and places incoming audio there');

clock.playing = false;
const replayed = sandbox.spectrogramView({ canvas: new Canvas(), el: new Element() }, ctx);
const replayFrames = new Float32Array(9600);
for (let i = 0; i < replayFrames.length; i++) replayFrames[i] = Math.sin(i / 8);
replayed.feed('after', replayFrames, 4800, 48000, { replay: true }); replayed.draw();
assert(replayed.hover(10, 100)[0].includes('dB'), 'replay remains inspectable when changing view while paused');
clock.playing = true;

clock.time = 0;
const correlation = V.AnalyzerViews.get('correlation').create({ canvas: new Canvas() }, ctx);
correlation.draw();
clock.time = 0.4; correlation.draw();
// Correlation's plot spans x=38..390 and y=96..178 at this pane size.
const corrX = fraction => 38 + fraction * 352;
correlation.feed('after', frames, 256, 48000); correlation.draw();
assert(correlation.hover(corrX(0.401), 120)[0].includes('+1.00'), 'correlation signal is painted at current page time');
assert(correlation.hover(corrX(0.8), 120)[0].includes('no data yet'));
clock.time = 0.8; correlation.draw();
assert(correlation.hover(corrX(0.401), 120)[0].includes('+1.00'), 'correlation trace stays fixed while the playhead advances');
clock.playing = false;
const corrPaused = correlation.hover(corrX(0.401), 120)[0];
correlation.reset(false); correlation.draw();
assert.equal(correlation.hover(corrX(0.401), 120)[0], corrPaused);
clock.playing = true; clock.time = 1.1; correlation.draw();
assert(correlation.hover(corrX(0.4), 120)[0].includes('no data yet'), 'correlation also advances to a new fixed page');
console.log('PASS: spectrogram and correlation use transport time, preserve paused data, and leave gaps without audio');
