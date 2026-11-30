// Characterization tests for small helpers extracted out of two other
// complexity findings in this Sonar goal:
//  - analyzer-timeline.js draw(): emptyMessageFor / resolveActiveSelection
//  - playground-wave.js drawPane(): clampSample / drawPeakColumns / drawSampleLine
// Loaded directly (wave5_vm) so these run as the real production code.
const assert = require('node:assert/strict');
const { load, plain } = require('./wave5_vm');

// ---------------------------------------------------------------------------
// analyzer-timeline.js
// ---------------------------------------------------------------------------
{
  const file = 'app/static/js/analyzer-timeline.js';
  const c = load(file, {}, ['emptyMessageFor', 'resolveActiveSelection']);

  assert.equal(c.emptyMessageFor(null, false), '', 'no state yet: no message');
  assert.equal(c.emptyMessageFor({ kind: 'file' }, true), '', 'something to show: no message');
  assert.match(c.emptyMessageFor({ kind: 'file' }, false), /Open an audio file/);
  assert.match(c.emptyMessageFor({ kind: 'browser' }, false), /Play something in the Playground's browser/);

  assert.deepEqual(plain(c.resolveActiveSelection({ moved: true, a: 1, b: 2 }, true, { sel: { a: 9, b: 9 } })), { a: 1, b: 2 }, 'a drag in progress previews its own range');
  assert.deepEqual(plain(c.resolveActiveSelection(null, true, { sel: { a: 3, b: 4 } })), { a: 3, b: 4 }, 'otherwise the transport selection, while something plays');
  assert.equal(c.resolveActiveSelection(null, false, { sel: { a: 3, b: 4 } }), null, 'nothing to select while empty');
  assert.equal(c.resolveActiveSelection({ moved: false, a: 1, b: 2 }, true, { sel: { a: 3, b: 4 } }).a, 3, 'an unmoved press is not a selection preview');
}

// ---------------------------------------------------------------------------
// playground-wave.js
// ---------------------------------------------------------------------------
{
  const file = 'app/static/js/playground-wave.js';
  // view.span and DOT_PX are closure/module state in the real file (not parameters of
  // drawSampleLine); wave5_vm loads only the named declarations, so supply them directly.
  const c = load(file, { view: { span: 1 }, DOT_PX: 4 }, ['clampSample', 'drawPeakColumns', 'drawSampleLine']);

  assert.equal(c.clampSample(0.4), 0.4);
  assert.equal(c.clampSample(1.5), 1);
  assert.equal(c.clampSample(-2), -1);

  function fakeCtx() {
    const rects = [];
    const arcs = [];
    return {
      rects, arcs,
      fillRect(x, y, w, h) { rects.push({ x, y, w, h }); },
      beginPath() {}, moveTo() {}, lineTo() {}, stroke() {}, fill() {},
      arc(x, y) { arcs.push({ x, y }); },
      set lineWidth(v) { this._lineWidth = v; },
    };
  }

  // drawPeakColumns: one min/max column per sample (mono, two samples); fillRect's (x, top,
  // width, height) matches the clamped extrema around the lane's centre line.
  {
    const ctx = fakeCtx();
    const d = { start: 0, end: 2, count: 2, channels: 1, arr: Float32Array.from([-0.5, 0.5, -1, 0.25]) };
    const toX = (frame) => frame * 10; // 0 -> 0, 1 -> 10, 2 -> 20
    c.drawPeakColumns(ctx, d, toX, 100, 40, 200);
    assert.deepEqual(ctx.rects, [
      { x: 0, y: -30, w: 10, h: 100 },
      { x: 10, y: -5, w: 10, h: 125 },
    ]);
  }

  // Columns entirely outside the canvas (x1 < 0 or x0 > W) are skipped.
  {
    const ctx = fakeCtx();
    const d = { start: 0, end: 1, count: 1, channels: 1, arr: Float32Array.from([-1, 1]) };
    const toX = () => -50; // always off the left edge
    c.drawPeakColumns(ctx, d, toX, 100, 40, 200);
    assert.equal(ctx.rects.length, 0);
  }

  // drawSampleLine: zoomed out (samples much closer than DOT_PX*dpr apart) draws the line
  // only, no per-sample dots.
  {
    const ctx = fakeCtx();
    const d = { start: 0, count: 4, channels: 1, rate: 48000, arr: Float32Array.from([0, 0.5, -0.5, 0.2]) };
    const toX = (frame) => frame;
    c.drawSampleLine(ctx, d, toX, 100, 40, 10, 1); // W=10, dpr=1 -> step << DOT_PX
    assert.equal(ctx.arcs.length, 0, 'too close together for dots');
  }

  // Zoomed in (one sample every 20+ px) draws a dot per visible sample too.
  {
    const ctx = fakeCtx();
    const d = { start: 0, count: 4, channels: 1, rate: 48000, arr: Float32Array.from([0, 0.5, -0.5, 0.2]) };
    const toX = (frame) => frame * 2;
    c.view.span = 0.0001; // W / (span * rate) = 100 / 4.8 ~= 20.8 px/sample: well past the dot threshold
    c.drawSampleLine(ctx, d, toX, 100, 40, 100, 1);
    assert.equal(ctx.arcs.length, 4, 'one dot per sample once far enough apart');
  }
}

console.log('PASS: analyzer-timeline.js / playground-wave.js extracted helpers');
