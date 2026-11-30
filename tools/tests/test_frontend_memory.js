// Headless lifecycle/backpressure regression checks; run with node.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const read = name => fs.readFileSync(path.join(__dirname, '../..', name), 'utf8');

async function waveformLifecycle() {
  const observers = new Set(), mediaListeners = new Set(), rafs = new Map(), pending = [];
  let nextRaf = 0;
  class Element {
    constructor() { this.children = new Map(); this.clientWidth = 800; this.width = 800; this.height = 200; }
    querySelector(key) {
      if (!this.children.has(key)) this.children.set(key, new Element());
      return this.children.get(key);
    }
    addEventListener() {}
    getContext() { return {}; }
    remove() { this.removed = true; }
  }
  class Observer {
    observe() { observers.add(this); }
    disconnect() { observers.delete(this); }
  }
  const VEXT = {};
  const context = vm.createContext({
    window: { VEXT, matchMedia: () => ({
      addEventListener: (_, fn) => mediaListeners.add(fn),
      removeEventListener: (_, fn) => mediaListeners.delete(fn),
    }) },
    VEXT,
    document: { createElement: () => new Element(), documentElement: {} },
    ResizeObserver: Observer, MutationObserver: Observer, AbortController, URLSearchParams,
    requestAnimationFrame: fn => { rafs.set(++nextRaf, fn); return nextRaf; },
    cancelAnimationFrame: id => rafs.delete(id),
    fetch: (_, options) => new Promise(resolve => pending.push({ resolve, signal: options.signal })),
  });
  vm.runInContext(read('app/static/js/playground-wave.js'), context);
  for (let i = 0; i < 30; i++) {
    const wave = VEXT.WaveView.create(new Element());
    wave.setSource({ rate: 48000, frames: 48000, version: i });
    wave.scrollBy(0.1); // requests another fetch after the in-flight one
    assert.equal(observers.size, 2);
    assert.equal(mediaListeners.size, 1);
    const request = pending.at(-1);
    wave.destroy();
    wave.destroy(); // cleanup is idempotent
    assert(request.signal.aborted);
    assert.equal(observers.size, 0);
    assert.equal(mediaListeners.size, 0);
    assert.equal(rafs.size, 0);
    assert(wave.el.removed);
    // Even a response racing with abort cannot redraw or start another fetch.
    const count = pending.length;
    request.resolve({ ok: true, arrayBuffer: async () => new ArrayBuffer(16) });
    for (let n = 0; n < 10; n++) await Promise.resolve();
    assert.equal(pending.length, count);
    assert.equal(rafs.size, 0);
  }
}

async function captureBackpressure() {
  const listeners = new Map(), sockets = [], nodes = [];
  class Media {
    constructor() { this.paused = false; this.duration = 30; }
  }
  class Socket {
    constructor() { this.readyState = 1; this.bufferedAmount = 0; this.sent = []; sockets.push(this); }
    send(value) { this.sent.push(value); }
  }
  class AudioContext {
    constructor() { this.sampleRate = 48000; this.state = 'running'; }
    createGain() { return { gain: { setTargetAtTime() {} }, connect() {} }; }
    createScriptProcessor() { const node = { connect() {}, disconnect() {} }; nodes.push(node); return node; }
    createMediaElementSource() { return { connect() {} }; }
  }
  const context = vm.createContext({
    window: {}, HTMLMediaElement: Media, WebSocket: Socket, AudioContext,
    document: { addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    } },
    setInterval() { return 1; }, clearInterval() {}, setTimeout() {},
  });
  vm.runInContext(read('desktop/src-tauri/src/browser_capture.js'), context);
  const el = new Media();
  for (const fn of listeners.get('play')) fn({ type: 'play', target: el });
  await Promise.resolve();
  const socket = sockets[0];
  socket.onmessage({ data: JSON.stringify({ rate: 48000, tap: true }) });
  const event = { playbackTime: 0, inputBuffer: { getChannelData: () => new Float32Array(2048) } };
  const audioMessages = () => socket.sent.filter(value => typeof value !== 'string');
  socket.bufferedAmount = 48000 * 8;
  for (let i = 0; i < 1000; i++) nodes[0].onaudioprocess(event);
  assert.equal(audioMessages().length, 0, 'a stalled socket must not accumulate audio');
  socket.bufferedAmount = 0;
  nodes[0].onaudioprocess(event);
  assert.equal(audioMessages().length, 1, 'capture resumes when the socket drains');
  // VXA1 packet: 24-byte header (the frame count is its last u16), then interleaved float32 stereo.
  const packet = audioMessages()[0];
  const frames = new DataView(packet.buffer || packet, packet.byteOffset || 0).getUint16(22, true);
  assert(frames >= 2048, 'the resumed packet carries at least the block that arrived');
  assert.equal(packet.byteLength, 24 + frames * 2 * 4);
}

(async () => {
  await waveformLifecycle();
  await captureBackpressure();
  console.log('PASS: waveform disposal, late responses, repeated lifecycle and browser audio backpressure');
})().catch(error => { console.error(error); process.exitCode = 1; });
