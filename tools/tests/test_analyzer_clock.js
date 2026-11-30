// Exercise the actual Analyzer clock across playback, silence, pause and Freeze.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('app/static/js/analyzer.js', 'utf8');
const start = source.indexOf('  function transportPlaying()');
const end = source.indexOf('  const hasBefore', start);
assert(start >= 0 && end > start);
let now = 1000, playing = false, busPlaying = false, sourceKind = 'page';
const c = vm.createContext({
  performance: { now: () => now },
  V: { playground: { playing: () => playing } },
  bus: { status: () => ({ source: sourceKind, playing: busPlaying }) },
  manualFreeze: false, clockSeconds: 0, clockAt: now, clockWasPlaying: false,
});
vm.runInContext(source.slice(start, end), c);
assert.equal(c.analyzerClock().time, 0);
playing = true; c.analyzerClock();
now += 3000;
assert.equal(c.analyzerClock().time, 3, 'clock advances without audio frames');
playing = false; c.analyzerClock();
now += 5000;
assert.equal(c.analyzerClock().time, 3, 'pause preserves the time window');
playing = true; c.analyzerClock();
now += 1000; c.analyzerClock();
c.manualFreeze = true; c.analyzerClock();
now += 2000;
assert.equal(c.analyzerClock().time, 4, 'Freeze stops the clock');
c.manualFreeze = false; sourceKind = 'instrument'; busPlaying = false; c.analyzerClock();
now += 1000;
assert.equal(c.analyzerClock().time, 5, 'instrument clock advances between notes');
c.V.playground.canPlay = () => false;
sourceKind = 'browser'; busPlaying = true; c.analyzerClock();
now += 1000;
assert.equal(c.analyzerClock().time, 6, 'undetectable browser media falls back to audio activity');
busPlaying = false; c.analyzerClock(); now += 1000;
assert.equal(c.analyzerClock().time, 6, 'browser activity fallback stops after the stream stops');
console.log('PASS: analyzer clock advances independently of frames and stops on pause and Freeze');
