// Main Playground wiring: live playback is independent of file generation.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../../app/static/js/playground.js'), 'utf8');
const events = [];
const context = vm.createContext({
  signal: { stop: async () => events.push('stop-live'), toggle: () => events.push('toggle-live') },
  host: null, fileRecording: () => false, patcherActive: () => false, beforeNewFile: async () => { events.push('prepare-file'); return true; },
  V: { api: async (url, options) => { events.push({ url, body: JSON.parse(options.body) }); return { audio: { id: 1 } }; } },
  applyAudio: state => events.push(['audio', state.id]), setSource: source => events.push(['source', source]),
  audioWanted: true, resumeAt: 40, pausePlayback: async () => events.push('pause-file'),
  pauseBrowserMedia: () => events.push('pause-browser'), signalRoute: () => 12,
  liveSignalState: { on: false }, renderDeck: () => {}, signalSource: () => true,
});
function extract(start, end) {
  const a = source.indexOf(start), b = source.indexOf(end, a);
  assert(a >= 0 && b > a);
  return source.slice(a, b);
}
vm.runInContext(extract('  async function renderSignal(', '  // What the designer may ask'), context);
vm.runInContext(extract('  const signalHost = {', '\n  V.playground = {'), context);
vm.runInContext(extract('  function onPlayPause() {', '\n  // The Analyzer\'s Play / Stop'), context);

(async () => {
  await vm.runInContext('signalHost.live({osc:{freq:440}},true)', context);
  assert.deepEqual(events.slice(0, 2), ['pause-file', 'pause-browser']);
  assert.equal(events[2].url, '/api/playground/signal/live');
  assert.equal(events[2].body.plugin_id, 12);
  assert.equal(events[2].body.patch.osc.freq, 440);
  assert(!events.some(x => x === 'prepare-file'), 'Start must not create or replace an audio file');
  events.length = 0;
  vm.runInContext('onPlayPause()', context);
  assert.deepEqual(events, ['toggle-live'], 'Space must use the live source rather than the file transport');
  events.length = 0;
  await vm.runInContext('renderSignal({osc:{freq:997}})', context);
  assert.deepEqual(events.slice(0, 2), ['stop-live', 'prepare-file']);
  assert.equal(events[2].url, '/api/playground/signal');
  assert.deepEqual(events.slice(3), [['audio', 1], ['source', 'file']]);
  assert.equal(context.audioWanted, false);
  assert.equal(context.resumeAt, 0);
  console.log('Signal Playground: native live route, Space, and explicit WAV export passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
