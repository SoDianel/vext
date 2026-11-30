// Browser capture graph/routing regression: node tools/tests/test_browser_capture.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

// One capture packet: 'VXA1' | u32 seq | u64 frame_counter | u32 rate | u16 channels | u16 frames | f32[]
function parsePacket(buf) {
  const dv = new DataView(buf);
  return {
    magic: String.fromCharCode(dv.getUint8(0), dv.getUint8(1), dv.getUint8(2), dv.getUint8(3)),
    seq: dv.getUint32(4, true),
    frame: dv.getUint32(8, true) + dv.getUint32(12, true) * 4294967296,
    rate: dv.getUint32(16, true), channels: dv.getUint16(20, true), frames: dv.getUint16(22, true),
    pcm: new Float32Array(buf, 24),
  };
}
const flush = () => new Promise((resolve) => setImmediate(resolve));
const texts = (sock) => sock.sent.filter((m) => typeof m === 'string').map((m) => JSON.parse(m));
const packets = (sock) => sock.sent.filter((m) => typeof m !== 'string').map(parsePacket);

// opts: worker (a Worker, Blob, URL and MessageChannel exist), worklet (contexts have an audioWorklet:
// true = loads, 'blocked' = addModule rejects, as on a CSP page), workerMode ('ok' | 'throws' | 'error').
function build(nativeFlag, opts = {}) {
  const listeners = new Map(), sockets = [], contexts = [], workerSockets = [], workers = [], blobs = new Map();
  class Node {
    constructor(context) { this.context = context; this.edges = []; }
    connect(destination, ...ports) { this.edges.push({ destination, ports }); return destination; }
    disconnect(...args) {
      if (!args.length) this.edges = [];
      else this.edges = this.edges.filter(e => e.destination !== args[0]);
    }
  }
  class Context {
    constructor(options = {}) {
      contexts.push(this);
      this.sampleRate = options.sampleRate || 44100;
      this.currentTime = 0;
      this.state = 'running';
      this.destination = new Node(this);
      this.nodes = [];
      this.events = new Map();
      this.scriptSizes = [];
      this.sinkCalls = [];
      if (opts.worklet) {
        this.audioWorklet = {
          addModule: (url) => {
            if (opts.worklet === 'blocked') return Promise.reject(new Error('CSP'));
            const registry = this.registry = this.registry || new Map();
            const scope = this.scope = vm.createContext({
              sampleRate: this.sampleRate, currentFrame: 0,
              AudioWorkletProcessor: class { constructor() { this.port = scope.nextPort; } },
              registerProcessor: (name, cls) => registry.set(name, cls),
            });
            vm.runInContext(blobs.get(url), scope);
            return Promise.resolve();
          },
        };
      }
    }
    createGain() {
      const node = new Node(this);
      node.gain = { value: 1, setTargetAtTime(value) { this.value = value; } };
      this.nodes.push(node);
      return node;
    }
    createScriptProcessor(size) {
      const node = new Node(this);
      this.scriptSizes.push(size);
      this.nodes.push(node);
      return node;
    }
    setSinkId(sinkId) {
      this.sinkCalls.push(sinkId);
      this.sinkId = sinkId;
      return Promise.resolve();
    }
    createMediaElementSource(el) {
      if (el.owner) throw new Error('media element already has an owner');
      el.owner = this;
      return new Node(this);
    }
    createMediaStreamDestination() {
      const node = new Node(this);
      node.track = { stopped: false, stop() { this.stopped = true; } };
      node.stream = { getTracks: () => [node.track] };
      return node;
    }
    createMediaStreamSource(stream) { const node = new Node(this); node.stream = stream; return node; }
    addEventListener(type, fn) { this.events.set(type, fn); }
    close() { this.state = 'closed'; this.events.get('statechange')?.(); }
  }
  class Port {
    constructor() { this.peer = null; this.onmessage = null; }
    postMessage(data) { const p = this.peer; Promise.resolve().then(() => p.onmessage && p.onmessage({ data })); }
  }
  class MessageChannel {
    constructor() { this.port1 = new Port(); this.port2 = new Port(); this.port1.peer = this.port2; this.port2.peer = this.port1; }
  }
  class WorkletNode extends Node {
    constructor(context, name) {
      super(context);
      this.port = new Port();
      const other = new Port();
      this.port.peer = other; other.peer = this.port;
      context.scope.nextPort = other;
      this.processor = new (context.registry.get(name))();
      context.workletNode = this;
    }
  }
  class Blob { constructor(parts) { this.text = parts.join(''); } }
  class WorkerSocket {
    constructor(url) { workerSockets.push(this); this.url = url; this.readyState = 0; this.bufferedAmount = 0; this.sent = []; }
    send(value) { this.sent.push(value); }
    open() { this.readyState = 1; this.onopen(); }
  }
  class Worker {
    constructor(url) {
      if (opts.workerMode === 'throws') throw new Error('worker-src blocked');
      workers.push(this);
      this.self = { postMessage: (data) => Promise.resolve().then(() => this.onmessage && this.onmessage({ data })) };
      if (opts.workerMode === 'error') { Promise.resolve().then(() => this.onerror && this.onerror(new Error('blocked'))); return; }
      const scope = vm.createContext({ self: this.self, WebSocket: WorkerSocket, JSON, Date, Math, Float32Array, ArrayBuffer, DataView });
      vm.runInContext(blobs.get(url), scope);
    }
    postMessage(data) { Promise.resolve().then(() => this.self.onmessage && this.self.onmessage({ data })); }
    terminate() { this.dead = true; }
  }
  class Media { constructor() { this.paused = false; this.duration = 30; } }
  class Socket {
    constructor() { sockets.push(this); this.readyState = 1; this.bufferedAmount = 0; this.sent = []; }
    send(value) { this.sent.push(value); }
  }
  const urls = {
    createObjectURL(blob) { const u = 'blob:' + blobs.size; blobs.set(u, blob.text); return u; },
    revokeObjectURL() {},
  };
  const extra = {};
  if (opts.worker) Object.assign(extra, { Worker, MessageChannel });
  if (opts.worker || opts.worklet) Object.assign(extra, { Blob, URL: urls });
  if (opts.worklet) extra.AudioWorkletNode = WorkletNode;
  const environment = vm.createContext({
    ...extra,
    window: {}, AudioNode: Node, AudioContext: Context, HTMLMediaElement: Media, WebSocket: Socket,
    document: {
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      querySelectorAll: () => [],
    },
    setInterval() { return 1; }, clearInterval() {}, setTimeout() {},
  });
  let source = fs.readFileSync(path.join(__dirname, '../../desktop/src-tauri/src/browser_capture.js'), 'utf8');
  // browser.rs::create replaces the bare placeholder with true or false; unreplaced = script mode.
  if (nativeFlag !== undefined) source = source.replaceAll('__VEXT_NATIVE__', String(nativeFlag));
  const originalConnect = Node.prototype.connect, originalDisconnect = Node.prototype.disconnect;
  const originalMedia = Context.prototype.createMediaElementSource;
  vm.runInContext(source, environment);
  return { listeners, sockets, contexts, workerSockets, workers, Node, Context, Media, originalConnect, originalDisconnect, originalMedia, environment };
}

async function main() {
  const { listeners, sockets, contexts, Node, Context, Media } = build();
  const play = async el => {
    for (const fn of listeners.get('play')) fn({ type: 'play', target: el });
    await Promise.resolve();
  };
  const site = new Context();
  const media = new Media();
  const siteSource = site.createMediaElementSource(media);
  assert.equal(siteSource.connect(site.destination, 0, 0), site.destination, 'connect return preserves native destination');
  const sink = siteSource.edges[0].destination;
  assert.notEqual(sink, site.destination, 'page-owned graph cannot bypass capture to speakers');
  assert.equal(sink.context, site);
  const capture = contexts[1];
  const processor = capture.nodes.find(n => 'onaudioprocess' in n);
  assert.deepEqual([...capture.scriptSizes], [4096], 'fallback ScriptProcessor uses ~85 ms blocks at 48 kHz');
  assert.equal(capture.sinkCalls.length, 1);
  assert.equal(capture.sinkCalls[0], '', 'an unrouted capture context keeps the browser default sink');
  const dry = capture.nodes.find(n => n.gain?.value === 1);
  assert.equal(sockets.length, 1, 'one backend connection for all page graphs');
  assert.equal(processor.edges.length, 0, 'idle capture does not run main-thread callbacks');
  await play(media);
  assert.equal(media.owner, site, 'site-owned media is not claimed a second time');
  assert.equal(contexts.length, 2);
  // Plain <video>/<audio> when neither routed nor tapped stays unhooked (native browser playback).
  const plainMedia = new Media();
  const socket = sockets[0];
  socket.onmessage({ data: JSON.stringify({ rate: 44100, route: false, tap: false }) });
  await play(plainMedia);
  assert.equal(plainMedia.owner, undefined, 'unrouted/untapped media is not hijacked into WebAudio');
  socket.onmessage({ data: JSON.stringify({ rate: 48000, route: true, tap: false }) });
  assert.equal(plainMedia.owner, capture, 'routing hooks waiting media elements on demand');
  assert.equal(dry.gain.value, 0, 'plugin routing mutes the page output');
  assert.equal(capture.sinkCalls.at(-1)?.type, 'none', 'routing detaches Chromium from the Windows default audio device');
  assert.equal(processor.edges.length, 1, 'routing starts capture callbacks');
  let reads = 0;
  const event = { playbackTime: 0, inputBuffer: { getChannelData() { reads++; return new Float32Array(4096).fill(0.25); } } };
  socket.bufferedAmount = 48000 * 8;
  for (let i = 0; i < 1000; i++) processor.onaudioprocess(event);
  assert.equal(reads, 0, 'stalled sockets drop before reading/allocating blocks');
  socket.bufferedAmount = 0;
  processor.onaudioprocess(event);
  const audio = packets(socket);
  assert.equal(audio.length, 1);
  assert.equal(socket.sent.find(m => typeof m !== 'string').byteLength, 24 + 4096 * 8, 'a whole ScriptProcessor block follows its 24-byte header');
  assert.equal(audio[0].magic, 'VXA1');
  assert.equal(audio[0].seq, 1000, 'the 1000 dropped blocks spent their packet numbers: the backend sees the loss in seq too');
  assert.equal(audio[0].frame, 0);
  assert.equal(audio[0].rate, 44100, 'the header carries the capture context rate');
  assert.equal(audio[0].channels, 2);
  assert.equal(audio[0].frames, 4096);
  assert.equal(audio[0].pcm[0], 0.25);
  assert.equal(audio[0].pcm.length, 4096 * 2);
  const gapText = texts(socket).filter(m => 'gaps' in m);
  assert(gapText.length >= 1 && gapText.at(-1).gaps >= 1, 'dropped blocks are reported as gaps (at most once a second)');
  // A lost callback after sound started is crossfaded from the previous sample instead of stepping.
  const jumpEvent = { playbackTime: 0.5, inputBuffer: { getChannelData() { return new Float32Array(4096).fill(-0.5); } } };
  processor.onaudioprocess(jumpEvent);
  const afterGap = packets(socket)[1];
  assert.equal(afterGap.seq, 1001);
  assert.equal(afterGap.frame, Math.round(0.5 * 44100), 'the frame counter is the callback clock, so the page and the backend agree on the gap');
  assert.equal(afterGap.pcm[0], 0.25, 'gap splice starts from previous sample');
  assert(Math.abs(afterGap.pcm[2 * 96] - (-0.5)) < 1e-6, 'gap crossfade finishes cleanly');
  socket.onmessage({ data: JSON.stringify({ route: false, tap: true }) });
  assert.equal(dry.gain.value, 1, 'analysis tap keeps the page audible');
  assert.equal(capture.sinkCalls.at(-1), '', 'an unrouted context returns to the browser default sink');
  assert.equal(processor.edges.length, 1);
  socket.onmessage({ data: JSON.stringify({ tap: false }) });
  assert.equal(processor.edges.length, 0, 'stopping tap disconnects the idle processor');
  socket.onmessage({ data: JSON.stringify({ tap: true }) });
  assert.equal(processor.edges.length, 1, 'tap restarts without duplicate connections');
  siteSource.disconnect(site.destination, 0, 0);
  assert.equal(siteSource.edges.length, 0, 'disconnect(destination) follows redirected edge');
  siteSource.connect(site.destination);
  assert.equal(siteSource.edges[0].destination, sink, 'same context reuses its bridge');
  const other = new Context();
  new Node(other).connect(other.destination);
  assert.equal(contexts.length, 3, 'multiple page contexts share one capture context');
  assert.equal(sockets.length, 1);
  const ordinary = new Node(site), target = new Node(site);
  assert.equal(ordinary.connect(target), target);
  assert.equal(ordinary.edges[0].destination, target, 'internal page graph is untouched');
  const offline = { createMediaStreamDestination() { throw new Error('offline must not be intercepted'); } };
  offline.destination = new Node(offline);
  const offlineSource = new Node(offline);
  offlineSource.connect(offline.destination);
  assert.equal(offlineSource.edges[0].destination, offline.destination);
  site.close();
  assert(sink.track.stopped, 'closing page context releases the bridge stream');
  socket.onclose();
  assert.equal(dry.gain.value, 1, 'backend disconnect restores native sound');
  assert.equal(processor.edges.length, 0);
  console.log('PASS: browser Web Audio routing, media ownership, multi-context mixing, idle capture, backpressure and bridge cleanup');
  await workletWorkerMode();
  await workerFallbacks();
  await nativeMode();
}

// AudioWorklet -> MessageChannel -> Worker that owns the socket: the main thread never touches audio.
async function workletWorkerMode() {
  const env = build(undefined, { worker: true, worklet: true });
  const { listeners, sockets, contexts, workerSockets, workers, Media, environment } = env;
  environment.window.__vextBypass = true;
  const el = new Media();
  el.paused = false; el.currentTime = 0; el.ended = false; el.playbackRate = 1;
  for (const fn of listeners.get('play')) fn({ type: 'play', target: el });
  await flush();
  assert.equal(workers.length, 1, 'one capture worker');
  assert.equal(sockets.length, 0, 'the main thread opens no audio socket: the worker owns it');
  assert.equal(workerSockets.length, 1);
  assert.equal(workerSockets[0].url, '__VEXT_AUDIO_URL__', 'the worker connects to the backend address (browser.rs bakes it in)');
  const ws = workerSockets[0];
  ws.sent.length = 0;
  ws.open();
  await flush();
  assert.deepEqual(texts(ws)[0], { role: 'page' }, 'text goes through the worker socket, role first');
  assert(texts(ws).some(m => m.media && m.media.playing === true), 'the player state is reported through the worker');
  // the backend's route message reaches the page through the worker and starts the capture
  ws.onmessage({ data: JSON.stringify({ rate: 48000, route: true, tap: false }) });
  await flush();
  assert.equal(contexts.length, 1);
  assert.equal(el.owner, contexts[0], 'routing hooks the media element');
  const ctx = contexts[0];
  assert(ctx.registry.has('vext-tap'), 'the worklet module loaded');
  await flush();
  const node = ctx.workletNode, processor = node.processor;
  assert(node, 'the worklet node replaced the ScriptProcessor');
  assert.notEqual(processor.out, processor.port, 'the processor posts straight to the worker\'s port');
  // The audio thread: 8 render quanta of 128 frames make one 1024-frame block.
  const quantum = (value) => [new Float32Array(128).fill(value), new Float32Array(128).fill(-value)];
  const run = (first, count, value) => {
    for (let k = 0; k < count; k++) {
      ctx.scope.currentFrame = (first + k) * 128;
      processor.process([quantum(value)]);
    }
  };
  run(0, 8, 0.25);
  await flush();
  assert.equal(sockets.length, 0);
  let sent = packets(ws);
  assert.equal(sent.length, 1, 'one packet per 1024 frames, built in the worker');
  assert.deepEqual([sent[0].magic, sent[0].seq, sent[0].frame, sent[0].channels, sent[0].frames], ['VXA1', 0, 0, 2, 1024]);
  assert.equal(sent[0].rate, ctx.sampleRate);
  assert.deepEqual([sent[0].pcm[0], sent[0].pcm[1], sent[0].pcm[2046], sent[0].pcm[2047]], [0.25, -0.25, 0.25, -0.25], 'interleaved L/R');
  run(8, 8, 0.5);
  await flush();
  sent = packets(ws);
  assert.deepEqual([sent[1].seq, sent[1].frame], [1, 1024], 'contiguous blocks: next seq, frame counter advances by 1024');
  assert.equal(texts(ws).filter(m => 'gaps' in m).length, 0, 'no loss, no gap report');
  // the page stalls: 8 quanta are never rendered -> the frame counter jumps by one whole block
  run(24, 8, -0.5);
  await flush();
  sent = packets(ws);
  assert.deepEqual([sent[2].seq, sent[2].frame], [2, 3072]);
  assert.equal(texts(ws).filter(m => 'gaps' in m).at(-1).gaps, 1, 'one lost block, counted exactly from the frame counter');
  assert.equal(sent[2].pcm[0], 0.5, 'the block after a gap starts from the last sample sent (crossfade)');
  assert(Math.abs(sent[2].pcm[2 * 96] - (-0.5)) < 1e-6);
  // a source with no input (paused) is not a loss
  processor.process([[]]);
  run(40, 8, 0.1);
  await flush();
  sent = packets(ws);
  assert.equal(sent[3].frame, 40 * 128 + 1024 - 1024, 'frame counter of the first frame of the block');
  assert.equal(texts(ws).filter(m => 'gaps' in m).at(-1).gaps, 1, 'a silent source is a resync, not a gap');
  // not routed any more (and not tapped): nothing leaves
  ws.onmessage({ data: JSON.stringify({ route: false, tap: false }) });
  await flush();
  const before = ws.sent.length;
  run(48, 8, 0.3);
  await flush();
  assert.equal(ws.sent.length, before, 'blocks are dropped in the worker while nothing is routed or tapped');
  ws.onmessage({ data: JSON.stringify({ route: true }) });
  await flush();
  const capture = texts(ws).filter(m => m.capture).at(-1).capture;
  assert.deepEqual(capture, { mode: 'worklet', worker: true, bypass_csp: true }, 'the capture mode is reported to the backend');
  // a stalled socket: packets are dropped (and counted) instead of queueing without bound
  ws.bufferedAmount = 48000 * 8;
  const n = ws.sent.length;
  run(56, 8, 0.3);
  await flush();
  assert.equal(ws.sent.length, n, 'a stalled socket gets no audio');
  ws.bufferedAmount = 0;
  run(64, 8, 0.3);
  await flush();
  const resumed = packets(ws).at(-1);
  assert.equal(resumed.seq, sent[3].seq + 2, 'the dropped packet spent its seq number');
  console.log('PASS: AudioWorklet -> MessageChannel -> Worker builds 24-byte-header packets, counts gaps, applies backpressure');
}

// No Worker / a Worker that fails / a blocked worklet: the main thread (or the ScriptProcessor) still captures.
async function workerFallbacks() {
  // 1. Worker constructor throws: main thread owns the socket, the worklet posts to it.
  let env = build(undefined, { worker: true, worklet: true, workerMode: 'throws' });
  let el = new env.Media();
  for (const fn of env.listeners.get('play')) fn({ type: 'play', target: el });
  await flush();
  assert.equal(env.sockets.length, 1, 'no Worker: a plain socket on the main thread');
  let ws = env.sockets[0];
  ws.sent.length = 0;
  ws.onopen();
  ws.onmessage({ data: JSON.stringify({ rate: 48000, route: true, tap: false }) });
  await flush();
  let ctx = env.contexts[0];
  let processor = ctx.workletNode.processor;
  assert.equal(processor.out, processor.port, 'the worklet posts to the main thread');
  for (let k = 0; k < 8; k++) { ctx.scope.currentFrame = k * 128; processor.process([[new Float32Array(128).fill(0.5), new Float32Array(128).fill(0.5)]]); }
  await flush();
  assert.equal(packets(ws).length, 1);
  assert.deepEqual([packets(ws)[0].magic, packets(ws)[0].frames], ['VXA1', 1024]);
  assert.deepEqual(texts(ws).filter(m => m.capture).at(-1).capture, { mode: 'worklet', worker: false, bypass_csp: false });

  // 2. The Worker starts but errors (worker-src blocked): the socket is rebuilt on the main thread.
  env = build(undefined, { worker: true, worklet: 'blocked', workerMode: 'error' });
  el = new env.Media();
  for (const fn of env.listeners.get('play')) fn({ type: 'play', target: el });
  await flush();
  assert.equal(env.workers.length, 1);
  assert.equal(env.workers[0].dead, true, 'the failed worker is terminated');
  assert.equal(env.sockets.length, 1, 'the main thread took the connection over');
  ws = env.sockets[0];
  ws.sent.length = 0;
  ws.onopen();
  assert.deepEqual(texts(ws)[0], { role: 'page' });

  // 3. Worker fine, worklet blocked (CSP): the ScriptProcessor feeds the worker, header included.
  env = build(undefined, { worker: true, worklet: 'blocked' });
  el = new env.Media();
  el.paused = false; el.currentTime = 0; el.ended = false; el.playbackRate = 1;
  for (const fn of env.listeners.get('play')) fn({ type: 'play', target: el });
  await flush();
  const wsock = env.workerSockets[0];
  wsock.open();
  wsock.onmessage({ data: JSON.stringify({ rate: 48000, route: true, tap: false }) });
  await flush();
  ctx = env.contexts[0];
  const script = ctx.nodes.find(n => 'onaudioprocess' in n);
  assert(script && !ctx.workletNode, 'the ScriptProcessor stays');
  assert.deepEqual(texts(wsock).filter(m => m.capture).at(-1).capture, { mode: 'script', worker: true, bypass_csp: false });
  wsock.sent.length = 0;
  script.onaudioprocess({ playbackTime: 1, inputBuffer: { getChannelData: (c) => new Float32Array(4096).fill(c ? 0.5 : 0.25) } });
  await flush();
  const p = packets(wsock);
  assert.equal(p.length, 1);
  assert.deepEqual([p[0].magic, p[0].frames, p[0].frame, p[0].pcm[0], p[0].pcm[1]], ['VXA1', 4096, ctx.sampleRate, 0.25, 0.5]);
  console.log('PASS: capture falls back from Worker to main thread, and from worklet to ScriptProcessor');
}

// __VEXT_NATIVE__ = true: media control only, the page's audio is never touched.
async function nativeMode() {
  const env = build(true);
  const { listeners, sockets, contexts, Node, Context, Media } = env;
  assert.equal(Node.prototype.connect, env.originalConnect, 'AudioNode.prototype.connect is not patched');
  assert.equal(Node.prototype.disconnect, env.originalDisconnect, 'AudioNode.prototype.disconnect is not patched');
  assert.equal(Context.prototype.createMediaElementSource, env.originalMedia, 'createMediaElementSource is not patched');
  const fire = async (type, el) => {
    for (const fn of listeners.get(type) || []) fn({ type, target: el });
    await Promise.resolve();
  };
  const el = new Media();
  el.paused = false; el.currentTime = 1; el.ended = false; el.playbackRate = 1;
  let played = 0, paused = 0;
  el.play = () => { played++; el.paused = false; return Promise.resolve(); };
  el.pause = () => { paused++; el.paused = true; };
  await fire('play', el);
  assert.equal(contexts.length, 0, 'no AudioContext is created');
  assert.equal(el.owner, undefined, 'the media element is never claimed');
  assert.equal(sockets.length, 1, 'one control connection');
  const ws = sockets[0];
  ws.sent.length = 0;  // the mock socket is open from the start; a real one is CONNECTING until onopen
  ws.onopen();
  assert.deepEqual(JSON.parse(ws.sent[0]), { role: 'control' }, 'announces itself as control before anything else');
  const media = ws.sent.map(m => typeof m === 'string' ? JSON.parse(m) : null).filter(m => m && m.media);
  assert(media.length >= 1 && media[0].media.playing === true, 'player state is reported');
  assert(ws.sent.every(m => typeof m === 'string'), 'never sends audio frames');
  // routing/tap messages do not create capture; media control still works
  ws.onmessage({ data: JSON.stringify({ rate: 48000, route: true, tap: true }) });
  assert.equal(contexts.length, 0, 'route/tap do not create a context in native mode');
  assert.equal(el.owner, undefined);
  ws.onmessage({ data: JSON.stringify({ media: { action: 'pause' } }) });
  assert.equal(paused, 1);
  ws.onmessage({ data: JSON.stringify({ media: { action: 'seek', t: 12 } }) });
  assert.equal(el.currentTime, 12);
  ws.onmessage({ data: JSON.stringify({ media: { action: 'toggle' } }) });
  assert.equal(played, 1);
  // a failed native capture: the script takes over by itself
  ws.onmessage({ data: JSON.stringify({ native: 'failed', rate: 48000, route: true, tap: false }) });
  const roles = ws.sent.filter(m => typeof m === 'string' && m.includes('role')).map(m => JSON.parse(m).role);
  assert.equal(roles.at(-1), 'page', 'tells the backend it captures itself now');
  assert(Node.prototype.connect !== env.originalConnect, 'bridges are installed after the fallback');
  const next = new Media();
  next.paused = false;
  await fire('play', next);
  assert.equal(contexts.length >= 1, true, 'script capture works after the fallback');
  assert.equal(next.owner, contexts[0], 'new media is captured after the fallback');
  console.log('PASS: native mode is media control only and falls back to script capture on failure');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
