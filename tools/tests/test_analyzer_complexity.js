const assert = require('node:assert/strict');
const { load, plain } = require('./wave5_vm');
function testFrames() {
  const events = [], errors = [];
  const c = load('app/static/js/analyzer.js', { analyzerClock: () => ({ playing: true, time: 12 }), applyFlags: f => events.push(['flags', f]), timeline: { feed: f => events.push(['timeline', f.run]) },
    everFed: false, lastRun: '', lastRate: 0, autoFrozen: true, pageSame: false, dirty: false, SIGS: ['before', 'after'],
    resetTruePeak: () => events.push(['peak']), resetViews: (...a) => events.push(['reset', ...a]),
    hist: { before: { push: (f, n) => events.push(['hist', 'before', n]) }, after: { push: (f, n) => events.push(['hist', 'after', n]) } },
    meterFeed: (sig, f, n, rate) => events.push(['meter', sig, n, rate]), panes: [ { view: null }, { view: { feed() { throw new Error('one pane'); } } }, { view: { feed: (sig, frames, n, rate, meta) => events.push(['pane', sig, n, rate, plain(meta)]) } } ],
    console: { error: (...a) => errors.push(a) }, kick: () => events.push(['kick']),
  }, ['onFrames'], ['feedAnalyzerSignal']);
  const f = { run: 1, rate: 48000, flags: 3, n: 2, before: [1, 2, 3, 4], after: null, same: true, endFrame: 22 };
  c.onFrames(f);
  assert.deepEqual(events, [['flags', 3], ['timeline', 1], ['peak'], ['reset', true, false], ['hist', 'before', 2], ['meter', 'before', 2, 48000], ['pane', 'before', 2, 48000, { time: 12, endFrame: 22 }], ['kick']]);
  assert.equal(errors.length, 1); assert.equal(c.everFed, true); assert.equal(c.lastRate, 48000); assert.equal(c.autoFrozen, false); assert.equal(c.pageSame, true); assert.equal(c.dirty, true);
  events.length = 0; c.dirty = false; c.onFrames({ ...f, before: null, after: [0, 0], same: false });
  assert(!events.some(e => e[0] === 'reset')); assert(events.some(e => e[0] === 'pane' && e[1] === 'after')); assert.equal(c.dirty, false); assert.equal(c.pageSame, false);
  c.analyzerClock = () => ({ playing: false }); events.length = 0; c.onFrames({ ...f, run: 2 }); assert.deepEqual(events, []); assert.equal(c.lastRun, 1);
}
function testKeyDown() {
  class Element { matches() { return false; } }
  const events = [], target = new Element();
  const menus = { capMenu: { hidden: true }, colorsMenu: { hidden: true }, helpMenu: { hidden: true }, setwin: { contains: t => t === target } };
  const pane = label => ({ el: { contains: t => t === target }, zoomViewport: n => events.push(['zoom', label, n]) });
  const c = load('app/static/js/analyzer.js', { Element, shown: true, els: menus, setwin: { open: false }, document: { activeElement: target },
    closeCapMenu: x => events.push(['cap', x]), closeColorsMenu: x => events.push(['colors', x]), closeHelpMenu: x => events.push(['help', x]), setSettingsOpen: x => events.push(['settings', x]),
    hover: null, panes: [pane('first'), pane('second')], dirty: false, kick: () => events.push(['kick']), spaceIsOurs: e => e.key === ' ',
    VEXT: { playground: { canPlay: () => true } }, toggleTransport: () => events.push(['toggle']),
  }, ['onKeyDown'], ['closeAnalyzerKeyboardPopup', 'analyzerZoomDirection', 'zoomAnalyzerKeyboard']);
  function key(key, more = {}) { const e = { key, target, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...more }; c.onKeyDown(e); return e; }
  assert(key('Alt').defaultPrevented);
  menus.capMenu.hidden = false; menus.colorsMenu.hidden = false; key('Escape'); assert.deepEqual(events.pop(), ['cap', true]); menus.capMenu.hidden = true;
  key('Escape'); assert.deepEqual(events.pop(), ['colors', true]); menus.colorsMenu.hidden = true; menus.helpMenu.hidden = false;
  key('Escape'); assert.deepEqual(events.pop(), ['help', true]); menus.helpMenu.hidden = true; c.setwin.open = true;
  key('Escape'); assert.deepEqual(events.pop(), ['settings', false]); c.document.activeElement = {}; assert(!key('Escape').defaultPrevented);
  assert(key('+', { ctrlKey: true }).defaultPrevented); assert.deepEqual(events.splice(0), [['zoom', 'first', 1], ['kick']]);
  c.hover = { pane: c.panes[1] }; key('-', { metaKey: true }); assert.deepEqual(events.splice(0), [['zoom', 'second', -1], ['kick']]);
  key('0', { ctrlKey: true }); assert.deepEqual(events.splice(0), [['zoom', 'second', 0], ['kick']]);
  target.matches = () => true; assert(!key('+', { ctrlKey: true }).defaultPrevented); target.matches = () => false;
  assert(!key('+', { ctrlKey: true, altKey: true }).defaultPrevented);
  key(' ', { repeat: true }); assert.deepEqual(events, []); key(' '); assert.deepEqual(events.splice(0), [['toggle']]);
  c.V.playground.canPlay = () => false; assert(!key(' ').defaultPrevented); c.shown = false; assert(!key('Alt').defaultPrevented);
}
testFrames(); testKeyDown(); console.log('PASS: analyzer frame routing, pane error isolation and keyboard precedence');
