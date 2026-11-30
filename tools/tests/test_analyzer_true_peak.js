const assert = require('node:assert/strict');
const vm = require('node:vm');
const { source } = require('./wave5_vm');
const VEXT = {};
const c = vm.createContext({ window: { VEXT }, VEXT });
vm.runInContext(source('app/static/js/analyzer-dsp.js'), c);
const peak = VEXT.AnalyzerDSP.truePeak;
// Independent slow Fourier interpolation oracle: each real channel separately,
// no packed stereo transform, scratch cache, FFT or zero-padded spectrum.
function reference(chans) {
  const n = chans[0]?.length || 0;
  let maximum = 0;
  for (const samples of chans) {
    for (const x of samples) maximum = Math.max(maximum, Math.abs(x));
    if (n < 16 || (n & (n - 1))) continue;
    const spectrum = Array.from({ length: n / 2 + 1 }, (_, k) => {
      let re = 0, im = 0;
      for (let j = 0; j < n; j++) { re += samples[j] * Math.cos(2 * Math.PI * k * j / n); im -= samples[j] * Math.sin(2 * Math.PI * k * j / n); }
      return { re, im };
    });
    for (let j = n / 4; j < 4 * n - n / 4; j++) {
      const t = j / 4;
      let y = spectrum[0].re + spectrum[n / 2].re * Math.cos(Math.PI * t);
      for (let k = 1; k < n / 2; k++) y += 2 * (spectrum[k].re * Math.cos(2 * Math.PI * k * t / n) - spectrum[k].im * Math.sin(2 * Math.PI * k * t / n));
      maximum = Math.max(maximum, Math.abs(y / n));
    }
  }
  return 20 * Math.log10(maximum + 1e-10);
}
function check(chans, label) {
  const original = chans.map(samples => [...samples]);
  const expected = reference(chans);
  assert(Math.abs(peak(chans) - expected) < 1e-7, label);
  assert.deepEqual(chans.map(samples => [...samples]), original, 'truePeak does not mutate caller samples');
}
check([], 'no channels'); check([new Float32Array(16)], 'silence');
check([Float32Array.from([-0.8, 0.2, -0.1])], 'short blocks use sample peak');
check([Float32Array.from({ length: 20 }, (_, i) => Math.sin(i))], 'non-power-of-two blocks use sample peak');
for (const n of [16, 32, 64]) {
  const a = Float32Array.from({ length: n }, (_, j) => 0.7 * Math.cos(2 * Math.PI * 3 * j / n + 0.37));
  const b = Float32Array.from({ length: n }, (_, j) => 0.3 + 0.9 * Math.sin(2 * Math.PI * 5 * j / n + 0.71));
  const nyquist = Float32Array.from({ length: n }, (_, j) => j % 2 ? -0.6 : 0.6);
  check([a], 'odd channel count'); check([a, b], 'packed independent channels'); check([a, b, nyquist], 'multiple channel pairs and Nyquist');
  check([nyquist, a], 'Nyquist in first packed channel');
  const edge = new Float32Array(n); edge[0] = 1; edge[n - 1] = -0.5;
  check([edge], 'sample peak includes edges, interpolated peak excludes outer 1/16');
  if (n === 64) assert(peak([a]) > 20 * Math.log10(Math.max(...a.map(Math.abs)) + 1e-10), 'inter-sample maximum is measured');
}
check([new Float32Array(16)], 'cached work buffers are cleared after louder stereo/odd-channel blocks');
console.log('PASS: true peak agrees with independent Fourier interpolation across packed channels and edge cases');
