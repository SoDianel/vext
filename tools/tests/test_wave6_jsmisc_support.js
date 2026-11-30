// Shared fakes for the wave 6 (misc frontend JS) characterization tests. Run directly it checks itself.
// Loading still goes through wave5_vm.js (load / declaration / source); this file only adds:
//  - recorder(): a 2D canvas context that logs every call and property write, so a drawing routine's
//    whole output can be pinned as one digest (numbers rounded to 1e-6, so formatting noise can't matter);
//  - element(): a permissive fake DOM element (classList, attributes, listeners, style);
//  - statement(): the source of one top-level statement such as `root.addEventListener('click', ...)`,
//    for anonymous listeners that wave5_vm's declaration() cannot name.
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const { source } = require('./wave5_vm');

const round = v => (typeof v === 'number' ? Math.round(v * 1e6) / 1e6 : v);
function show(v) {
  if (typeof v === 'number') return String(round(v));
  if (v == null || typeof v !== 'object') return JSON.stringify(v);
  if (ArrayBuffer.isView(v)) return `${v.constructor.name}(${v.length})`;
  if (v.__name) return v.__name;
  if (Array.isArray(v)) return `[${v.map(show).join(',')}]`;
  return '{' + Object.keys(v).sort().map(k => `${k}:${show(v[k])}`).join(',') + '}';
}

// A 2D context. Methods named in `returns` give that value; everything else returns undefined.
function recorder(name = 'g', returns = {}) {
  const log = [];
  const base = {
    __name: name,
    measureText: text => { log.push(`${name}.measureText(${show(text)})`); return { width: String(text).length * 6 }; },
    createImageData: (w, h) => { log.push(`${name}.createImageData(${w},${h})`); return { width: w, height: h, data: new Uint8ClampedArray(w * h * 4), __name: `img${w}x${h}` }; },
    putImageData: (img, ...a) => {
      const sum = crypto.createHash('sha1').update(Buffer.from(img.data.buffer)).digest('hex').slice(0, 12);
      log.push(`${name}.putImageData(${sum},${a.map(show).join(',')})`);
    },
    ...returns,
  };
  const ctx = new Proxy(base, {
    get(target, key) {
      if (key in target) return target[key];
      if (typeof key === 'symbol') return undefined;
      return (...args) => { log.push(`${name}.${key}(${args.map(show).join(',')})`); };
    },
    set(target, key, value) { log.push(`${name}.${String(key)}=${show(value)}`); target[key] = value; return true; },
  });
  return { ctx, log, digest: () => digest(log) };
}
const digest = lines => crypto.createHash('sha1').update(lines.join('\n')).digest('hex').slice(0, 16);

function element(props = {}) {
  const classes = new Set(), attrs = {}, listeners = {};
  const el = {
    hidden: false, disabled: false, textContent: '', title: '', value: '', checked: false, tabIndex: 0, dataset: {}, style: {}, children: [],
    classList: {
      add: (...c) => c.forEach(x => classes.add(x)), remove: (...c) => c.forEach(x => classes.delete(x)),
      contains: c => classes.has(c), toggle: (c, on) => { const want = on === undefined ? !classes.has(c) : !!on; if (want) classes.add(c); else classes.delete(c); return want; },
    },
    classes, attrs, listeners,
    setAttribute: (k, v) => { attrs[k] = String(v); }, getAttribute: k => attrs[k] ?? null, removeAttribute: k => { delete attrs[k]; },
    addEventListener: (type, fn) => { (listeners[type] ||= []).push(fn); }, removeEventListener() {},
    querySelector: () => null, querySelectorAll: () => [], closest: () => null, contains: () => false,
    focus() {}, remove() {}, append() {},
    ...props,
  };
  return el;
}

// One statement starting at `marker` (a unique source prefix) through the first line that closes
// it at the marker's own indentation (`<indent>});` by default).
function statement(file, marker, close = '});') {
  const text = source(file);
  const at = text.indexOf(marker);
  assert(at >= 0, `Missing statement ${marker}`);
  assert.equal(text.indexOf(marker, at + 1), -1, `Ambiguous statement ${marker}`);
  const indent = text.slice(text.lastIndexOf('\n', at) + 1, at);
  const end = text.indexOf(`\n${indent}${close}`, at);
  assert(end > at, `Missing end of ${marker}`);
  return text.slice(at, end + 1 + indent.length + close.length);
}

module.exports = { recorder, element, statement, digest, show };

if (require.main === module) {
  const r = recorder('t');
  r.ctx.fillStyle = '#fff'; r.ctx.fillRect(0, 0.1 + 0.2, 2, 3); r.ctx.measureText('ab');
  assert.deepEqual(r.log, ['t.fillStyle="#fff"', 't.fillRect(0,0.3,2,3)', 't.measureText("ab")']);
  const el = element(); el.classList.toggle('x', true); assert(el.classList.contains('x'));
  assert.match(statement('app/static/app.js', "document.getElementById('rescan-btn').addEventListener('click'"), /\n\}\);$/);
  console.log('PASS: wave 6 test support (recorder, element, statement)');
}
