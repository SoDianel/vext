// Exercise the production viewport and keyboard handlers without audio or native plugins.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('app/static/js/analyzer.js', 'utf8');
function extract(start, end) {
  const a = source.indexOf(start), b = source.indexOf(end, a);
  assert(a >= 0 && b > a);
  return source.slice(a, b);
}
class Element {
  constructor(bar = false) { this.listeners = new Map(); this.children = new Map(); this.style = {}; this.dataset = {}; this.bar = bar; this.hidden = true; }
  querySelector(selector) {
    if (!this.children.has(selector)) this.children.set(selector, new Element(this.bar || selector.startsWith('.an-cbar')));
    return this.children.get(selector);
  }
  addEventListener(type, handler) { this.listeners.set(type, handler); }
  emit(type, data = {}) {
    const e = { target: this, clientX: 200, clientY: 100, pointerId: 1, button: 0,
      deltaX: 0, deltaY: 0, deltaMode: 0, defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; }, stopPropagation() {}, ...data };
    this.listeners.get(type)?.(e);
    return e;
  }
  closest(selector) { return selector === '.an-cbar' && this.bar ? this : null; }
  contains(target) { return target === this; }
  matches() { return false; }
  getBoundingClientRect() { return { left: 0, top: 0, width: 400, height: 200 }; }
  setPointerCapture() {}
}
const p = { el: new Element(), canvas: new Element(), viewport: { x0: 0, x1: 1, y0: 0, y1: 1 } };
const c = vm.createContext({ Element, p, dirty: false, kick() {}, clamp: (n, lo, hi) => Math.min(hi, Math.max(lo, n)), performance: { now: () => 1000 },
  shown: true, panes: [p], hover: null, setwin: { open: false }, document: {},
  els: { capMenu: { hidden: true }, colorsMenu: { hidden: true }, helpMenu: { hidden: true } }, V: {} });
vm.runInContext(extract('  function wireViewport(p)', '\n  function ensurePanes()'), c);
c.wireViewport(p);
const wheel = data => p.el.emit('wheel', { target: p.canvas, ...data });
const span = axis => p.viewport[axis + '1'] - p.viewport[axis + '0'];
wheel({ deltaY: -100, altKey: true });
assert(span('y') < 1); assert.equal(span('x'), 1);
const vertical = span('y');
wheel({ deltaY: -100, ctrlKey: true });
assert(span('x') < 1); assert.equal(span('y'), vertical);
let y = p.viewport.y0;
assert(wheel({ deltaY: 100 }).defaultPrevented);
assert(p.viewport.y0 > y, 'ordinary wheel pans after Alt zoom');
const bar = p.el.querySelector('.an-cbar-y'), thumb = bar.querySelector('.an-cbar-thumb');
y = p.viewport.y0;
assert(p.el.emit('wheel', { target: thumb, deltaY: -100 }).defaultPrevented);
assert(p.viewport.y0 < y, 'wheel over a scrollbar remains in the viewport');
const control = new Element(), before = { ...p.viewport };
assert.equal(p.el.emit('wheel', { target: control, deltaY: -100, altKey: true }).defaultPrevented, false);
assert.deepEqual(p.viewport, before, 'settings inputs retain their wheel behaviour');
wheel({ deltaX: 100 });
assert(p.viewport.x0 > before.x0, 'horizontal trackpad input pans horizontally');
const current = { ...p.viewport };
wheel({ deltaY: NaN, altKey: true });
assert.deepEqual(p.viewport, current, 'invalid wheel input cannot poison the viewport');

// An interrupted drag must not resume when the pointer returns from another window.
const box = p.el.querySelector('.an-zoom-box');
p.canvas.emit('pointerdown');
p.canvas.emit('pointermove', { clientX: 280 });
assert.equal(box.hidden, false);
p.canvas.emit('lostpointercapture');
assert.equal(box.hidden, true);
p.canvas.emit('pointerup', { clientX: 350 });
assert.deepEqual(p.viewport, current);
thumb.emit('pointerdown');
const track = bar.querySelector('.an-cbar-track');
track.emit('lostpointercapture');
track.emit('pointermove', { clientY: 180 });
assert.deepEqual(p.viewport, current);

vm.runInContext(extract('  function spaceIsOurs(e)', '\n  function onDocPointer(e)'), c);
function key(type, data) {
  const e = { key: '', target: p.el, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...data };
  c[type](e); return e;
}
assert(key('onKeyDown', { key: 'Alt' }).defaultPrevented, 'Alt must not activate native menu focus');
assert(key('onKeyUp', { key: 'Alt' }).defaultPrevented, 'Alt release must not activate native menu focus');
const previous = span('x');
assert(key('onKeyDown', { key: '+', ctrlKey: true }).defaultPrevented);
assert(span('x') < previous, 'zoom shortcut still works after Alt release');
c.shown = false;
assert.equal(key('onKeyDown', { key: 'Alt' }).defaultPrevented, false);
assert.equal(key('onKeyUp', { key: 'Alt' }).defaultPrevented, false);
console.log('PASS: Analyzer modifier wheel, scrollbar wheel, shortcuts, and interrupted drags');

// Every zoom entry point preserves the Imager's geometry, including unequal drag rectangles.
const imager = { el: new Element(), canvas: new Element(), viewport: { x0: 0, x1: 1, y0: 0, y1: 1 } };
imager.el.dataset.view = 'imager';
c.wireViewport(imager);
const isotropic = message => {
  const v = imager.viewport;
  assert(Math.abs((v.x1 - v.x0) - (v.y1 - v.y0)) < 1e-12, message);
  for (const axis of ['x', 'y']) assert(v[axis + '0'] >= 0 && v[axis + '1'] <= 1 + 1e-12, 'viewport stays within the data');
};
const iwheel = data => imager.el.emit('wheel', { target: imager.canvas, ...data });
for (const modifier of ['ctrlKey', 'metaKey', 'altKey']) {
  imager.zoomViewport(0);
  iwheel({ deltaY: -100, [modifier]: true });
  isotropic(modifier + ' wheel is proportional');
  assert(imager.viewport.x1 - imager.viewport.x0 < 1);
  iwheel({ deltaY: 100, [modifier]: true });
  isotropic('zoom out is proportional');
}
imager.zoomViewport(0);
imager.zoomViewport(1);
assert.equal(imager.viewport.x1 - imager.viewport.x0, .75, 'one button step applies one zoom factor');
isotropic('buttons and keyboard use proportional zoom');
for (const axis of ['x', 'y']) {
  const bar = imager.el.querySelector('.an-cbar-' + axis), track = bar.querySelector('.an-cbar-track');
  for (const mode of ['a', 'b', 'track']) {
    imager.zoomViewport(0); imager.zoomViewport(1);
    const target = mode === 'track' ? track : bar.querySelector('.an-cbar-grip-' + mode);
    target.emit('pointerdown', { clientX: 100, clientY: 50 });
    track.emit('pointermove', { clientX: 140, clientY: 70 });
    isotropic(axis + ' scrollbar ' + mode + ' resize is proportional');
    track.emit('pointerup');
  }
}
imager.zoomViewport(0);
imager.canvas.emit('pointerdown', { clientX: 50, clientY: 40 });
imager.canvas.emit('pointermove', { clientX: 250, clientY: 60 });
const ibox = imager.el.querySelector('.an-zoom-box');
assert.equal(parseFloat(ibox.style.width) / 400, parseFloat(ibox.style.height) / 200, 'selection preview matches proportional crop');
imager.canvas.emit('pointerup', { clientX: 250, clientY: 60 });
isotropic('unequal rectangle keeps the scope proportional');
assert.equal(imager.viewport.x1 - imager.viewport.x0, .5);
const beforePan = { ...imager.viewport };
imager.canvas.emit('pointerdown', { button: 2, clientX: 200, clientY: 100 });
imager.canvas.emit('pointermove', { clientX: 180, clientY: 80 });
imager.canvas.emit('pointerup', { clientX: 180, clientY: 80 });
isotropic('right-drag pans without stretching');
assert(imager.viewport.x0 > beforePan.x0 && imager.viewport.y0 > beforePan.y0);
imager.zoomViewport(0);
assert.deepEqual(imager.viewport, { x0: 0, x1: 1, y0: 0, y1: 1 });
console.log('PASS: Imager proportional modifier wheel, buttons, scrollbar handles, box zoom, pan and reset');

const waveform = { el: new Element(), canvas: new Element(), viewport: { x0: 0, x1: 1, y0: 0, y1: 1 } };
waveform.el.dataset.view = 'waveform';
c.wireViewport(waveform);
for (let i = 0; i < 100; i++) waveform.el.emit('wheel', { target: waveform.canvas, deltaY: -100, ctrlKey: true });
const deepSpan = waveform.viewport.x1 - waveform.viewport.x0;
assert(deepSpan < .00001 && deepSpan >= 2 / 4194304 - 1e-12, 'waveform reaches sample-level zoom with bounded span');
waveform.zoomViewport(0);
assert.equal(waveform.viewport.x1 - waveform.viewport.x0, 1, 'reset restores the waveform domain');
console.log('PASS: waveform viewport zoom reaches individual samples');
