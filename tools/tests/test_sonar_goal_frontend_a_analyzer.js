// Characterization tests for the Spectrogram's raster-cache helpers in
// app/static/js/analyzer.js: ensureRasterCache, evictOldColumns and
// mergeColumnLevels. Sonar flagged these as redefined-per-pane closures even
// though none of them touch spectrogramView's own state (pane/ctx/data); they
// were hoisted to module scope so one copy serves every pane. These tests
// load each one directly (wave5_vm) and check its real, isolated behaviour.
const assert = require('node:assert/strict');
const { load } = require('./wave5_vm');

const file = 'app/static/js/analyzer.js';

function test_ensure_raster_cache_allocates_once_and_resizes_on_change() {
  const c = load(file, {}, ['ensureRasterCache']);
  let created = 0;
  const canvas = { width: 0, height: 0, getContext: () => ({ createImageData: (w, h) => { created++; return { width: w, height: h, data: new Uint8ClampedArray(w * h * 4) }; } }) };
  const cache = {};
  const g1 = c.ensureRasterCache(cache, canvas, 10, 4);
  assert.equal(canvas.width, 10);
  assert.equal(canvas.height, 4);
  assert.equal(cache.levels.length, 40);
  assert.equal(cache.row.length, 4);
  assert.equal(cache.pixels.length, 40);
  assert.equal(created, 1);
  assert.ok(g1);

  // Same size again: no reallocation (same backing arrays).
  const levels = cache.levels;
  c.ensureRasterCache(cache, canvas, 10, 4);
  assert.equal(cache.levels, levels);
  assert.equal(created, 1);

  // A new size reallocates.
  c.ensureRasterCache(cache, canvas, 20, 4);
  assert.equal(canvas.width, 20);
  assert.notEqual(cache.levels, levels);
  assert.equal(created, 2);
}

function test_evict_old_columns_only_past_the_cached_oldest_and_window_start() {
  const c = load(file, { clamp: (v, lo, hi) => Math.min(hi, Math.max(lo, v)) }, ['evictOldColumns']);
  const W = 10, H = 2;
  const levels = new Float32Array(W * H).fill(5);
  // oldest not past the cache's own oldest: nothing to evict.
  assert.equal(c.evictOldColumns(levels, W, H, { start: 0, end: 10 }, 10, 2, 2), null);
  // oldest not past the window start either: nothing to evict.
  assert.equal(c.evictOldColumns(levels, W, H, { start: 5, end: 15 }, 10, 4, 0), null);
  // Past both: clears the aged-out columns in every row, reports the dirty range.
  const dirty = c.evictOldColumns(levels, W, H, { start: 0, end: 10 }, 10, 3, 0);
  assert.deepEqual([...dirty], [0, 3]);
  for (let r = 0; r < H; r++) {
    for (let x = 0; x < 3; x++) assert.equal(levels[r * W + x], 0);
    for (let x = 3; x < W; x++) assert.equal(levels[r * W + x], 5);
  }
}

function test_merge_column_levels_takes_the_max_and_skips_non_finite() {
  const c = load(file, {}, ['mergeColumnLevels']);
  const W = 4, H = 2;
  const levels = new Float32Array(W * H).fill(1);
  // Row 0 is the top band (H-1-r), row 1 the bottom; NaN (above Nyquist) leaves its row untouched.
  const row = new Float32Array([3, Number.NaN]);
  c.mergeColumnLevels(levels, row, H, W, 1, 3);
  // r=0 -> value 3 -> base row (H-1-0)=1 -> levels[1*W + x] for x in [1,3)
  assert.deepEqual([...levels.subarray(1 * W + 1, 1 * W + 3)], [3, 3]);
  // r=1 -> NaN -> base row 0 untouched (still the fill value)
  assert.deepEqual([...levels.subarray(0 * W + 1, 0 * W + 3)], [1, 1]);
  // Columns outside [x0, x1) are untouched.
  assert.equal(levels[1 * W + 0], 1);
  assert.equal(levels[1 * W + 3], 1);

  // A lower value never overwrites a higher one already there (max, not last-write).
  const levels2 = new Float32Array(W * H).fill(9);
  c.mergeColumnLevels(levels2, new Float32Array([2, 2]), H, W, 0, W);
  assert.ok([...levels2].every((v) => v === 9));
}

for (const fn of [
  test_ensure_raster_cache_allocates_once_and_resizes_on_change,
  test_evict_old_columns_only_past_the_cached_oldest_and_window_start,
  test_merge_column_levels_takes_the_max_and_skips_non_finite,
]) fn();

console.log('PASS: analyzer.js ensureRasterCache / evictOldColumns / mergeColumnLevels');
