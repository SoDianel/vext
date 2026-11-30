// Headless Chromium test for the plugin frame's info button (app/static/plugin-frame.html, js/plugin-frame.js,
// css/plugin-frame.css): the popover shows the plugin's Buffer, CPU and dropouts from the same host poll the
// frame already makes (GET /api/plugins/{id}/host, once a second); dashes while the host is paused or the backend
// is unavailable; the overload warning after two reports above 100 % CPU; the popover opens on focus or hover
// and stays inside the title bar (the editor is a native window below the bar, so nothing may open down there).
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

// What the backend answers for the frame's plugin. The test changes it between steps; each poll is one report.
let hostState = { state: 'open', audio: { target_ms: 10, load_pct: 12.4, starves: 0, xruns: 0, seq: 0 } };
let polls = 0;

const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://127.0.0.1');
  if (url.pathname === '/api/plugins/7/host') {
    polls += 1;
    if (hostState.audio) hostState = { ...hostState, audio: { ...hostState.audio, seq: hostState.audio.seq + 1 } };
    res.setHeader('Content-Type', 'application/json');
    return res.end(JSON.stringify(hostState));
  }
  if (url.pathname.startsWith('/static/')) {
    const rel = url.pathname.replace(/^\/static\//, '');
    const file = path.resolve(root, 'app/static', rel);
    const staticRoot = path.resolve(root, 'app/static') + path.sep;
    if (!file.startsWith(staticRoot) || !fs.existsSync(file)) { res.statusCode = 404; return res.end(); }
    const ctype = rel.endsWith('.js') ? 'text/javascript; charset=utf-8'
      : rel.endsWith('.css') ? 'text/css; charset=utf-8'
      : rel.endsWith('.html') ? 'text/html; charset=utf-8' : 'text/plain';
    res.setHeader('Content-Type', ctype);
    return fs.createReadStream(file).pipe(res);
  }
  res.statusCode = 404;
  res.end();
});

await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const port = server.address().port;
const free = net.createServer();
await new Promise(resolve => free.listen(0, '127.0.0.1', resolve));
const debugPort = free.address().port;
await new Promise(resolve => free.close(resolve));

const chrome = process.env.VEXT_TEST_CHROME || path.join(
  process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData/Local'),
  'ms-playwright/chromium_headless_shell-1252/chrome-headless-shell-win64/chrome-headless-shell.exe',
);
const browser = spawn(chrome, ['--headless', '--disable-gpu', `--remote-debugging-port=${debugPort}`, '--window-size=1000,700', 'about:blank'], { windowsHide: true, stdio: 'ignore' });
const sleep = ms => new Promise(r => setTimeout(r, ms));
let ws;

try {
  let targets;
  for (let i = 0; i < 100; i++) {
    try { targets = await (await fetch(`http://127.0.0.1:${debugPort}/json`)).json(); if (targets.length) break; } catch {}
    await sleep(100);
  }
  assert.ok(targets?.length, 'Chromium target started');
  ws = new WebSocket(targets.find(t => t.type === 'page').webSocketDebuggerUrl);
  await new Promise(r => ws.addEventListener('open', r));
  let seq = 0;
  const pending = new Map(), errors = [];
  ws.addEventListener('message', e => {
    const m = JSON.parse(e.data);
    if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
    if (m.method === 'Runtime.exceptionThrown') errors.push(m.params.exceptionDetails);
  });
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++seq;
    const t = setTimeout(() => reject(Error('CDP timeout: ' + method)), 20000);
    pending.set(id, msg => { clearTimeout(t); resolve(msg); });
    ws.send(JSON.stringify({ id, method, params }));
  });
  const ev = async code => {
    const r = await send('Runtime.evaluate', { expression: `(async()=>{${code}})()`, awaitPromise: true, returnByValue: true });
    if (r.result?.exceptionDetails) throw Error(JSON.stringify(r.result.exceptionDetails));
    return r.result.result.value;
  };
  await send('Runtime.enable');
  await send('Page.enable');

  // The shell's bridge: the frame's info is answered and events are accepted; the backend is the server above.
  await send('Page.addScriptToEvaluateOnNewDocument', {
    source: `
      window.__VEXT__ = { apiBase: '', token: 'test' };
      window.__TAURI__ = {
        core: { invoke: async () => null },
        event: { listen: async () => () => {}, emitTo: async () => {} },
      };
    `,
  });

  await send('Page.navigate', { url: `http://127.0.0.1:${port}/static/plugin-frame.html?id=7&name=Test%20Synth` });
  await sleep(1600);

  // 1. The popover reads the frame's own host poll: the buffer and the CPU, no warning.
  const first = await ev(`
    return {
      text: document.getElementById('pf-info-text').textContent,
      warnHidden: document.getElementById('pf-info-warn').hidden,
      label: document.getElementById('pf-info').getAttribute('aria-label'),
      describedBy: document.getElementById('pf-info').getAttribute('aria-describedby'),
    };
  `);
  assert.equal(first.text, 'Buffer 10 ms · CPU 12 %');
  assert.equal(first.warnHidden, true);
  assert.equal(first.label, 'Plugin info');
  assert.equal(first.describedBy, 'pf-info-pop');

  // 2. Live: each report updates it; the dropouts count.
  hostState = { state: 'open', audio: { target_ms: 40, load_pct: 9, starves: 2, xruns: 1, seq: 0 } };
  await sleep(1200);
  const live = await ev(`return document.getElementById('pf-info-text').textContent;`);
  assert.equal(live, 'Buffer 40 ms · CPU 9 % · 3 dropouts');

  // 3. Above 100 % CPU in two reports in a row: the warning, in the title bar's popover.
  hostState = { state: 'open', audio: { target_ms: 10, load_pct: 130, starves: 0, xruns: 0, seq: 0 } };
  await sleep(2300);
  const overload = await ev(`
    const w = document.getElementById('pf-info-warn');
    return { warnHidden: w.hidden, warn: w.textContent, iconOver: document.getElementById('pf-info').classList.contains('is-over') };
  `);
  assert.equal(overload.warnHidden, false);
  assert.equal(overload.warn, 'Overloaded: raise the Buffer size');
  assert.equal(overload.iconOver, true);

  // 4. Paused or unavailable: dashes, and no warning.
  hostState = { state: 'paused' };
  await sleep(1200);
  const paused = await ev(`
    return { text: document.getElementById('pf-info-text').textContent, warnHidden: document.getElementById('pf-info-warn').hidden };
  `);
  assert.equal(paused.text, 'Buffer — · CPU —');
  assert.equal(paused.warnHidden, true);

  // 5. Back to audio: the readout returns.
  hostState = { state: 'open', audio: { target_ms: 20, load_pct: 30, starves: 0, xruns: 0, seq: 0 } };
  await sleep(1200);
  assert.equal(await ev(`return document.getElementById('pf-info-text').textContent;`), 'Buffer 20 ms · CPU 30 %');

  // 6. The popover opens on focus and stays inside the title bar, to the left of its button.
  const opened = await ev(`
    const bar = document.getElementById('pf-bar').getBoundingClientRect();
    const btn = document.getElementById('pf-info').getBoundingClientRect();
    const pop = document.getElementById('pf-info-pop');
    const before = getComputedStyle(pop).visibility;
    document.getElementById('pf-info').focus();
    await new Promise(r => setTimeout(r, 250));
    const cs = getComputedStyle(pop);
    const pr = pop.getBoundingClientRect();
    return {
      before,
      after: cs.visibility,
      opacity: cs.opacity,
      insideBar: pr.top >= bar.top - 0.5 && pr.bottom <= bar.bottom + 0.5,
      leftOfButton: pr.right <= btn.left + 0.5,
      onScreen: pr.left >= 0,
    };
  `);
  assert.equal(opened.before, 'hidden');
  assert.equal(opened.after, 'visible');
  assert.equal(opened.opacity, '1');
  assert.equal(opened.insideBar, true, 'the popover lies in the title bar (the editor sits below it)');
  assert.equal(opened.leftOfButton, true);
  assert.equal(opened.onScreen, true);

  // 7. Polls once a second while the frame is shown (no extra polling from the popover).
  const before = polls;
  await sleep(2100);
  const perSecond = (polls - before) / 2.1;
  assert.ok(perSecond > 0.5 && perSecond < 1.5, `about one poll a second (${perSecond.toFixed(2)})`);

  assert.deepEqual(errors, [], `Uncaught browser errors: ${JSON.stringify(errors)}`);
  console.log('PASS: plugin frame info popover (readout from the host poll, dashes, overload warning, title-bar placement)');
} finally {
  if (ws) ws.close();
  browser.kill();
  server.close();
}
