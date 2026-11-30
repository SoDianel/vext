// Real headless Chromium UI test for app/static/js/analyzer.js (the Analyzer
// section's shell: view switching, settings window, capture menu, keyboard,
// and the Spectrum/Spectrogram views fed real audio through a fake bus).
// Unlike the wave5_vm declaration-fragment tests elsewhere in this goal, this
// loads the *whole* production file via <script src>, so V8/CDP coverage maps
// straight back to app/static/js/analyzer.js's own line numbers.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { startCoverage, collectCoverage } from '../sonarqube/js_coverage_client.mjs';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

const fixtureHtml = `<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    body { margin: 0; font-family: sans-serif; }
    #an-root { width: 900px; height: 600px; }
  </style>
</head>
<body>
  <div id="an-root"></div>
  <script>
    window.__STATE__ = { toasts: [], apiCalls: [], playgroundDescribe: '' };
    window.VEXT = {
      API_BASE: '',
      _sections: {},
      registerSection(name, impl) { this._sections[name] = impl; },
      escHtml(s) { return String(s == null ? '' : s).replaceAll(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); },
      toast(msg, err) { window.__STATE__.toasts.push({ msg, err: !!err }); },
      isTauri() { return false; },
      async api(url, opts) { window.__STATE__.apiCalls.push({ url, opts }); return { path: 'C:\\\\fake.png' }; },
      playground: {
        isPatcher: () => false,
        hasFile: () => true,
        isPlaying: () => false,
        tab: () => 'file',
        canPlay: () => true,
        playing: () => false,
        async playPause() {},
        timeline: () => ({ kind: 'file', has: true, duration: 10, position: 1, playing: false, buffering: false, sel: null, loop: 'off', title: 'take.wav', track: null }),
        seek() {}, select() {}, setLoop() {},
        async toggle() {}, stop() {},
        describe: () => window.__STATE__.playgroundDescribe,
      },
    };
    // A fake bus with the real audio-bus.js shape (subscribe/unsubscribe/onStatus/status/wanted),
    // driven directly from the test instead of a real WebSocket: the Analyzer section only ever
    // calls these, never reaches into the transport underneath.
    window.__STATE__.busStatus = { source: 'file', plugin: 'Fixture EQ', rate: 48000, bypass: false, playing: true, has_before: true, has_after: true, patcher: false };
    window.__STATE__.busSubs = [];
    window.__STATE__.statusSubs = [];
    window.VEXT.audioBus = {
      subscribe(fn) { window.__STATE__.busSubs.push(fn); },
      unsubscribe(fn) { window.__STATE__.busSubs = window.__STATE__.busSubs.filter(f => f !== fn); },
      onStatus(fn) { window.__STATE__.statusSubs.push(fn); return () => { window.__STATE__.statusSubs = window.__STATE__.statusSubs.filter(f => f !== fn); }; },
      status() { return window.__STATE__.busStatus; },
      wanted() { return window.__STATE__.busSubs.length > 0; },
      pushLocal() {},
    };
  </script>
  <script src="/static/js/analyzer-dsp.js"></script>
  <script src="/static/js/analyzer-knob.js"></script>
  <script src="/static/js/analyzer-timeline.js"></script>
  <script src="/static/js/analyzer-stereo.js"></script>
  <script src="/static/js/analyzer-waveform.js"></script>
  <script src="/static/js/analyzer.js"></script>
</body>
</html>`;

const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://127.0.0.1');
  if (url.pathname === '/') {
    res.setHeader('Content-Type', 'text/html; charset=utf-8');
    return res.end(fixtureHtml);
  }
  if (url.pathname.startsWith('/static/')) {
    const rel = url.pathname.replace(/^\/static\//, '');
    const file = path.resolve(root, 'app/static', rel);
    const staticRoot = path.resolve(root, 'app/static') + path.sep;
    if (!file.startsWith(staticRoot) || !fs.existsSync(file)) {
      res.statusCode = 404;
      return res.end();
    }
    res.setHeader('Content-Type', 'text/javascript; charset=utf-8');
    return fs.createReadStream(file).pipe(res);
  }
  res.statusCode = 404;
  res.end();
});

await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
const port = server.address().port;

const free = net.createServer();
await new Promise((resolve) => free.listen(0, '127.0.0.1', resolve));
const debugPort = free.address().port;
await new Promise((resolve) => free.close(resolve));

const chrome = process.env.VEXT_TEST_CHROME
  || path.join(process.env.LOCALAPPDATA, 'ms-playwright/chromium_headless_shell-1252/chrome-headless-shell-win64/chrome-headless-shell.exe');
const browser = spawn(chrome, ['--headless', '--disable-gpu', `--remote-debugging-port=${debugPort}`, 'about:blank'], {
  windowsHide: true,
  stdio: 'ignore',
});
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

let ws;
try {
  let targets;
  for (let i = 0; i < 100; i++) {
    try {
      targets = await (await fetch(`http://127.0.0.1:${debugPort}/json`)).json();
      if (targets.length) break;
    } catch {}
    await sleep(100);
  }
  if (!targets?.length) throw new Error('Chromium did not start');

  ws = new WebSocket(targets[0].webSocketDebuggerUrl);
  await new Promise((resolve) => ws.addEventListener('open', resolve));
  let seq = 0;
  const pending = new Map();
  const errors = [];
  ws.addEventListener('message', (event) => {
    const msg = JSON.parse(event.data);
    if (msg.id && pending.has(msg.id)) {
      pending.get(msg.id)(msg);
      pending.delete(msg.id);
    }
    if (msg.method === 'Runtime.exceptionThrown') errors.push(msg.params.exceptionDetails);
  });
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++seq;
    const timer = setTimeout(() => reject(new Error(`${method} timeout`)), 20000);
    pending.set(id, (msg) => { clearTimeout(timer); resolve(msg); });
    ws.send(JSON.stringify({ id, method, params }));
  });
  const ev = async (code) => {
    const answer = await send('Runtime.evaluate', {
      expression: `(async () => { ${code} })()`,
      awaitPromise: true,
      returnByValue: true,
    });
    if (answer.result.exceptionDetails) throw new Error(JSON.stringify(answer.result.exceptionDetails));
    return answer.result.result.value;
  };

  await send('Runtime.enable');
  await send('Page.enable');
  await startCoverage(send);
  await send('Emulation.setDeviceMetricsOverride', { width: 1024, height: 768, deviceScaleFactor: 1, mobile: false });
  await send('Page.navigate', { url: `http://127.0.0.1:${port}/` });
  await sleep(300);

  const result = await ev(`
    function sine(n, rate, freq = 1000) {
      const out = new Float32Array(2 * n);
      for (let i = 0; i < n; i++) { const s = Math.sin(2 * Math.PI * freq * i / rate); out[2 * i] = s; out[2 * i + 1] = s * 0.8; }
      return out;
    }
    const el = document.getElementById('an-root');
    const sec = VEXT._sections.analyzer;
    sec.load(el);
    const hasShell = !!el.querySelector('.an-views');
    const initialViews = [...el.querySelectorAll('[data-views] button')].map(b => b.dataset.val);

    // Feed a few packets of real-looking stereo audio to the subscribed bus callback
    // (onFrames): this drives feed()/draw() on whichever view is active (Spectrum first).
    const frame = sine(2048, 48000, 1000);
    let run = 'live:1';
    for (let i = 0; i < 6; i++) {
      for (const fn of __STATE__.busSubs) {
        fn({ flags: 9, run, rate: 48000, same: true, n: 2048, before: frame, after: frame, endFrame: 2048 * (i + 1) });
      }
      await new Promise(r => requestAnimationFrame(r));
    }
    await new Promise(r => setTimeout(r, 60));
    const spectrumHasCanvas = el.querySelectorAll('.an-pane canvas').length > 0;

    // Switch to Spectrogram and feed more (exercises the raster-cache path: ensureRasterCache,
    // evictOldColumns, mergeColumnLevels, paintColumns, paintBand, drawBandGrid, paintAll).
    el.querySelector('[data-views] [data-val="spectrogram"]')?.click();
    for (let i = 0; i < 10; i++) {
      for (const fn of __STATE__.busSubs) {
        fn({ flags: 9, run, rate: 48000, same: true, n: 2048, before: frame, after: frame, endFrame: 2048 * (i + 7) });
      }
      await new Promise(r => requestAnimationFrame(r));
    }
    await new Promise(r => setTimeout(r, 60));

    // Open/close the Settings window (renderSettings, showSetwin, drag).
    el.querySelector('[data-act="settings-close"]');
    const settingsBtn = el.querySelector('[data-pane-action="settings"]') || el.querySelector('.an-settings [data-act]');
    el.querySelector('.an-settings')?.click();
    const setwinHead = el.querySelector('.an-setwin-head');
    if (setwinHead) {
      setwinHead.dispatchEvent(new PointerEvent('pointerdown', { button: 0, pointerId: 9, clientX: 10, clientY: 10, bubbles: true }));
      document.dispatchEvent(new PointerEvent('pointermove', { pointerId: 9, clientX: 40, clientY: 50, bubbles: true }));
      document.dispatchEvent(new PointerEvent('pointerup', { pointerId: 9, bubbles: true }));
    }

    // Signal picker, Freeze, Reset, capture menu open+close, colors menu, help menu (onClick's
    // switch over data-act, plus the early-return branches before it).
    const clicks = [];
    for (const sel of ['[data-act="freeze"]', '[data-act="capture"]', '[data-act="capture-before"]',
      '[data-act="colors"]', '[data-act="help"]', '[data-act="reset"]']) {
      const b = el.querySelector(sel);
      if (b) { b.click(); clicks.push(sel); }
    }
    document.body.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));

    // Switch layout to split and back, and the signal selector, if present.
    const seg = [...el.querySelectorAll('[data-seg] button')];
    for (const b of seg.slice(0, 6)) b.click();

    // Keyboard: Escape closes popups; Space is swallowed only while the Analyzer owns focus.
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));

    sec.unload();
    el.innerHTML = '';
    sec.load(el);
    sec.unload();

    return { hasShell, initialViewsCount: initialViews.length, spectrumHasCanvas, clicks, toasts: __STATE__.toasts.length };
  `);
  assert.equal(result.hasShell, true);
  assert.ok(result.initialViewsCount >= 2, 'the view switch lists at least Spectrum and Spectrogram');
  assert.equal(result.spectrumHasCanvas, true);
  assert.ok(result.clicks.length >= 3, `expected several data-act clicks to find their buttons, got ${JSON.stringify(result.clicks)}`);

  assert.equal(errors.length, 0, `Uncaught page errors: ${JSON.stringify(errors)}`);
  await collectCoverage(send, root, 'sonar-goal-frontend-a-analyzer-ui');
  console.log('PASS test_sonar_goal_frontend_a_analyzer_ui.mjs');
} finally {
  if (ws) ws.close();
  browser.kill();
  server.close();
}
