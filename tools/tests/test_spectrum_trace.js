const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('app/static/js/analyzer.js', 'utf8').replace(/\r\n/g, '\n');
const start = source.indexOf('  function drawTrace('), end = source.indexOf('\n\n  function spectrumView(', start);
assert(start >= 0 && end > start);
const context = vm.createContext({});
vm.runInContext(source.slice(start, end), context);
let strokes = 0, fills = 0;
const g = { beginPath() {}, moveTo() {}, lineTo() {}, closePath() {}, stroke() { strokes++; }, fill() { fills++; } };
context.drawTrace(g, 'before', { px: new Float32Array([-20, -40, -30]), hpx: new Float32Array([0, 0, 0]) },
  { W: 3, H: 100, p: { rangeHi: 0, rangeLo: -100 },
    t: { line: { before: 'green' }, fill: { before: 'green' }, hold: { before: 'red' } }, dpr: 1 });
assert.equal(strokes, 1, 'only the selected spectrum curve is stroked');
assert.equal(fills, 1, 'the curve area is filled once');
console.log('PASS: Spectrum renders one curve per signal');
