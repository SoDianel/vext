// Exercise production correlation history with blocks slower than its 60 Hz display clock.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Canvas {
  constructor() {
    this.width = 400; this.height = 200; this.strokes = [];
    const canvas = this;
    this.context = new Proxy({
      clearRect() { canvas.strokes = []; },
      beginPath() { this.path = []; },
      moveTo(x, y) { this.path.push(['M', x, y]); },
      lineTo(x, y) { this.path.push(['L', x, y]); },
      stroke() { canvas.strokes.push({ style: this.strokeStyle, path: this.path }); },
    }, { get: (target, key) => key in target ? target[key] : () => {} });
  }
  getContext() { return this.context; }
}
const V = { WaveView: { canvasColor: css => css } };
vm.runInNewContext(fs.readFileSync('app/static/js/analyzer-stereo.js', 'utf8'), {
  window: { VEXT: V }, VEXT: V, performance: { now: () => 0 },
  document: { documentElement: {}, createElement: () => new Canvas() },
  getComputedStyle: () => ({ color: 'rgba(100, 100, 100, 1)', fontFamily: 'sans-serif',
    getPropertyValue: () => 'rgba(190, 20, 20, 1)' }),
});
const rate = 48000;
function block(seconds, value = 0.5) { return new Float32Array(Math.round(seconds * rate) * 2).fill(value); }
function fixture(draw = true) {
  const clock = { time: 0, playing: true };
  const canvas = new Canvas();
  const view = V.AnalyzerViews.get('correlation').create({ canvas }, {
    clock: () => clock, params: () => ({ history: 1, avgTime: 0.3 }),
    signals: () => ['before', 'after'], dpr: () => 1,
    viewport: () => ({ x0: 0, x1: 1, y0: 0, y1: 1 }),
    color: sig => sig === 'after' ? 'rgba(255, 255, 255, 1)' : 'rgba(80, 80, 80, 1)',
  });
  const at = seconds => view.hover(38 + seconds * 352, 120)[0];
  const feed = (time, data, sig = 'after') => {
    clock.time = time;
    view.feed(sig, data, data.length / 2, rate, { time });
    view.draw();
  };
  if (draw) view.draw();
  return { clock, canvas, view, at, feed };
}

const active = fixture();
for (let i = 1; i <= 8; i++) active.feed(i * 0.05, block(0.05));
for (let tick = 1; tick < 24; tick++) {
  assert(active.at((tick + 0.5) / 60).includes('+1.00 (After)'), `active slot ${tick} stays continuous`);
}
let path = active.canvas.strokes.find(s => s.style === 'rgba(255, 255, 255, 1)').path;
assert.equal(path.filter(p => p[0] === 'M').length, 1, 'continuous audio draws one connected trace');
assert(active.at(0.2).includes('— (Before)'), 'one signal cannot fill the other signal’s history');

active.clock.time = 0.6; active.view.draw();
assert(active.at(0.5).includes('— (After)'), 'draws without audio leave real gaps');
active.feed(0.65, block(0.05));
assert(active.at(0.5).includes('— (After)'), 'the next block cannot bridge an uncovered interval');
assert(active.at(0.625).includes('+1.00 (After)'));
path = active.canvas.strokes.find(s => s.style === 'rgba(255, 255, 255, 1)').path;
assert.equal(path.filter(p => p[0] === 'M').length, 2, 'the drawn trace breaks across missing audio');

// Zero samples are gaps even while the exponential correlation sums still retain old energy.
const silence = fixture();
silence.feed(0.1, block(0.1));
const mixed = block(0.1); mixed.fill(0, mixed.length / 2);
silence.feed(0.2, mixed);
assert(silence.at(0.125).includes('+1.00 (After)'));
assert(silence.at(0.185).includes('— (After)'), 'explicit silence is not painted as the averaging tail');
silence.feed(0.3, block(0.1));
assert(silence.at(0.185).includes('— (After)'), 'later audio preserves explicit silent slots');

const delayed = fixture();
delayed.clock.time = 0.4; delayed.view.draw();
delayed.view.feed('after', block(0.05), 2400, rate, { time: 0.3 }); delayed.view.draw();
assert(delayed.at(0.275).includes('+1.00 (After)'), 'late blocks update their timestamped interval');
assert(delayed.at(0.405).includes('— (After)'), 'late blocks do not move to the latest draw slot');
const paused = delayed.at(0.275);
delayed.clock.playing = false;
delayed.view.feed('after', block(0.1, 0), 4800, rate, { time: 0.4 });
delayed.view.reset(false); delayed.view.draw();
assert.equal(delayed.at(0.275), paused, 'pause and soft resets preserve the trace');
const snapshot = delayed.view.snapshot(['after'], 400, 200);
assert(snapshot.strokes.some(s => s.path.length > 2), 'snapshot retains the paused trace');
delayed.view.reset(); delayed.view.draw();
assert(delayed.at(0.005).includes('— (After)'), 'hard reset clears the trace');

const replay = fixture(false); replay.clock.playing = false;
replay.view.feed('after', block(0.1), 4800, rate, { replay: true }); replay.view.draw();
assert(replay.at(0.025).includes('+1.00 (After)'), 'paused replay remains available');

const page = fixture();
page.feed(0.95, block(0.95)); page.feed(1.05, block(0.1));
assert(page.at(0.025).includes('+1.00 (After)'), 'blocks crossing a page boundary fill the new page');
assert(page.at(0.2).includes('no data yet'), 'page rollover leaves future slots empty');

// A non-integral callback/clock ratio must not produce periodic holes either.
const oddRate = fixture();
const oddFrames = new Float32Array(2048 * 2).fill(0.25);
for (let i = 1; i <= 10; i++) {
  oddRate.clock.time = i * 2048 / 44100;
  oddRate.view.feed('after', oddFrames, 2048, 44100, { time: oddRate.clock.time });
  oddRate.view.draw();
}
for (let tick = 1; tick < 27; tick++) {
  assert(oddRate.at((tick + 0.5) / 60).includes('+1.00 (After)'), `44.1 kHz slot ${tick} stays continuous`);
}
const maths = fixture(), signal = block(0.1);
for (let i = 0; i < signal.length / 2; i++) {
  signal[2 * i] = Math.sin(i / 8);
  signal[2 * i + 1] = Math.sin(i / 8 + 0.8);
}
const m = V.AnalyzerStereo._math, expected = m.newAcc();
m.accumulate(expected, signal, signal.length / 2, m.decayFor(rate, 0.3), null);
maths.feed(0.1, signal);
assert(maths.at(0.105).includes(`${m.fmtR(m.corr(expected))} (After)`), 'timed sampling preserves the exponential correlation calculation');

active.clock.time = 100; active.view.draw();
active.feed(100.05, block(0.05));
assert(active.at(0.025).includes('+1.00 (After)'), 'a long transport gap keeps bounded history and resumes on the current page');
console.log('PASS: correlation draws continuous active blocks and preserves silent gaps, timestamp placement, pause, replay, and page rollover');
