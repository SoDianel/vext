// Characterization tests for the Playground's patcher-state handling
// (app/static/js/playground.js), using the wave5_vm declaration loader so each
// function runs as the real production code, not a reimplementation.
//
// onPatcherState is a thin orchestrator over handlePatcherModeChange (single <->
// patcher transition side effects). There is no "restore the saved single plugin"
// affordance any more: VEXT saves no Patcher or plugin state (user rule, 2026-11-24).
const assert = require('node:assert/strict');
const { load, plain } = require('./wave5_vm');

const file = 'app/static/js/playground.js';
const helpers = ['renderRestoreSingle', 'handlePatcherModeChange'];

class FakeEl {
  constructor() { this.hidden = true; this.textContent = ''; this.disabled = false; }
}
class FakeRestore {
  constructor() {
    this.hidden = true;
    this._button = new FakeEl();
    this._span = new FakeEl();
  }
  querySelector(sel) {
    if (sel === 'button') return this._button;
    if (sel === 'span') return this._span;
    return null;
  }
}
class FakeRoot {
  constructor(restore) { this._restore = restore; }
  querySelector(sel) { return sel === '.pg-restore-single' ? this._restore : null; }
}

function setup(extra = {}) {
  const events = [];
  const call = (label) => (...args) => { events.push([label, ...plain(args)]); };
  const c = load(file, {
    patcherState: null,
    selectedId: null,
    framed: null,
    source: 'file',
    phase: () => 'closed',
    fileRecording: () => false,
    hasShell: () => false,
    scheduleAudioPoll: call('poll'),
    stopRecEl: call('stop-rec'),
    routeBrowser: call('route-browser'),
    showFrame: call('show-frame'),
    renderDeck: call('deck'),
    invoke: (...a) => { call('invoke')(...a); return Promise.resolve(); },
    ...extra,
  }, ['onPatcherState'], helpers);
  return { c, events };
}

function test_saved_single_is_never_offered_or_restored() {
  // An old backend may still send a "single" entry: nothing renders or restores it.
  const restore = new FakeRestore();
  const el = new FakeRoot(restore);
  const { c, events } = setup({ selectedId: null, phase: () => 'closed' });
  const hiddenBefore = restore.hidden;
  c.onPatcherState(el, { mode: 'single', single: { name: 'Pro-Q 3', available: true, plugin_id: 4 } });
  assert.equal(restore.hidden, hiddenBefore, 'the removed affordance is never touched');
  assert.equal(restore._span.textContent, '');
  assert(!events.some(e => e[0] === 'selectPlugin'), 'nothing is reopened automatically');
  assert.equal(typeof c.renderRestoreSingle, 'undefined');
}

function test_mode_change_single_to_patcher() {
  const el = new FakeRoot(new FakeRestore());
  const { c, events } = setup({ hasShell: () => true, framed: { id: 1 }, source: 'browser' });
  c.onPatcherState(el, { mode: 'single', single: null });
  events.length = 0;
  c.onPatcherState(el, { mode: 'patcher', single: null });
  assert.deepEqual(events.map((e) => e[0]), ['stop-rec', 'invoke', 'route-browser', 'deck']);
  assert.deepEqual(events.find((e) => e[0] === 'invoke'), ['invoke', 'plugin_frame_close', { hide: true }]);
  assert.equal(c.framed, null, 'the shell frame handle is dropped once the frame is told to close');
}

function test_mode_change_without_shell_or_browser_source() {
  const el = new FakeRoot(new FakeRestore());
  const { c, events } = setup({ hasShell: () => false, framed: { id: 1 }, source: 'file' });
  c.onPatcherState(el, { mode: 'single', single: null });
  events.length = 0;
  c.onPatcherState(el, { mode: 'patcher', single: null });
  assert.deepEqual(events.map((e) => e[0]), ['stop-rec', 'deck']);
  assert.equal(c.framed.id, 1, 'without a shell, the frame handle is left alone');
}

function test_mode_change_patcher_to_single_shows_frame() {
  const el = new FakeRoot(new FakeRestore());
  const { c, events } = setup();
  c.onPatcherState(el, { mode: 'patcher', single: null });
  events.length = 0;
  c.onPatcherState(el, { mode: 'single', single: null });
  assert.deepEqual(events.map((e) => e[0]), ['show-frame', 'deck']);
}

function test_same_mode_is_a_no_op_transition() {
  const el = new FakeRoot(new FakeRestore());
  const { c, events } = setup();
  c.onPatcherState(el, { mode: 'single', single: null });
  events.length = 0;
  c.onPatcherState(el, { mode: 'single', single: null });
  assert.deepEqual(events.map((e) => e[0]), ['deck'], 'no transition side effects when the mode does not change');
}

function test_file_recording_schedules_a_poll() {
  const el = new FakeRoot(new FakeRestore());
  const { c, events } = setup({ fileRecording: () => true });
  c.onPatcherState(el, { mode: 'single', single: null });
  assert.ok(events.some((e) => e[0] === 'poll'));
}

for (const fn of [
  test_saved_single_is_never_offered_or_restored,
  test_mode_change_single_to_patcher,
  test_mode_change_without_shell_or_browser_source,
  test_mode_change_patcher_to_single_shows_frame,
  test_same_mode_is_a_no_op_transition,
  test_file_recording_schedules_a_poll,
]) fn();

console.log('PASS: playground onPatcherState / handlePatcherModeChange (no saved-single restore)');
