const assert = require('node:assert/strict');
const { load, plain } = require('./wave5_vm');
const file = 'app/static/js/playground-signal.js';
const helpers = ['liveSignalInfo', 'completeSignalRender'];
function testLiveState() {
  const info = [], changes = [], attrs = {}, classes = {};
  const c = load(file, { destroyed: false, busy: false, playBtn: { setAttribute: (k, v) => attrs[k] = v, classList: { toggle: (k, v) => classes[k] = v } },
    setInfo: (...a) => info.push(a), dbText: x => x == null ? 'missing' : x.toFixed(1), host: { liveChanged: s => changes.push(s) },
  }, ['liveState'], helpers);
  const state = { wanted: true, busy: true, on: true, rate: 48000, peak_db: -1, rms_db: -10, through: 'Plugin', latency_ms: 3.7, xruns: 2, clipped: true, note: 'note' };
  c.liveState(state);
  assert.equal(c.playBtn.textContent, 'Stop audio'); assert.equal(attrs['aria-pressed'], 'true'); assert.equal(attrs['aria-busy'], 'true'); assert.equal(classes['is-on'], true);
  for (const text of ['Through Plugin', '48 kHz', 'Peak -1.0 dBFS', 'RMS -10.0', 'Output 4 ms', '2 dropouts', 'clipped', 'note']) assert(info.at(-1)[0].includes(text));
  assert.equal(changes[0], state);
  c.liveState({ on: true, rate: 44100, peak_db: null, rms_db: null });
  assert.match(info.at(-1)[0], /Direct output/); assert(!info.at(-1)[0].includes('Output')); assert(!info.at(-1)[0].includes('dropouts'));
  c.liveState({ error: 'failed', on: true }); assert.deepEqual(info.at(-1), ['failed', 'error']);
  c.liveState({}); assert.match(info.at(-1)[0], /^Ready/); assert.equal(c.playBtn.textContent, 'Start audio');
  c.busy = true; const count = info.length; c.liveState({}); assert.equal(info.length, count); assert.equal(changes.length, 5);
  c.destroyed = true; c.liveState({ error: 'late' }); assert.equal(info.length, count); assert.equal(changes.length, 5);
  c.destroyed = false; c.playBtn = null; c.host = {}; c.liveState({}); // optional UI/callback
}
async function testRender() {
  const events = [], pending = [];
  const c = load(file, { destroyed: false, busy: false, held: false, queued: false, looped: false, patch: { value: 1 },
    host: { recording: () => false, fileRecording: () => false, render: patch => new Promise((resolve, reject) => pending.push({ patch, resolve, reject })), loopMode: () => 'off', setLoop: mode => events.push(['loop', mode]) },
    scope: { setPreview: p => events.push(['preview', p]) }, confirmReplace: async () => true,
    setInfo: (...a) => events.push(['info', ...a]), showInfo: i => events.push(['stats', i]), syncRender: () => events.push(['sync']), waitRecording: () => events.push(['wait']),
    VEXT: { toast: (...a) => events.push(['toast', ...a]) },
  }, ['render'], helpers);
  c.destroyed = true; await c.render(true); assert.equal(events.length, 0); c.destroyed = false;
  c.host.recording = () => true; await c.render(true); assert.match(events.pop()[1], /Stop recording/); c.host.recording = () => false;
  c.held = true; await c.render(false); assert.equal(pending.length, 0);
  c.host.fileRecording = () => true; await c.render(true); assert.deepEqual(events.pop(), ['wait']); c.host.fileRecording = () => false;
  // A queued request takes a new snapshot, while an in-flight request keeps its original patch.
  const first = c.render(true); c.patch.value = 2;
  await new Promise(resolve => setImmediate(resolve)); assert.deepEqual(plain(pending[0].patch), { value: 1 });
  await c.render(false); assert.equal(c.queued, true); assert.equal(pending.length, 1);
  pending[0].resolve({ info: { peak: 1 }, preview: 'wave' }); await first;
  await new Promise(resolve => setImmediate(resolve)); assert.equal(pending.length, 2); assert.deepEqual(plain(pending[1].patch), { value: 2 });
  pending[1].resolve({}); await new Promise(resolve => setImmediate(resolve));
  assert.equal(c.busy, false); assert.equal(c.queued, false); assert.equal(events.filter(e => e[0] === 'loop').length, 1);
  assert(events.some(e => e[0] === 'preview' && e[1] === 'wave')); assert(events.some(e => e[0] === 'stats'));
  c.confirmReplace = async () => false; await c.render(true); assert.equal(c.held, true); assert.match(events.at(-2)[1], /Not rendered: press Render/);
  const before = events.length; await c.render(false); assert.equal(events.length, before);
  c.confirmReplace = async () => true; const failed = c.render(true); await new Promise(resolve => setImmediate(resolve)); pending.at(-1).reject(new Error('backend')); await failed;
  assert.equal(c.busy, false); assert(events.some(e => e[0] === 'toast' && e[1] === 'backend' && e[2] === true));
  assert(events.some(e => e[0] === 'info' && e[1] === 'Not rendered: backend' && e[2] === 'error'));
}
(async () => { testLiveState(); await testRender(); console.log('PASS: signal status text, render guards, queue snapshots and errors'); })().catch(e => { console.error(e); process.exitCode = 1; });
