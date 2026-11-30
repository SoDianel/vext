const assert = require('node:assert/strict');
const { load, plain } = require('./wave5_vm');
const file = 'app/static/js/contextmenu.js';
const helpers = ['playgroundMenuEntry', 'proposalBusyMessage', 'menuBasePosition', 'avoidNativeArea', 'focusByInitial'];
function testEntries() {
  const calls = [];
  const c = load(file, { SEP: 'sep', isTauri: () => false, VEXT: {
    closeModal: () => calls.push('close'), navigate: (...a) => calls.push(a),
    proposeAction: (...a) => calls.push(a), showPluginModal: id => calls.push(id),
  } }, ['buildEntries'], helpers);
  const entries = p => c.buildEntries({ id: 9, ...p }, {});
  assert(!entries({ host_issue: { code: 'format' } }).some(e => e.icon === 'play'));
  assert(!entries({}).some(e => e.icon === 'play'));
  for (const format of ['FL-NATIVE', 'AAX']) {
    assert(!entries({ format, hostable: true }).some(e => e.icon === 'play'));
    assert(!entries({ format, host_issue: { code: 'load', retry: true } }).some(e => e.icon === 'play'));
  }
  for (const format of ['VST2', 'VST3']) {
    assert(entries({ format, name: 'FL Studio VSTi', hostable: true }).some(e => e.icon === 'play'));
  }
  let play = entries({ host_issue: { code: 'load', retry: false, reason: 'license' } }).find(e => e.icon === 'play');
  assert.match(play.disabled, /license/);
  play = entries({ host_issue: { code: 'load', retry: true } }).find(e => e.icon === 'play');
  assert.equal(play.disabled, ''); play.run();
  assert.deepEqual(plain(calls.slice(-2)), ['close', ['playground', { pluginId: 9 }]]);
  play = entries({ hostable: true }).find(e => e.icon === 'play');
  assert.equal(play.label, 'Test in Playground'); assert.equal(play.disabled, '');
  let list = c.buildEntries({ id: 9, host_path: 'C:\\test.dll', action_status: { action: 'move', applied: true } }, { fl_studio_installed: true });
  assert.match(list.find(e => e.icon === 'move').disabled, /applied but not resolved/);
  assert.match(list.find(e => e.icon === 'cloud').disabled, /applied but not resolved/);
  assert(list.some(e => e.label === 'Open folder')); assert(list.some(e => e.icon === 'copy'));
  list = c.buildEntries({ id: 9, fl_cloud: true, action_status: { action: 'move' } }, { fl_studio_installed: true });
  assert.match(list.find(e => e.icon === 'move').disabled, /Unorganizable/);
  assert.equal(list.find(e => e.icon === 'cloud').disabled, false);
  assert.match(list.find(e => e.icon === 'ignore').disabled, /already proposed/);
  list = entries({}); list.find(e => e.icon === 'move').run();
  assert.deepEqual(calls.at(-1), [9, 'reorganize', 'Move into a "Unknown" subfolder']);
  assert.notEqual(list[0], 'sep'); assert.notEqual(list.at(-1), 'sep');
}
function testPlacement() {
  let native = null, overlays = 0;
  const c = load(file, { MARGIN: 6, menu: { style: {}, offsetWidth: 100, offsetHeight: 80 },
    anchor: { x: 290, y: 190 }, document: { documentElement: { clientWidth: 300, clientHeight: 200 }, dispatchEvent: () => overlays++ },
    CustomEvent: class { constructor(type, options) { this.type = type; this.detail = options.detail; } },
    VEXT: { nativeArea: () => native },
  }, ['place'], helpers);
  c.place(); assert.equal(c.menu.style.left, '190px'); assert.equal(c.menu.style.top, '110px');
  assert.equal(c.menu.style.transformOrigin, '100px 80px');
  c.anchor = { rect: { right: 120, top: 150, bottom: 170 } }; c.place();
  assert.equal(c.menu.style.top, '66px'); assert.equal(c.menu.style.left, '20px');
  c.anchor = { x: -20, y: -20 }; c.place(); assert.equal(c.menu.style.left, '6px'); assert.equal(c.menu.style.top, '6px');
  native = { x: 0, y: 0, width: 120, height: 120 }; c.anchor = { x: 20, y: 20 }; c.place();
  assert.equal(c.menu.style.left, '126px');
  native = { x: 130, y: 0, width: 170, height: 120 }; c.anchor = { x: 140, y: 20 }; c.place();
  assert.equal(c.menu.style.left, '24px');
  native = { x: 0, y: 0, width: 300, height: 90 }; c.anchor = { x: 20, y: 20 }; c.place();
  assert.equal(c.menu.style.top, '96px');
  native = { x: 0, y: 0, width: 300, height: 200 }; c.place(); assert.equal(c.menu.style.top, '20px');
  assert.equal(overlays, 7); c.menu = null; c.place(); assert.equal(overlays, 7);
}
function testKeyboard() {
  const focused = [], activated = [], closed = [];
  const items = ['Alpha', 'Beta', 'Another'].map(textContent => ({ textContent, focus: () => focused.push(textContent) }));
  const c = load(file, { menu: { classList: { contains: () => false } }, items, document: { activeElement: items[0] },
    focusItem: i => focused.push(i), activate: el => activated.push(el.textContent), close: x => closed.push(x),
  }, ['onKey'], helpers);
  function key(key, more = {}) { const e = { key, preventDefault() { this.prevented = true; }, stopPropagation() { this.stopped = true; }, ...more }; c.onKey(e); return e; }
  assert(key('ArrowDown').prevented); assert.equal(focused.pop(), 1);
  c.document.activeElement = {}; key('ArrowUp'); assert.equal(focused.pop(), -1);
  key('Home'); assert.equal(focused.pop(), 0); key('End'); assert.equal(focused.pop(), -1);
  c.document.activeElement = items[0]; key('a'); assert.equal(focused.pop(), 'Another');
  c.document.activeElement = items[2]; key('A'); assert.equal(focused.pop(), 'Alpha');
  assert(!key('b', { ctrlKey: true }).prevented); key('Enter'); assert.deepEqual(activated, ['Another']);
  key('Escape'); key('Tab'); assert.deepEqual(closed, [true, true]);
  c.menu.classList.contains = () => true; assert(!key('ArrowDown').prevented); key('Escape'); assert.equal(closed.length, 3);
  c.menu = null; assert(!key('Enter').prevented);
}
testEntries(); testPlacement(); testKeyboard();
console.log('PASS: context menu eligibility, positioning and keyboard paths');

