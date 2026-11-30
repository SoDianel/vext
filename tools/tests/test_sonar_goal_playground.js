// Full-source characterization: the unmodified production script runs at its real
// filename. A debugger pause at registration exposes its closure to the fixture;
// no declaration slicing, rewritten source, or synthetic production offsets.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const inspector = require('node:inspector');
const filename = path.resolve(__dirname, '../../app/static/js/playground.js');
const source = fs.readFileSync(filename, 'utf8');
// The Plugin buffer readout lives in the plugin frame's info button now, not the Playground.
assert.doesNotMatch(source, /pg-buffer|pluginBuffer/);
const plain = value => JSON.parse(JSON.stringify(value));

class El {
  constructor() {
    this.dataset = {}; this.attrs = {}; this.listeners = {}; this.children = new Map();
    this.hidden = false; this.disabled = false; this.innerHTML = ''; this.textContent = '';
    this.style = { setProperty() {}, removeProperty() {} };
    this.classes = new Set();
    this.classList = {
      add: (...names) => names.forEach(n => this.classes.add(n)),
      remove: (...names) => names.forEach(n => this.classes.delete(n)),
      contains: name => this.classes.has(name),
      toggle: (name, on) => { if (on) this.classes.add(name); else this.classes.delete(name); },
    };
    this.lastElementChild = { textContent: '' };
  }
  setAttribute(k, v) { this.attrs[k] = v; }
  getAttribute(k) { return this.attrs[k]; }
  addEventListener(k, v) { this.listeners[k] = v; }
  removeEventListener(k) { delete this.listeners[k]; }
  querySelector(k) { if (!this.children.has(k)) this.children.set(k, new El()); return this.children.get(k); }
  querySelectorAll(k) { return this.collections?.[k] || []; }
  closest(k) { return this.matches?.[k] || null; }
  contains() { return true; }
  focus() { this.focused = true; }
  blur() { this.blurred = true; }
  select() { this.selected = true; }
  setPointerCapture() {}
  remove() { this.removed = true; }
  getBoundingClientRect() { return { left: 0, top: 0, right: 600, bottom: 400, width: 600, height: 400 }; }
}

async function fixture() {
  const events = [], storage = new Map(), document = new El(), window = new El();
  const timers = new Map(); let timer = 0;
  const schedule = fn => { timers.set(++timer, fn); return timer; };
  const V = {
    escHtml: s => String(s ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;'),
    api: async (url, options) => { events.push(['api', url, options]); return null; },
    toast: (...args) => events.push(['toast', ...args]),
    confirmDialog: async () => true,
    registerSection(name, lifecycle) { this.lifecycle = lifecycle; debugger; },
  };
  const context = vm.createContext({ VEXT: V, document, window, Element: El,
    HTMLDetailsElement: El, HTMLImageElement: El, URLSearchParams, URL, console,
    localStorage: { getItem: k => storage.get(k) ?? null, setItem: (k,v) => storage.set(k,v), removeItem: k => storage.delete(k) },
    performance: { now: () => 50000 }, queueMicrotask,
    setTimeout: schedule, setInterval: schedule, clearTimeout: id => timers.delete(id), clearInterval: id => timers.delete(id),
    requestAnimationFrame: schedule, cancelAnimationFrame: id => timers.delete(id),
  });
  const session = new inspector.Session(); session.connect();
  session.post('Debugger.enable');
  let captureError;
  session.on('Debugger.paused', ({ params }) => {
    const frame = params.callFrames[1];
    session.post('Debugger.evaluateOnCallFrame', {
      callFrameId: frame.callFrameId,
      expression: 'globalThis.__pg = { run: code => eval(code) }',
    }, (err, result) => { captureError = err || result.exceptionDetails; });
    session.post('Debugger.resume');
  });
  vm.runInContext(source, context, { filename });
  session.post('Debugger.disable'); session.disconnect();
  assert.ifError(captureError);
  assert(context.__pg, 'registration exposes the production closure');
  await Promise.resolve(); await Promise.resolve();
  const run = code => context.__pg.run(code);
  const set = values => { context.input = values; for (const k of Object.keys(values)) {
    if (k === 'brec') run('Object.assign(brec, input.brec)');
    else run(`${k} = input[${JSON.stringify(k)}]`);
  } };
  const stub = (...names) => {
    for (const name of names) set({ [name]: (...args) => { events.push([name, ...args]); } });
  };
  return { run, set, stub, events, storage, context, V, document, window, timers };
}

function renderFixture(f) {
  const els = Object.fromEntries([...source.matchAll(/els\.(\w+)/g)].map(m => [m[1], new El()]));
  for (const key of ['editBtns', 'zoomBtns', 'srcBtns', 'kindBtns']) els[key] = [];
  const heads = { source: { label: new El(), info: new El(), tools: new El() }, recording: { label: new El(), info: new El(), tools: new El() } };
  const messages = {};
  const wv = { head: which => heads[which], message: (which, text) => { messages[which] = text; },
    setSource: data => f.events.push(['wave-source', data]), setRecording: data => f.events.push(['wave-recording', data]),
    setSelection: data => f.events.push(['selection', data]), setPlayhead: (...a) => f.events.push(['playhead', ...a]),
    setLoop: on => f.events.push(['wave-loop', on]), zoom: action => f.events.push(['zoom', action]),
  };
  f.set({ els, wv });
  return { els, wv, heads, messages };
}

async function testHostTransitions() {
  const f = await fixture(); const { run, set, stub, events } = f;
  stub('deselect', 'dropFrame', 'loadPlugins', 'showFrame', 'routeBrowser', 'startPlayback',
    'updateListMarks', 'renderDeck', 'loadAudio', 'scheduleAudioPoll', 'startTick');
  set({ selectedId: 7, plugins: [{ id: 7, name: 'Synth' }], source: 'file', file: { duration: 10 }, playFrom: 2 });
  run("applyHost({state:'closed', error:'new error', host_issue:{retry:true}})");
  assert.equal(run('closedError'), 'new error'); assert.equal(run('closedRetry'), true);
  assert.deepEqual(events.slice(-4).map(e => e[0]), ['loadPlugins', 'dropFrame', 'updateListMarks', 'renderDeck']);
  events.length = 0;
  run("applyHost({state:'starting'}); applyHost({state:'closed'})");
  assert.equal(events.at(-1)[0], 'deselect', 'closing without a new error releases the selection');
  set({ host: { state: 'open', playing: true, duration_s: 10, position_s: 9.9 }, ending: false, wantPlay: true });
  run("applyHost({state:'open', position_s:10})");
  assert.equal(run('cursor'), 2); assert.equal(run('wantPlay'), false);
  set({ host: { state: 'open', playing: true, duration_s: 10, position_s: 5 }, sel: { a: 2, b: 5 }, playFrom: 2 });
  run("applyHost({state:'open',position_s:5})"); assert.equal(run('cursor'), 2, 'selection completion resets to its start');
  set({ host: { state: 'open', playing: true, duration_s: 10, position_s: 4 }, sel: null });
  run("applyHost({state:'open',position_s:4})"); assert.equal(run('cursor'), 4, 'an interrupted file keeps its position');
  set({ ending: true, cursor: 8, host: { state: 'open', playing: true } });
  run("applyHost({state:'open'})"); assert.equal(run('cursor'), 8, 'explicit stop owns the cursor');
  events.length = 0;
  set({ ending: false, host: { state: 'open', recording: true }, source: 'browser', relisted: null, plugins: [] });
  run("applyHost({state:'open',source_kind:'browser',live:{peak_in:0.5}})");
  assert.equal(run('routed'), 7); assert.equal(run('soundAt'), 50000);
  assert(events.some(e => e[0] === 'loadAudio')); assert(events.some(e => e[0] === 'routeBrowser'));
  let reroutes = 0;
  set({ source: 'file', fileView: 'signal', host: { state: 'open' }, signal: { isPlaying: () => true, state: () => ({ plugin_id: 99 }), reroute: () => reroutes++ } });
  run("applyHost({state:'open'})"); assert.equal(reroutes, 1);
  set({ fileView: 'audio', wantPlay: true, playsInFlight: 0, cursor: 3 });
  run("applyHost({state:'open'})"); assert(events.some(e => e[0] === 'startPlayback' && e[1] === 3));
  run("applyHost({state:'open',is_instrument:true,playing:true})"); assert.equal(run('wantPlay'), false);
  assert(events.some(e => e[0] === 'startTick')); assert(events.some(e => e[0] === 'scheduleAudioPoll'));
}

async function testAudioArrivalAndRendering() {
  const f = await fixture(); const { run, set, stub, events } = f; const { els, heads, messages } = renderFixture(f);
  stub('renderDeck', 'startPlayback', 'applyAutoEdits');
  set({ source: 'file', fileView: 'audio', host: null, audioWanted: true, resumeAt: 100, autoEditsPending: true, pendingLoop: 'all' });
  const ready = { status: 'ready', name: 'tone.wav', source_path: '/tone.wav', path: '/tone.wav', version: 3,
    info: { duration_s: 10, rate: 48000, channels: 1, source_channels: 6, codec: 'PCM (float)', format: 'WAV', bit_rate: 1536000 },
    edits: [{ type: 'fade_in' }, { type: 'fade_out' }, { type: 'normalize' }], can_undo: true,
    recording: { exists: true, rate: 48000, duration_s: 10 } };
  f.context.ready = ready;
  run('applyAudio(ready)');
  assert.equal(run('file.path'), '/tone.wav'); assert.equal(run('audioWanted'), false); assert.equal(run('resumeAt'), 0);
  assert.equal(run('loopAll'), true); assert.equal(run('pendingLoop'), null);
  assert(events.some(e => e[0] === 'startPlayback' && e[1] === 9.95));
  assert(events.some(e => e[0] === 'applyAutoEdits'));
  assert.equal(els.afileName.textContent, 'tone.wav'); assert.match(els.afileMeta.textContent, /48 kHz.*mono \(from 6 channels\).*PCM/);
  assert.match(els.afileMeta.title, /1536 kbps/); assert.match(heads.source.info.textContent, /fade in, fade out, normalize/);
  assert.match(heads.recording.info.textContent, /48 kHz/); assert.equal(messages.source, '');
  assert.match(heads.recording.tools.innerHTML, /data-act="mute-rec"/);
  set({ sel: { a: 1, b: 3 }, cursor: 2 }); run('applyAudio(ready)');
  assert.equal(run('cursor'), 2); assert.equal(run('sel.a'), 1, 'repeated reports preserve the selection');
  run("applyAudio({...ready, source_path:'/other.wav'})"); assert.equal(run('cursor'), 0); assert.equal(run('sel'), null);
  run("applyAudio({status:'decoding',name:'wait.wav',progress:0.42})");
  assert.match(els.afileMeta.textContent, /42%/); assert.match(messages.source, /wait.wav.*42%/); assert.equal(els.undo.disabled, true);
  set({ audioWanted: true }); run("applyAudio({status:'error',error:'bad <audio>'})");
  assert.equal(run('audioWanted'), false); assert.match(messages.source, /bad &lt;audio&gt;/);
  run("applyAudio({status:'error'})"); assert.match(messages.source, /FFmpeg/);
  run('applyAudio(null)'); assert.equal(els.afileName.textContent, 'No file'); assert.match(messages.source, /Drop an audio file/);
  run("applyAudio({...ready,recording:{}})"); assert.match(messages.recording, /Press <strong>Record/);
  set({ host: { state: 'open', recording: true } }); run('renderAudio()');
  assert.match(messages.recording, /Recording starts/); assert.match(heads.recording.tools.innerHTML, /Stop recording/);
  assert.equal(els.web.classes.has('is-recording'), true);
  set({ patcherState: { mode: 'patcher', status: { recording: true } } }); run('renderRecordTools()');
  assert.match(heads.recording.tools.innerHTML, /is-on/);
  set({ els: null }); run('renderAudio(); renderRecordTools()');
}

async function testTransportAndStatus() {
  const f = await fixture(); const { run, set } = f; const { els, heads } = renderFixture(f);
  set({ source: 'file', fileView: 'audio', host: null, file: null }); run('renderTransport()');
  assert.equal(els.play.disabled, true); assert.equal(els.play.dataset.icon, 'Play'); assert.equal(els.loop.disabled, true);
  set({ file: { duration: 12 }, sel: { a: 2, b: 5 }, cursor: 3, host: { state: 'open', playing: true } });
  run('renderTransport()'); assert.equal(els.play.dataset.icon, 'Pause'); assert.equal(els.stop.disabled, false);
  assert.match(els.selInfo.textContent, /Selection/); assert.match(els.play.title, /Pause/);
  run('host.paused=true; renderTransport()'); assert.equal(els.play.dataset.icon, 'Resume'); assert.match(els.play.title, /Resume/);
  run('host.recording=true; renderTransport()'); assert.equal(els.play.dataset.icon, 'Stop'); assert.match(els.play.title, /Stop recording/);
  set({ patcherState: { mode: 'patcher', status: { playing: true, source: 'audio' } } }); run('renderTransport()'); assert.equal(els.play.dataset.icon, 'Pause');
  run('patcherState.status.paused=true; renderTransport()'); assert.equal(els.play.dataset.icon, 'Resume');
  run('patcherState=null; host=null; loopOn=true; loopAll=false; renderTransport()'); assert.equal(els.loop.attrs['aria-pressed'], 'true');
  assert.match(els.loop.title, /selection repeats/);
  run('sel=null; loopAll=true; renderTransport()'); assert.match(els.loopAll.title, /Loop All on/); assert.equal(els.selInfo.hidden, true);
  set({ fileView: 'signal', signal: null }); run('renderTransport()'); assert.equal(els.play.disabled, true); assert.equal(els.dur.textContent, 'Live');
  set({ signal: { state: () => ({ wanted: true }) } }); run('renderTransport()'); assert.equal(els.play.dataset.icon, 'Stop signal'); assert.equal(els.stop.disabled, false);
  set({ signal: { state: () => ({ wanted: false }) } }); run('renderTransport()'); assert.equal(els.play.dataset.icon, 'Start signal');
  set({ fileView: 'audio', selectedId: 7, plugins: [{ id: 7, name: '<Effect>' }], host: { state: 'closed' }, closedError: "Can't open this plugin: bad", closedRetry: true, notice: 'lower priority' });
  run('renderStatus()'); assert.match(els.status.innerHTML, /Can't open &lt;Effect&gt;: bad/); assert.match(els.status.innerHTML, /Try again/);
  set({ closedError: 'crashed', closedRetry: false }); run('renderStatus()'); assert.match(els.status.innerHTML, /couldn't stay open/); assert(!els.status.innerHTML.includes('Try again'));
  set({ closedError: '', host: { state: 'starting', dialog: true, message: 'Register <now>' } }); run('renderStatus()'); assert.match(els.status.innerHTML, /Register &lt;now&gt;/);
  set({ host: { state: 'open', error: 'failed' } }); run('renderStatus()'); assert.match(els.status.innerHTML, /pg-error.*failed/);
  set({ host: { state: 'open', playing: true }, notice: '', frameError: 'frame <error>' }); run('renderStatus()'); assert.match(els.status.innerHTML, /frame &lt;error&gt;/);
  set({ host: null, frameError: '', notice: 'notice' }); run('renderStatus()'); assert.match(els.status.innerHTML, /notice/);
  set({ notice: '', file: {}, host: { state: 'open', is_instrument: true } }); run('renderStatus()'); assert.equal(els.status.innerHTML, '');
  set({ host: { state: 'starting' } }); run('renderStatus()'); assert.equal(els.status.innerHTML, '');
  set({ file: {}, host: { state: 'open', is_instrument: true, message: 'Device fallback' } }); run('renderStatus()'); assert.match(els.status.innerHTML, /Device fallback/);
  set({ file: {}, host: null }); run('renderStatus()'); assert.equal(els.status.hidden, true);
  set({ audio: { status: 'ready', recording: { exists: true } }, host: null, recEl: { paused: false }, recElWhich: 'recording', muteRec: true });
  run('renderRecordTools()'); assert.match(heads.recording.tools.innerHTML, /Pause the recording/); assert.match(heads.recording.tools.innerHTML, /Unmute the recording/);
}

async function testSourceSwitches() {
  const f = await fixture(); const { run, set, stub, events, storage } = f;
  stub('applyTab', 'renderDeck', 'loadAudio', 'pausePlayback', 'pauseBrowserMedia', 'stopRecEl', 'routeBrowser', 'stopBrowserRecord');
  set({ source: 'file', fileView: 'audio', selectedId: 7, host: { state: 'open' }, routed: 7,
    hostRequest: async (...a) => events.push(['hostRequest', ...a]) });
  run("setSource('invalid'); setSource('browser')"); assert.equal(run('source'), 'file', 'browser requires the desktop shell');
  let stops = 0; set({ signal: { stop: () => stops++ } });
  run("setSource('signal')"); assert.equal(run('fileView'), 'signal'); assert.equal(storage.get('pa-pg-tab'), 'signal');
  assert(events.some(e => e[0] === 'pausePlayback'));
  run("setSource('file')"); assert.equal(stops, 1); assert.equal(run('fileView'), 'audio');
  f.context.__TAURI__ = { core: { invoke: async () => {} }, event: { listen: () => Promise.resolve(() => {}) } };
  set({ brec: { on: true, source: 'signal' }, recEl: { paused: false }, cmpEl: { paused: false } });
  events.length = 0; run("setSource('browser')");
  assert.equal(run('source'), 'browser'); assert.equal(run('routed'), null);
  assert.deepEqual(events.map(e => e[0]), ['stopBrowserRecord', 'pausePlayback', 'stopRecEl', 'routeBrowser', 'applyTab', 'renderDeck']);
  set({ patcherState: { mode: 'patcher' }, patcherTransport: async (...a) => events.push(['patcher', ...a]), routed: 7 });
  events.length = 0; run("setSource('file')");
  assert(events.some(e => e[0] === 'patcher' && e[1] === 'stop' && e[2] === 'browser'));
  assert(events.some(e => e[0] === 'hostRequest' && e[2] === '/source'));
  assert.equal(storage.get('pa-pg-tab'), 'file'); assert.equal(run('notice'), '');
  f.context.localStorage.setItem = () => { throw new Error('blocked'); };
  run("setSource('signal'); setSource('browser'); setSource('file')"); assert.equal(run('source'), 'file');
}

async function testBrowserRecording() {
  const f = await fixture(); const { run, set, stub, events, V, storage } = f;
  stub('renderBrec', 'stopRecEl', 'loadAudio', 'applyAudio', 'setSource');
  let accepted = false, hint = { ok: true, off: true };
  V.confirmDialog = async () => accepted;
  set({ file: { name: 'old.wav' }, brecHintDialog: async () => hint, source: 'browser', selectedId: 7,
    host: { state: 'open' }, plugins: [{ id: 7, name: 'Effect' }] });
  await run('startBrowserRecord()'); assert.equal(run('brec.on'), false); assert.equal(run('brec.busy'), false);
  accepted = true; hint = { ok: false }; await run('startBrowserRecord()'); assert.equal(run('brec.on'), false);
  hint = { ok: true, off: true };
  V.api = async (url, options) => { events.push(['api', url, options]); return { seconds: 3, through: 'Effect' }; };
  await run('startBrowserRecord()'); assert.equal(run('brec.on'), true); assert.equal(run('brec.seconds'), 3);
  assert.equal(storage.get('pa-pg-browser-rec-hint'), 'off');
  const startCount = events.filter(e => e[0] === 'api').length; await run('startBrowserRecord()');
  assert.equal(events.filter(e => e[0] === 'api').length, startCount, 'duplicate record starts do not issue another request');
  set({ beforeNewFile: async () => true, autoEdits: async () => ({ normalize: true, fades: true }) });
  V.api = async (url, options) => { events.push(['api', url, options]); return { seconds: 5, audio: { status: 'ready' } }; };
  await run("stopBrowserRecord('finished')");
  assert.equal(run('brec.on'), false); assert.equal(run('autoEditsPending'), true); assert.equal(run('brec.peak'), 0);
  assert(events.some(e => e[0] === 'applyAudio')); assert(events.some(e => e[0] === 'setSource' && e[1] === 'file'));
  assert(events.some(e => e[0] === 'api' && e[1] === '/api/browser/audio/pause'));
  assert(events.some(e => e[0] === 'toast' && /normalized.*fade in and out/.test(e[1])));
  let signalPlaying = false;
  set({ file: null, audio: null, host: null, signal: { start: async () => {}, isPlaying: () => signalPlaying } });
  await run("startBrowserRecord('signal')"); assert.equal(run('brec.on'), false); assert(events.some(e => e[0] === 'toast' && /could not start/.test(e[1])));
  signalPlaying = true;
  await run("startBrowserRecord('signal')"); assert.equal(run('brec.source'), 'signal'); assert(events.some(e => e[0] === 'stopRecEl'));
  V.api = async (url, options) => { events.push(['api', url, options]); return { seconds: 0 }; };
  set({ autoEdits: async () => ({}), fileView: 'audio', source: 'file' });
  await run("stopBrowserRecord('', false)"); assert(events.some(e => e[0] === 'toast' && /from the signal/.test(e[1])));
  set({ brec: { on: true, source: 'signal', through: 'Effect', seconds: 2 }, beforeNewFile: async () => false });
  events.length = 0; await run('stopBrowserRecord()'); assert.equal(events.at(-1)[0], 'api', 'cancelled file cleanup skips completion and final render');
  set({ brec: { on: true, source: 'browser', seconds: 2 }, beforeNewFile: async () => true });
  V.api = async () => { throw new Error('backend unavailable'); };
  await run('stopBrowserRecord()'); assert.equal(run('brec.stopping'), false); assert(events.some(e => e[0] === 'toast' && e[1] === 'backend unavailable'));
  await run('startBrowserRecord()'); assert.equal(run('brec.busy'), false); assert(events.some(e => e[0] === 'toast' && /Couldn't start recording/.test(e[1])));
  // Consent is asked even if browser storage is unavailable, and for a decoding replacement.
  f.context.localStorage.getItem = () => { throw new Error('denied'); };
  f.context.localStorage.setItem = () => { throw new Error('denied'); };
  set({ host: { state: 'open' }, file: null, audio: { status: 'decoding' }, brecHintDialog: async () => ({ ok: true, off: true }) });
  assert.equal(await run("confirmBrowserRecording('browser')"), true);
  set({ host: { state: 'open', is_instrument: true } }); assert.equal(await run("confirmBrowserPluginHint('browser')"), true);
}

async function testClickRoutingAndLifecycle() {
  const f = await fixture(); const { run, set, stub, events, context, document } = f;
  const { els } = renderFixture(f);
  const actions = ['onPlayPause', 'stopPlayback', 'setLoop', 'chooseFile', 'edit', 'undoEdit', 'toggleRecord',
    'startBrowserRecord', 'stopBrowserRecord', 'playRecording', 'applyMutes', 'renderRecordTools', 'saveRecording',
    'clearRecording', 'removeFile', 'showCaptureMenu', 'captureWave', 'openSelected', 'closeSelected', 'renderView',
    'schedulePlace', 'loadPlugins', 'startCheck', 'cancelCheck', 'browse', 'setLayout', 'setSource', 'selectPlugin'];
  stub(...actions); f.V.navigate = (...a) => events.push(['navigate', ...a]);
  function click(selector, data, disabled = false, detail = 0) {
    const target = new El(), button = new El(); button.dataset = data; button.disabled = disabled;
    target.matches = { [selector]: button, 'button, [role="tab"], input[type="radio"], input[type="checkbox"]': button };
    document.activeElement = button; context.clickEvent = { target, detail }; run('onPlaygroundClick(clickEvent)'); return button;
  }
  click('[data-nav]', { nav: 'back' }); click('[data-layout]', { layout: 'stacked' }); click('[data-src]', { src: 'file' }); click('[data-pick]', { pick: '7' });
  assert.deepEqual(events.slice(-4).map(e => e[0]), ['browse', 'setLayout', 'setSource', 'selectPlugin']);
  const count = events.length; click('[data-nav]', { nav: 'back' }, true); click('[data-src]', { src: 'file' }, true); click('[data-act]', { act: 'play' }, true);
  assert.equal(events.length, count);
  context.clickEvent = { target: {}, detail: 0 }; run('onPlaygroundClick(clickEvent)');
  const menu = new El(); menu.matches = { '.row-menu-btn': menu }; context.clickEvent = { target: menu }; run('onPlaygroundClick(clickEvent)');
  const blurred = click('[data-act]', { act: 'play' }, false, 1); await Promise.resolve(); assert.equal(blurred.blurred, true);
  for (const act of ['stop','loop','loop-all','choose','fade-in','fade-out','normalize','undo','record','brec','rec-play','mute-src','mute-rec','rec-save','rec-clear','src-clear','capture','capture-source','capture-recording','capture-both','open','show-log','close','retry-browser','retry-plugins','go-scan','check','check-cancel','zoom-in','zoom-out','zoom-fit','unknown']) {
    click('[data-act]', { act });
  }
  assert(events.some(e => e[0] === 'edit' && e[1] === 'fade_in')); assert(events.some(e => e[0] === 'navigate' && e[1] === 'logs'));
  assert(events.some(e => e[0] === 'captureWave' && e[1] === 'both')); assert(events.some(e => e[0] === 'zoom' && e[1] === 'fit'));
  set({ brec: { on: true }, signal: { stop: () => events.push(['signal-stop']) }, source: 'file', fileView: 'signal' });
  click('[data-act]', { act: 'brec' }); click('[data-act]', { act: 'stop' }); assert.equal(events.at(-1)[0], 'signal-stop');
  set({ wv: null }); click('[data-act]', { act: 'zoom-in' });
  // A reload of the same catalog preserves playback state and avoids building.
  stub('applyView','applyLayout','renderAll','applyTab','loadAudio','loadDecoding','brecResume','refreshNav','pollCheck','schedulePoll');
  const root = new El(); let shows = 0;
  set({ root, els, selectedId: 7, file: { path: 'keep.wav' }, patcherComponent: { show: () => shows++ }, pluginsState: 'ready',
    plugins: [{ id: 7 }], unavailable: [{ id: 9, name: 'Missing', host_issue: { reason: 'gone' } }], host: { state: 'open' } });
  context.rootEl = root;
  await run('load(rootEl, {refresh:true})'); assert.equal(run('file.path'), 'keep.wav'); assert.equal(shows, 0);
  await run('load(rootEl, {})'); assert.equal(shows, 1); assert.equal(run('active'), true); assert(events.some(e => e[0] === 'schedulePoll'));
  await run('load(rootEl, {pluginId:9})'); assert(events.some(e => e[0] === 'toast' && /gone/.test(e[1])));
  await run('load(rootEl, {pluginId:99})'); assert(events.some(e => e[0] === 'toast' && /can.t be opened/.test(e[1])));
  await run('load(rootEl, {pluginId:8})');
  // Unknown plugin is selectable while the catalog is unavailable.
  set({ pluginsState: 'error' }); await run('load(rootEl, {pluginId:8})'); assert(events.some(e => e[0] === 'selectPlugin' && e[1] === 8));
  set({ host: { state: 'closed' } }); await run('load(rootEl, {pluginId:7})'); assert(events.some(e => e[0] === 'openSelected'));
  set({ loadPlugins: async () => { set({ active: false }); } }); await run('load(rootEl, {})'); assert.equal(run('active'), false);
}

async function testBuildFacetsAndPatcher() {
  const f = await fixture(); const { run, set, stub, context, V, events } = f;
  const root = new El(), kinds = ['all','effect','instrument'].map(kind => Object.assign(new El(), { dataset: { kind } }));
  const sources = ['browser','signal','file'].map(src => Object.assign(new El(), { dataset: { src } }));
  root.collections = { '.pg-kind [data-kind]': kinds, '.pg-tab[data-src]': sources };
  context.rootEl = root;
  stub('schedulePlace', 'startTick', 'routeBrowser', 'showFrame', 'selectPlugin');
  let destroyed = 0, shown = [], patcherOptions;
  const heads = { source: { label: new El(), info: new El(), tools: new El() }, recording: { label: new El(), info: new El(), tools: new El() } };
  V.WaveView = { create: () => ({ setLoop() {}, setSelection() {}, destroy: () => destroyed++,
    head: which => heads[which], message() {}, setPlayhead() {}, redraw() {} }) };
  V.PlaygroundPatcher = { create: (el, options) => { patcherOptions = options; return { destroy: () => destroyed++, show() {}, hide() {} }; } };
  V.PlaygroundSignal = { create: () => ({ show: on => shown.push(on), destroy: () => destroyed++, stop() {} }) };
  context.getComputedStyle = () => ({ gridTemplateColumns: '600px' });
  set({ file: { path: 'old.wav' }, source: 'file', fileView: 'audio' });
  run('build(rootEl)');
  assert.match(root.innerHTML, /data-mode="patcher"/); assert.match(root.innerHTML, /data-src="signal"/);
  assert(!root.innerHTML.includes('FL Native')); assert(!root.innerHTML.includes('data-act="tempo"'));
  const splitter = root.querySelector('.pg-splitter'); assert.equal(splitter.attrs['aria-valuenow'], '50');
  splitter.listeners.keydown({ key: 'ArrowLeft', preventDefault() {} }); assert.equal(splitter.attrs['aria-valuenow'], '48');
  splitter.listeners.pointerdown({ pointerId: 1, preventDefault() {} });
  splitter.listeners.pointermove({ clientY: 100 }); assert.equal(splitter.attrs['aria-valuenow'], '25'); splitter.listeners.pointerup();
  const plugins = [
    { id: 1, name: 'Bright <EQ>', vendor: 'Acme', categories: ['EQ'], plugin_type: 'effect', has_image: true },
    { id: 2, name: 'Lead', vendor: 'Acme', categories: ['Synth'], plugin_type: 'synth' },
    { id: 3, name: 'Delay', categories: ['Delay'], plugin_type: 'effect' },
  ];
  set({ plugins, pluginsState: 'ready', selectedId: 1, host: { state: 'open' }, unavailable: [
    { id: 5, name: 'Broken', vendor: 'Other', host_issue: { reason: 'Missing DLL', retry: true } },
    { id: 6, name: 'Format', host_issue: { code: 'format', reason: 'Unsupported format' } },
  ] });
  run('renderList(); renderAll(); applyTab()');
  const els = run('els'); assert.match(els.list.innerHTML, /Bright &lt;EQ&gt;/); assert.match(els.list.innerHTML, /Missing DLL/); assert.match(els.list.innerHTML, /Unsupported format/);
  assert.match(els.facets.innerHTML, /Unknown vendor/); assert.equal(els.count.textContent, '3');
  const facet = (selector, dataset) => { const target = new El(); target.matches = { [selector]: { dataset } }; els.facets.listeners.click({ target }); };
  facet('[data-facet-kind]', { facetKind: 'category', facetValue: 'EQ' });
  facet('[data-facet-kind]', { facetKind: 'vendor', facetValue: 'Acme' });
  assert.equal(run('pgFacetCategory'), 'EQ'); assert.equal(run('pgFacetVendor'), 'Acme'); assert.equal(els.count.textContent, '1 of 3');
  facet('[data-facet-kind]', { facetKind: 'category', facetValue: 'EQ' }); assert.equal(run('pgFacetCategory'), '');
  facet('[data-facet-kind]', { facetKind: 'vendor', facetValue: 'Acme' }); assert.equal(run('pgFacetVendor'), '');
  facet('[data-facet-toggle]', { facetToggle: 'category' }); assert.equal(run('pgFacetSection.category'), false);
  facet('[data-facet-toggle]', { facetToggle: 'category' });
  kinds[2].listeners.click(); assert.equal(els.count.textContent, '1 of 3'); assert(kinds[2].classes.has('active'));
  kinds[1].listeners.click(); assert.equal(els.count.textContent, '2 of 3'); kinds[0].listeners.click();
  els.filter.value = 'acme'; els.filter.listeners.input(); assert.equal(els.count.textContent, '2 of 3');
  els.filter.value = 'missing'; V.fx = { flip: (el, fn) => fn() }; els.filter.listeners.input(); assert.match(els.facets.innerHTML, /None match/);
  els.filter.value = ''; els.filter.listeners.input(); facet('[data-facet-clear]', {});
  run("pluginsState='error'; pluginsError='<offline>'; renderList()"); assert.match(els.list.innerHTML, /&lt;offline&gt;/);
  run("plugins=[]; pluginsState='loading'; renderList()"); assert.match(els.list.innerHTML, /Loading/);
  run("pluginsState='ready'; renderList()"); assert.match(els.list.innerHTML, /Go to Scan/);
  context.pluginList = plugins; run('plugins=pluginList');
  const thumb = new El(), row = new El(), img = new El(); row.dataset.pluginId = '1'; img.matches = { '.pg-thumb': thumb, '[data-plugin-id]': row };
  root.listeners.error({ target: img }); assert.equal(plugins[0].has_image, false); assert.equal(thumb.textContent, 'B');
  const details = new El(); details.classList.add('pg-unavail'); details.open = true; root.listeners.toggle({ target: details }); assert.equal(run('unavailOpen'), true);
  set({ selectedId: null, source: 'browser', host: null });
  // No persistence: a "single" entry in the state (from an old backend) never offers or opens a saved plugin.
  const before = events.length;
  patcherOptions.onState({ mode: 'single', single: { name: 'Saved', available: true, plugin_id: 1 } });
  assert(!events.slice(before).some(e => e[0] === 'selectPlugin'), 'nothing is restored automatically');
  assert.doesNotMatch(String(root.innerHTML || ''), /data-restore-single|Restore saved Single/);
  patcherOptions.onState({ mode: 'patcher', status: { recording: true } }); assert(run('patcherActive()'));
  run("fileView='signal';source='file';applyTab()"); assert(shown.includes(true));
  run('build(rootEl)'); assert(destroyed >= 3, 'rebuilding releases waveform, signal and patcher components');
}

async function testSignalAndAnalyzerContract() {
  const f = await fixture(); const { run, set, stub, V, events } = f;
  stub('renderDeck', 'holdHere', 'pausePlayback', 'pauseBrowserMedia', 'setSource', 'applyAudio', 'startTick', 'renderTransport', 'onPlayPause');
  set({ beforeNewFile: async () => true, source: 'file', fileView: 'signal', file: { duration: 12, name: 'input.wav' },
    signal: { stop: () => events.push(['signal-stop']), toggle: () => events.push(['signal-toggle']), isPlaying: () => true },
    host: { state: 'open' }, selectedId: 7, plugins: [{ id: 7, name: 'Effect' }] });
  V.api = async (url, options) => { events.push(['api', url, options]); return { audio: { status: 'ready' } }; };
  await run('signalHost.live({osc:{freq:440}},true)');
  const live = events.find(e => e[0] === 'api' && e[1].endsWith('/live')); assert.equal(JSON.parse(live[2].body).plugin_id, 7);
  assert.deepEqual(events.slice(1,3).map(e=>e[0]), ['pausePlayback','pauseBrowserMedia']);
  await run('renderSignal({osc:{freq:997}})'); assert(events.some(e => e[0] === 'signal-stop')); assert.equal(run('audioWanted'), false);
  set({ host: { state: 'open', recording: true } }); await assert.rejects(run('renderSignal({})'), /Stop recording/);
  set({ host: null, beforeNewFile: async () => false }); await assert.rejects(run('renderSignal({})'), /Could not stop/);
  set({ audio: { name: 'signal.wav', path: '/signals/signal-tone.wav', recording: { exists: true } } });
  assert.equal(run('signalHost.fileIsSignal()'), true); assert.equal(run('signalHost.fileName()'), 'signal.wav'); assert.equal(run('signalHost.hasRecording()'), true);
  run('signalHost.liveChanged({on:true,seconds:3})'); assert.equal(run('liveSignalState.seconds'), 3);
  assert.equal(V.playground.canPlay(), true); assert.equal(V.playground.playing(), true);
  assert.equal(V.playground.timeline().kind, 'signal'); assert.equal(V.playground.seek(2), undefined); assert.equal(V.playground.select({a:1,b:3}), undefined);
  assert.equal(V.playground.setLoop('all'), undefined); await V.playground.toggle(); await V.playground.playPause(); V.playground.stop();
  assert(events.filter(e => e[0] === 'signal-toggle').length >= 2);
  set({ patcherState: { mode: 'patcher', status: { playing: true, source: 'audio' } } });
  assert.equal(run('describe()'), 'the live signal through Patcher'); assert.equal(run('isPlaying()'), true);
  set({ fileView: 'audio' }); assert.equal(run('describe()'), "the Audio tab's file through Patcher"); assert.equal(V.playground.timeline().playing, true);
  set({ source: 'browser' }); assert.equal(run('describe()'), 'the browser through Patcher');
  set({ media: { playing: true } }); assert.equal(run('isPlaying()'), true);
  set({ patcherState: null, source: 'file', fileView: 'signal' }); assert.match(run('describe()'), /live signal/);
  set({ source: 'browser' }); assert.match(run('describe()'), /browser/);
  set({ source: 'file', fileView: 'audio', file: null, audio: null }); assert.equal(run('describe()'), 'the Audio tab');
  set({ file: { name: 'input.wav' }, audio: { info: {}, version: 1 }, recEl: { paused: false }, recElWhich: 'recording' }); assert.equal(run('describe()'), 'the recording');
  set({ recEl: null, cmpEl: { paused: false } }); assert.match(run('describe()'), /file and its recording/);
  set({ cmpEl: null, host: { state: 'open', playing: true, mix: true }, active: true }); assert.match(run('describe()'), /file and its recording/);
  run('host.mix=false'); assert.match(run('describe()'), /file/);
  assert.equal(V.playground.timeline().kind, 'file'); assert.equal(V.playground.hasFile(), true);
}

async function testPlaybackRoutesAndCleanup() {
  const f = await fixture(); const { run, set, stub, events } = f;
  stub('renderDeck', 'loadAudio', 'startTick', 'stopRecEl', 'playInPage', 'playCompare', 'pauseBrowserMedia');
  set({ file: { duration: 12 }, audio: { recording: { exists: true } }, source: 'file', fileView: 'audio', selectedId: 7,
    host: { state: 'open' }, sel: { a: 2.12345, b: 8 }, loopOn: true, loopAll: false,
    command: async (...a) => { events.push(['command', ...plain(a)]); return {}; } });
  await run('startPlayback(2.12345)');
  const play = events.find(e => e[0] === 'command' && e[1] === '/play');
  assert.equal(play[2].start_s, 2.123); assert.deepEqual(play[2].loop, [2.123,8]); assert.equal(play[2].with_recording, true);
  assert.equal(run('playsInFlight'), 0); assert.equal(run('wantPlay'), true);
  await run('playRecording()'); assert(events.some(e => e[0] === 'command' && e[2]?.which === 'recording'));
  set({ host: { state: 'open', paused: true, dry: true }, loopOn: false, pageHold: null });
  await run('playRecording()'); assert.equal(events.at(-1)[1], '/resume');
  set({ host: { state: 'open', playing: true, dry: true } }); await run('playRecording()'); assert.equal(events.at(-1)[1], '/pause');
  set({ host: { state: 'open', playing: true, recording: true }, pageHold: null });
  await run('toggleRecord()'); assert(events.some(e => e[0] === 'command' && e[1] === '/record' && e[2].on === false));
  set({ host: { state: 'open', playing: true, recording: false } }); await run('toggleRecord()');
  assert(events.some(e => e[0] === 'command' && e[1] === '/record' && e[2].on === true));
  await run('seekTo(50)'); assert(events.some(e => e[0] === 'command' && e[1] === '/seek' && e[2].seconds === 11.999));
  set({ host: { state: 'open', playing: true }, cursor: 8 }); assert.equal(await run('beforeNewFile()'), true); assert.equal(run('cursor'), 0);
  set({ host: null, selectedId: null, sel: null }); await run('startPlayback(4)'); assert(events.some(e => e[0] === 'playCompare' && e[1] === 4));
  set({ audio: null }); await run('startPlayback(5)'); assert(events.some(e => e[0] === 'playInPage' && e[1] === 'source' && e[2] === 5));
  const player = () => ({ currentTime: 4, paused: false, ended: false, pause() { this.paused = true; } });
  const recEl = player(), cmpEl = player(); set({ recEl, cmpEl, recElWhich: 'source' });
  await run('pausePlayback()'); assert.equal(run('pageHold.compare'), true); assert.equal(run('cursor'), 4);
  await run('resumePlayback()'); assert.equal(run('pageHold'), null); assert.equal(events.at(-1)[0], 'playCompare');
  recEl.paused = false; cmpEl.paused = false; await run('seekTo(6)'); assert.equal(recEl.currentTime, 6); assert.equal(cmpEl.currentTime, 6);
  set({ sel: { a: 2, b: 8 }, loopOn: true, loopAll: false, playFrom: 2 }); run('atSelectionEnd(8)'); assert.equal(recEl.currentTime, 2);
  await run('stopPlayback()'); assert.equal(run('cursor'), 2); assert.equal(recEl.currentTime, 2);
  set({ recEl: null, cmpEl: null, file: null }); await run('onPlayPause()'); assert.match(run('notice'), /Open an audio file/);
  set({ file: { duration: 12 }, sel: null, cursor: 3 }); await run('onPlayPause()'); assert.equal(run('playFrom'), 3);
  await run('onPlayStop()'); assert(events.some(e => e[0] === 'playInPage'));
  // Patcher owns each transport request and stops recording before replacing a file.
  set({ patcherState: { mode: 'patcher', status: {} },
    patcherTransport: async (...a) => { events.push(['patcher', ...plain(a)]); return {}; }, audio: { recording: { exists: true } }, sel: { a: 2, b: 8 } });
  await run('startPlayback(2);'); await run('seekTo(5)'); await run('resumePlayback()'); await run('pausePlayback()'); await run('stopPlayback(1)');
  assert(events.some(e => e[0] === 'patcher' && e[1] === 'play')); assert(events.some(e => e[0] === 'patcher' && e[1] === 'seek'));
  set({ patcherState: { mode: 'patcher', status: { recording: true, source: 'audio' } } });
  assert.equal(await run('beforeNewFile()'), true);
  assert(events.some(e => e[0] === 'patcher' && e[1] === 'record' && e[3].on === false));
  await run('toggleRecord()');
  set({ patcherState: { mode: 'patcher', status: { paused: true } } }); await run('onPlayPause()');
  set({ patcherState: { mode: 'patcher', status: { playing: true, source: 'audio' } } }); await run('onPlayPause()');
  set({ patcherState: { mode: 'patcher', status: {} } }); await run('onPlayPause()');
  run('loopOn=true;onSelect({a:3,b:6});applyMutes()'); assert(events.some(e => e[0] === 'patcher' && e[1] === 'mix'));
  set({ patcherTransport: async () => null, patcherState: { mode: 'patcher', status: { recording: true } } }); assert.equal(await run('beforeNewFile()'), false);
  set({ patcherState: { mode: 'patcher', status: { source: 'audio' } } }); assert.equal(await run('beforeNewFile()'), false);
}

async function testTapAndRemoteState() {
  const f = await fixture(); const { run, set, stub, events, V, context } = f;
  stub('renderDeck', 'renderTransport', 'deselect', 'applyHost');
  const nodes = [], gains = [];
  const ctx = { currentTime: 1, createMediaElementSource(el) { const node = { connect: (...a) => nodes.push(a) }; return node; } };
  const gain = () => ({ gain: { setTargetAtTime: (...a) => gains.push(a) } });
  context.tapCtx = ctx; context.gain = gain;
  set({ recEl: {}, cmpEl: {}, recElWhich: 'source', muteSrc: true, muteRec: true, audio: { recording: { exists: true } } });
  run('tap.ctx=tapCtx;tap.gSrc=gain();tap.gRec=gain();tap.afterSrc=gain();tap.afterCmp=gain();tap.node={};attachTapElement("src",tapCtx);attachTapElement("cmp",tapCtx)');
  assert.equal(nodes.length, 5); assert.equal(gains.length, 2); assert.equal(gains[0][0], 0);
  run('attachTapElement("src",tapCtx)'); assert.equal(nodes.length, 5, 'media elements attach once');
  await run('attachTap()'); run('setTapCompare(true)'); assert.equal(run('tap.afterSrc.gain.value'), 0);
  set({ selectedId: 7, host: { state: 'open', playing: true, mix: true }, command: (...a) => events.push(['command', ...a]) });
  run('applyMutes()'); assert(events.some(e => e[0] === 'command' && e[1] === '/mix'));
  run('tap.srcNode=null'); context.tapCtx.createMediaElementSource = () => { throw new Error('already attached'); }; run('attachTapElement("src",tapCtx)');
  assert.equal(run('tap.srcNode'), null);
  V.api = async (url, opts) => { events.push(['api', url, opts]); return { mode: 'patcher', status: { playing: true } }; };
  const state = await run('patcherTransport("play","audio",{start_s:2})'); assert.equal(state.status.playing, true);
  V.api = async () => { throw new Error('transport failed'); }; assert.equal(await run('patcherTransport("pause","audio")'), null); assert.equal(run('notice'), 'transport failed');
  let status = { state: 'open' };
  set({ hostRequest: async (...a) => { events.push(['host', ...a]); return status; }, selectedId: 7, patcherState: null });
  await run('onFrameClosed({patcher:true})'); await run('onFrameClosed({pluginId:8})');
  await run('onFrameClosed({plugin_id:7})'); assert(events.some(e => e[0] === 'host' && e[3] === 'DELETE')); assert.equal(events.at(-1)[0], 'deselect');
  status = { state: 'starting' }; events.length = 0; await run('onFrameClosed({pluginId:7})'); assert(events.some(e => e[0] === 'host' && e[3] === 'DELETE') && events.at(-1)[0] === 'deselect'); // a plugin nobody can see must not keep loading
  status = { state: 'closed', error: 'new crash' }; await run('onFrameClosed({pluginId:7})'); assert.equal(events.at(-1)[0], 'applyHost');
  status = { state: 'closed' }; await run('onFrameClosed({pluginId:7})'); assert.equal(events.at(-1)[0], 'deselect');
}

async function main() {
  const f = await fixture();
  assert.equal(f.run('phase()'), 'closed');
  await testHostTransitions();
  await testAudioArrivalAndRendering();
  await testTransportAndStatus();
  await testSourceSwitches();
  await testBrowserRecording();
  await testClickRoutingAndLifecycle();
  await testBuildFacetsAndPatcher();
  await testSignalAndAnalyzerContract();
  await testPlaybackRoutesAndCleanup();
  await testTapAndRemoteState();
  console.log('PASS: full-source playground host, audio arrival, waveform, transport, status, sources, recording, actions and lifecycle');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
