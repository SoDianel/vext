const assert = require('node:assert/strict');
const { load, plain } = require('./wave5_vm');
const file = 'app/static/js/playground.js';
const helpers = ['togglePatcherRecord', 'recordingHoldKind', 'playRecordingThroughPlugin', 'attachTapElement', 'startPatcherPlayback', 'startPluginPlayback', 'playPausePatcher', 'updateReloadControl', 'updateAddressControl', 'facetPluginMatches', 'describePatcher', 'describeAudioSource'];
function setup(name, extra = {}) {
  const events = [], call = label => (...args) => { events.push([label, ...plain(args)]); };
  const c = load(file, { file: {}, host: {}, selectedId: 1, pageHold: null, cursor: 4, sel: null, playFrom: 0, loopOn: false, muteSrc: true, muteRec: false,
    wantPlay: false, playsInFlight: 0, routed: 'old', notice: '', media: null,
    patcherActive: () => false, patcherState: { status: {} }, patcherTransport: async (...a) => call('patcher')(...a),
    recordBlocker: () => '', playBlocker: () => '', phase: () => 'playing', isOpen: () => true, audioActive: () => true, isPaused: () => false,
    hasRecording: () => true, playingWhich: () => 'source', position: () => 6, comparing: () => true,
    pluginTakesFile: () => true, loopRange: () => [2, 8], untilRange: () => 8, round3: n => Math.round(n * 1000) / 1000,
    stopRecEl: call('stop-page'), renderDeck: call('deck'), loadAudio: call('load'), startTick: call('tick'),
    command: async (...a) => { call('command')(...a); return {}; }, startPlayback: async (...a) => call('start')(...a),
    resumePlayback: async () => call('resume')(), pausePlayback: async () => call('pause')(), stopPlayback: async (...a) => call('stop')(...a),
    playInPage: async (...a) => call('page')(...a), playCompare: async (...a) => call('compare')(...a), pauseBrowserMedia: call('pause-browser'),
    recElPlaying: () => false, cmpEl: null, signalSource: () => false, signal: null, ...extra,
  }, [name], helpers);
  return { c, events };
}
async function testToggleRecord() {
  let { c, events } = setup('toggleRecord', { patcherActive: () => true, sel: { a: 2 } });
  await c.toggleRecord(); assert.deepEqual(events, [['patcher', 'record', 'audio', { on: true }], ['start', 2], ['load']]);
  c.patcherState.status = { recording: true }; events.length = 0; await c.toggleRecord(); assert.deepEqual(events, [['patcher', 'record', 'audio', { on: false }], ['load']]);
  c.patcherState.status = {}; c.recordBlocker = () => 'blocked'; events.length = 0; await c.toggleRecord(); assert.deepEqual(events, [['deck']]); assert.equal(c.notice, 'blocked');
  ({ c, events } = setup('toggleRecord', { host: { recording: true } })); await c.toggleRecord(); assert.deepEqual(events, [['command', '/record', { on: false }], ['load']]);
  c.host = {}; c.recordBlocker = () => 'blocked'; events.length = 0; await c.toggleRecord(); assert.deepEqual(events, [['deck']]);
  c.recordBlocker = () => ''; c.command = async () => null; events.length = 0; await c.toggleRecord(); assert.deepEqual(events, [['stop-page']]);
  c.command = async (...a) => { events.push(['command', ...plain(a)]); return {}; }; c.audioActive = () => false; c.sel = { a: 3 }; events.length = 0;
  await c.toggleRecord(); assert.equal(c.playFrom, 3); assert(events.some(e => e[0] === 'start' && e[1] === 3));
  c.audioActive = () => true; c.phase = () => 'paused'; events.length = 0; await c.toggleRecord(); assert(events.some(e => e[0] === 'resume'));
  c.phase = () => 'playing'; c.host.dry = true; events.length = 0; await c.toggleRecord(); assert(events.some(e => e[0] === 'start'));
}
async function testPlayRecording() {
  let { c, events } = setup('playRecording', { hasRecording: () => false }); await c.playRecording(); assert.deepEqual(events, []);
  c.hasRecording = () => true; c.pageHold = { which: 'recording' }; await c.playRecording(); assert.deepEqual(events, [['resume']]);
  c.pageHold = null; c.phase = () => 'paused'; c.host.dry = true; events.length = 0; await c.playRecording(); assert.deepEqual(events, [['resume']]);
  c.phase = () => 'playing'; c.playingWhich = () => 'recording'; events.length = 0; await c.playRecording(); assert.deepEqual(events, [['pause']]);
  c.playingWhich = () => 'source'; c.host.dry = false; c.sel = { a: 2.12345 }; c.loopOn = true; events.length = 0; await c.playRecording();
  assert.deepEqual(events, [['stop-page'], ['command', '/play', { which: 'recording', start_s: 2.123, loop: [2, 8], until: 8 }], ['tick']]);
  assert.equal(c.cursor, 2.12345); assert.equal(c.playFrom, 2.12345); assert.equal(c.routed, null);
  for (const flag of ['is_instrument']) {
    c.host = { [flag]: true }; events.length = 0; await c.playRecording(); assert.deepEqual(events, [['page', 'recording', 2.12345]]);
  }
  c.host = {}; c.selectedId = null; c.sel = null; c.position = () => -2; events.length = 0; await c.playRecording();
  assert.equal(c.playFrom, 0); assert.deepEqual(events, [['page', 'recording', -2]]); // page helper owns its own clamping
}
async function testAttachTap() {
  const connections = [], mutes = [];
  const tap = { ctx: { createMediaElementSource: el => ({ connect: (...a) => connections.push([el.name, ...a]) }) }, gSrc: 'gain-src', gRec: 'gain-rec', afterSrc: 'after-src', afterCmp: 'after-cmp', node: 'worklet' };
  const { c } = setup('attachTap', { tap, recEl: { name: 'src' }, cmpEl: { name: 'cmp' }, ensureGraph: async () => true, setMute: (...a) => mutes.push(a), srcMuted: () => true });
  await c.attachTap(); assert.deepEqual(connections, [['src', 'gain-src'], ['src', 'after-src'], ['src', 'worklet', 0, 0], ['cmp', 'gain-rec'], ['cmp', 'after-cmp']]);
  assert.deepEqual(mutes, [['src', true], ['cmp', false]]); await c.attachTap(); assert.equal(connections.length, 5);
  c.tap = { ...tap, srcNode: null, cmpNode: null, node: null }; connections.length = 0; await c.attachTap(); assert.equal(connections.length, 4);
  c.tap.srcNode = null; c.tap.cmpNode = null; c.tap.ctx.createMediaElementSource = el => { if (el.name === 'src') throw new Error('already routed'); return { connect: (...a) => connections.push(a) }; };
  connections.length = 0; await c.attachTap(); assert.equal(connections.length, 2); assert.equal(c.tap.srcNode, null);
  c.ensureGraph = async () => false; c.tap.ctx = null; await c.attachTap(); // no attempt to create nodes
}
async function testStartPlayback() {
  const { c, events } = setup('startPlayback', { file: null }); await c.startPlayback(2); assert.deepEqual(events, []);
  c.file = {}; c.playBlocker = () => 'blocked'; await c.startPlayback(2); assert.deepEqual(events, []);
  c.playBlocker = () => ''; c.media = { playing: true }; c.patcherActive = () => true; c.loopOn = true;
  await c.startPlayback(-2); assert.deepEqual(events, [['pause-browser'], ['stop-page'], ['patcher', 'play', 'audio', { which: 'source', start_s: 0, loop: [2, 8], until: 8, with_recording: true, mute_source: true, mute_recording: false }]]);
  assert.equal(c.cursor, 0); assert.equal(c.pageHold, null);
  c.patcherActive = () => false; c.media = null; c.pluginTakesFile = () => false; events.length = 0;
  await c.startPlayback(5); assert.deepEqual(events, [['compare', 5]]); c.comparing = () => false; events.length = 0; await c.startPlayback(5); assert.deepEqual(events, [['page', 'source', 5]]);
  c.pluginTakesFile = () => true; c.loopOn = false; c.untilRange = () => null; events.length = 0; await c.startPlayback(1.23456);
  assert.deepEqual(events, [['stop-page'], ['command', '/play', { which: 'source', start_s: 1.235 }], ['tick']]);
  assert.equal(c.playsInFlight, 0); assert.equal(c.wantPlay, true); assert.equal(c.routed, null);
  c.command = async () => null; await c.startPlayback(0); assert.equal(c.wantPlay, false); assert.equal(c.playsInFlight, 0);
  c.command = async () => { throw new Error('offline'); }; await assert.rejects(c.startPlayback(0), /offline/); assert.equal(c.playsInFlight, 0);
}
function testPlayPause() {
  const { c, events } = setup('onPlayPause', { signalSource: () => true, signal: { toggle: () => events.push(['signal']) } });
  c.onPlayPause(); assert.deepEqual(events, [['signal']]); c.signalSource = () => false;
  const check = expected => { events.length = 0; c.onPlayPause(); assert.equal(events[0][0], expected); };
  c.patcherActive = () => true; c.patcherState.status = { paused: true }; check('resume');
  c.patcherState.status = { playing: true, source: 'audio' }; check('pause');
  c.patcherState.status = { playing: true, source: 'browser' }; c.sel = { a: 2 }; check('start'); assert.equal(c.playFrom, 2);
  c.playBlocker = () => 'blocked'; check('deck'); assert.equal(c.notice, 'blocked');
  c.playBlocker = () => ''; c.patcherActive = () => false; c.isPaused = () => true; check('resume');
  c.isPaused = () => false; c.host.recording = true; check('stop');
  c.host.recording = false; check('pause'); c.phase = () => 'closed'; c.cmpEl = { paused: false }; check('pause');
  c.cmpEl = null; c.sel = null; check('start'); assert.equal(c.playFrom, 4);
}
function testRenderChrome() {
  const node = () => ({ dataset: {}, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, classList: { toggle() {} } });
  const els = Object.fromEntries(['back', 'forward', 'reload', 'home', 'fit', 'url', 'title', 'chrome'].map(k => [k, node()])); els.layoutBtns = [node(), node()]; els.layoutBtns[0].dataset.layout = 'side';
  const { c } = setup('renderChrome', { els, hasShell: () => true, nav: { can_go_back: true, can_go_forward: false, loading: true, url: 'new', title: 'Title' }, addressDirty: true, document: { activeElement: els.url }, ICON: { stopLoad: 'STOP', reload: 'RELOAD' }, layout: 'side' });
  els.url.value = 'typing'; c.renderChrome(); assert.equal(els.url.value, 'typing'); assert.equal(c.addressDirty, true);
  assert.equal(els.reload.innerHTML, 'STOP'); assert.equal(els.reload.attrs['aria-label'], 'Stop loading'); assert.equal(els.back.disabled, false); assert.equal(els.forward.disabled, true);
  assert.equal(els.layoutBtns[0].attrs['aria-checked'], 'true'); assert.equal(els.layoutBtns[1].attrs['aria-checked'], 'false');
  c.document.activeElement = null; c.renderChrome(); assert.equal(els.url.value, 'new'); assert.equal(c.addressDirty, false);
  c.nav.loading = false; c.nav.title = ''; c.renderChrome(); assert.equal(els.reload.innerHTML, 'RELOAD'); assert.equal(els.title.hidden, true);
  c.hasShell = () => false; c.renderChrome(); for (const name of ['back', 'forward', 'reload', 'home', 'fit', 'url']) assert.equal(els[name].disabled, true);
  c.els = null; c.renderChrome();
}
function testFacets() {
  const { c } = setup('facetCounts', { pgKind: 'all', pgFacetCategory: 'ignored', pgFacetVendor: 'ignored', plugins: [
    { name: 'Lead', vendor: 'Zulu', plugin_type: 'synth', categories: ['Synth', 'Analog'] },
    { name: 'Delay', vendor: 'alpha', plugin_type: 'effect', categories: ['Delay'] },
    { name: 'Bass', plugin_type: 'synth', categories: ['Synth'] }, { name: 'Empty', plugin_type: 'effect' },
  ], isInstrumentType: p => p.plugin_type === 'synth' });
  assert.deepEqual(plain(c.facetCounts('category', [])), [['Analog', 1], ['Delay', 1], ['Synth', 2]]);
  assert.deepEqual(plain(c.facetCounts('vendor', [])), [['alpha', 1], ['Unknown vendor', 2], ['Zulu', 1]]);
  c.pgKind = 'instrument'; assert.deepEqual(plain(c.facetCounts('vendor', [])), [['Unknown vendor', 1], ['Zulu', 1]]);
  c.pgKind = 'effect'; assert.deepEqual(plain(c.facetCounts('category', [])), [['Delay', 1]]);
  c.pgKind = 'all'; assert.deepEqual(plain(c.facetCounts('vendor', ['lead', 'analog'])), [['Zulu', 1]]);
  assert.deepEqual(plain(c.facetCounts('vendor', ['lead', 'delay'])), []);
}
function testDescribe() {
  const { c, events } = setup('describe', { source: 'file', audio: {}, askHost: () => events.push('ask'), hostFresh: () => true, pluginName: () => 'Plugin', signalSource: () => false });
  assert.equal(c.describe(), "the Audio tab's file through Plugin"); assert.equal(events.length, 1);
  c.host.is_instrument = true; assert.equal(c.describe(), 'Plugin'); c.host.is_instrument = false;
  c.signalSource = () => true; assert.equal(c.describe(), 'the live signal through Plugin'); c.signalSource = () => false;
  c.source = 'browser'; assert.equal(c.describe(), 'the browser through Plugin'); c.source = 'file'; c.host.source_kind = 'browser'; assert.equal(c.describe(), 'the browser through Plugin'); delete c.host.source_kind;
  c.file = null; assert.equal(c.describe(), 'the Audio tab'); c.audio.status = 'decoding'; assert.equal(c.describe(), "the Audio tab's file through Plugin"); c.file = {};
  c.playingWhich = () => 'recording'; assert.equal(c.describe(), 'the recording'); c.playingWhich = () => 'source'; c.host.mix = true;
  assert.equal(c.describe(), "the Audio tab's file and its recording through Plugin"); c.host.mix = false;
  c.patcherActive = () => true; c.signalSource = () => true; const n = events.length; assert.equal(c.describe(), 'the live signal through Patcher'); assert.equal(events.length, n);
  c.signalSource = () => false; c.source = 'browser'; assert.equal(c.describe(), 'the browser through Patcher'); c.source = 'file'; assert.equal(c.describe(), "the Audio tab's file through Patcher"); c.file = null; assert.equal(c.describe(), 'the Audio tab');
}
(async () => { await testToggleRecord(); await testPlayRecording(); await testAttachTap(); await testStartPlayback(); testPlayPause(); testRenderChrome(); testFacets(); testDescribe(); console.log('PASS: playground recording, routes, tap graph, transport, chrome, facets and descriptions'); })().catch(e => { console.error(e); process.exitCode = 1; });
