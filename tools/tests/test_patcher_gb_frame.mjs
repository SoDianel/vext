// Headless Chromium UI tests for GB plugin frame placeholder & no-blind-reveal error path.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { startCoverage, collectCoverage } from '../sonarqube/js_coverage_client.mjs';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

const playgroundFixtureHtml = `<!doctype html>
<html>
<head><meta charset="utf-8"></head>
<body>
  <div id="pg-root"></div>
  <script>
    window.__TEST__ = {
      apiCalls: [],
      ipcCalls: [],
      pluginStates: {
        42: { state: 'open', editor_hwnd: 12345, editor_width: 500, editor_height: 318 },
        43: { state: 'open', editor_hwnd: 67890, editor_width: 640, editor_height: 400 },
        44: { state: 'starting', editor_hwnd: null, editor_width: 0, editor_height: 0 },
      },
      pendingOpen: null,
      openMode: 'reject',
    };
    window.__TAURI__ = {
      core: {
        invoke: async (cmd, args) => {
          window.__TEST__.ipcCalls.push({ cmd, args });
          if (cmd === 'plugin_frame_open') {
            if (window.__TEST__.openMode === 'defer') {
              return new Promise((resolve, reject) => {
                window.__TEST__.pendingOpen = { resolve, reject };
              });
            }
            throw new Error('adopt failed');
          }
          return {};
        },
      },
      event: { listen: async () => () => {} },
    };
    window.VEXT = {
      API_BASE: '',
      _sections: {},
      registerSection(name, impl) { this._sections[name] = impl; },
      escHtml(s) {
        return String(s == null ? '' : s).replaceAll(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
      },
      toast() {},
      isTauri() { return !!window.__TAURI__; },
      async api(url, opts = {}) {
        const body = opts.body ? JSON.parse(opts.body) : null;
        window.__TEST__.apiCalls.push({ url, method: opts.method || 'GET', body });
        if (url === '/api/playground/plugins') {
          return [
            { id: 42, name: 'L1 limiter Mono', format: 'VST3', plugin_type: 'effect' },
            { id: 43, name: 'TAL-Chorus-LX', format: 'VST3', plugin_type: 'effect' },
            { id: 44, name: 'Amazynth', format: 'VST3', plugin_type: 'synth' },
          ];
        }
        if (url === '/api/playground/unavailable') return [];
        if (url === '/api/playground/audio') return { status: 'empty' };
        if (url === '/api/playground/check') return { running: false };
        if (url === '/api/playground/decoding') return { extensions: ['wav'] };
        if (url === '/api/playground/patcher/state') return { mode: 'single', status: {} };
        const m = /^\\/api\\/plugins\\/(\\d+)\\/host(\\/reveal)?$/.exec(url);
        if (m) {
          const id = Number(m[1]);
          if (m[2] === '/reveal') return { ok: true };
          if (opts.method === 'DELETE') return { state: 'closed' };
          return window.__TEST__.pluginStates[id] || { state: 'closed' };
        }
        return {};
      },
    };
  </script>
  <script src="/static/js/playground.js"></script>
</body>
</html>`;

const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://127.0.0.1');
  if (url.pathname === '/playground-fixture.html') {
    res.setHeader('Content-Type', 'text/html; charset=utf-8');
    return res.end(playgroundFixtureHtml);
  }
  if (url.pathname.startsWith('/api/plugins/') && url.pathname.endsWith('/host')) {
    res.setHeader('Content-Type', 'application/json');
    return res.end(JSON.stringify({ state: 'closed' }));
  }
  if (url.pathname.startsWith('/static/')) {
    const rel = url.pathname.replace(/^\/static\//, '');
    const file = path.resolve(root, 'app/static', rel);
    const staticRoot = path.resolve(root, 'app/static') + path.sep;
    if (!file.startsWith(staticRoot) || !fs.existsSync(file)) {
      res.statusCode = 404;
      return res.end();
    }
    const ctype = rel.endsWith('.js') ? 'text/javascript; charset=utf-8'
      : rel.endsWith('.css') ? 'text/css; charset=utf-8'
        : rel.endsWith('.html') ? 'text/html; charset=utf-8' : 'text/plain';
    res.setHeader('Content-Type', ctype);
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

const chrome = process.env.VEXT_TEST_CHROME || path.join(
  process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData/Local'),
  'ms-playwright/chromium_headless_shell-1252/chrome-headless-shell-win64/chrome-headless-shell.exe',
);
const browser = spawn(
  chrome,
  ['--headless', '--disable-gpu', `--remote-debugging-port=${debugPort}`, '--window-size=1024,768', 'about:blank'],
  { windowsHide: true, stdio: 'ignore' },
);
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
  assert.ok(targets?.length, 'Chromium target started');
  ws = new WebSocket(targets.find((t) => t.type === 'page').webSocketDebuggerUrl);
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
    const timer = setTimeout(() => reject(new Error(`CDP timeout: ${method}`)), 20000);
    pending.set(id, (msg) => { clearTimeout(timer); resolve(msg); });
    ws.send(JSON.stringify({ id, method, params }));
  });
  const ev = async (code) => {
    const r = await send('Runtime.evaluate', {
      expression: `(async () => { ${code} })()`,
      awaitPromise: true,
      returnByValue: true,
    });
    if (r.result?.exceptionDetails) throw new Error(JSON.stringify(r.result.exceptionDetails));
    return r.result.result.value;
  };

  await send('Runtime.enable');
  await send('Page.enable');
  await startCoverage(send);

  // 1. plugin-frame.html / plugin-frame.js placeholder + spinner lifecycle
  const scriptRes = await send('Page.addScriptToEvaluateOnNewDocument', {
    source: `
      if (!location.pathname.endsWith('playground-fixture.html') && !location.search.includes('noshell=1')) {
        window.__VEXT__ = { apiBase: 'http://127.0.0.1:${port}', token: 'tok' };
        window.__LISTENERS__ = {};
        window.__TAURI__ = {
          core: {
            invoke: async (cmd) => {
              if (cmd === 'plugin_frame_info') {
                return { pluginId: 7, name: 'L1 limiter Mono', mode: 'normal', status: 'loading', titleHeight: 34, controlsHeight: 36, view: null };
              }
              return {};
            },
          },
          event: { listen: (name, cb) => { window.__LISTENERS__[name] = cb; } },
        };
      }
    `,
  });

  await send('Page.navigate', { url: `http://127.0.0.1:${port}/static/plugin-frame.html?id=7&name=L1%20limiter%20Mono` });
  await sleep(250);

  const pfStates = await ev(`
    const snap = () => {
      const box = document.getElementById('pf-placeholder');
      const spinner = document.getElementById('pf-spinner');
      const hint = document.getElementById('pf-hint');
      return {
        tagName: box.tagName,
        boxHidden: box.hidden,
        boxDisplay: getComputedStyle(box).display,
        hungClass: box.classList.contains('is-hung'),
        spinnerDisplay: getComputedStyle(spinner).display,
        hint: hint.textContent,
      };
    };
    const loading = snap();
    window.__LISTENERS__['plugin-frame://info']({ payload: { pluginId: 7, name: 'L1 limiter Mono', mode: 'normal', status: 'hung', titleHeight: 34, controlsHeight: 36, view: null } });
    const hung = snap();
    window.__LISTENERS__['plugin-frame://info']({ payload: { pluginId: 7, name: 'L1 limiter Mono', mode: 'normal', status: 'ready', titleHeight: 34, controlsHeight: 36, view: null } });
    const ready = snap();
    window.__LISTENERS__['plugin-frame://info']({ payload: { pluginId: 7, name: 'L1 limiter Mono', mode: 'normal', status: 'loading', titleHeight: 34, controlsHeight: 36, view: null } });
    const reopened = snap();
    return { loading, hung, ready, reopened };
  `);

  assert.equal(pfStates.loading.tagName, 'OUTPUT');
  assert.equal(pfStates.loading.boxHidden, false);
  assert.notEqual(pfStates.loading.boxDisplay, 'none');
  assert.notEqual(pfStates.loading.spinnerDisplay, 'none');
  assert.equal(pfStates.loading.hint, 'Loading L1 limiter Mono…');

  assert.equal(pfStates.hung.boxHidden, false);
  assert.equal(pfStates.hung.hungClass, true);
  assert.equal(pfStates.hung.spinnerDisplay, 'none');
  assert.equal(pfStates.hung.hint, 'Not responding…');

  assert.equal(pfStates.ready.boxHidden, true);
  assert.equal(pfStates.ready.boxDisplay, 'none');

  assert.equal(pfStates.reopened.boxHidden, false);
  assert.notEqual(pfStates.reopened.spinnerDisplay, 'none');
  assert.equal(pfStates.reopened.hint, 'Loading L1 limiter Mono…');

  await collectCoverage(send, root, 'patcher-gb-plugin-frame');
  await startCoverage(send);

  // Outside Tauri: placeholder shows desktop app notice without spinner
  await send('Page.navigate', { url: `http://127.0.0.1:${port}/static/plugin-frame.html?id=7&name=Test&noshell=1` });
  await sleep(200);
  const noShellFrame = await ev(`return {
    hint: document.getElementById('pf-hint').textContent,
    spinnerHidden: document.getElementById('pf-spinner').hidden,
    closeDisabled: document.getElementById('pf-close').disabled,
  };`);
  assert.equal(noShellFrame.hint, 'This page is part of the VEXT desktop app.');
  assert.equal(noShellFrame.spinnerHidden, true);
  assert.equal(noShellFrame.closeDisabled, true);

  await collectCoverage(send, root, 'patcher-gb-plugin-frame-noshell');
  await startCoverage(send);

  await send('Page.removeScriptToEvaluateOnNewDocument', { identifier: scriptRes.identifier });

  // 2. playground.js error path: never POST /reveal blindly when shell is present;
  // only POST /reveal with { frameless: true } when there is no shell.
  await send('Page.navigate', { url: `http://127.0.0.1:${port}/playground-fixture.html` });
  await sleep(300);

  const pgShellErr = await ev(`
    const el = document.getElementById('pg-root');
    await VEXT._sections.playground.load(el);
    await new Promise(r => setTimeout(r, 80));
    el.querySelector('[data-pick="42"]').click();
    await new Promise(r => setTimeout(r, 120));
    return {
      ipcCalls: window.__TEST__.ipcCalls,
      revealCalls: window.__TEST__.apiCalls.filter(c => c.url.endsWith('/reveal')),
      notice: el.querySelector('.pg-notice')?.textContent || '',
    };
  `);

  assert.equal(pgShellErr.ipcCalls.filter((c) => c.cmd === 'plugin_frame_open').length, 1);
  assert.equal(pgShellErr.revealCalls.length, 0, 'Must NOT POST /reveal when desktop shell exists');
  assert.match(pgShellErr.notice, /couldn't be placed inside VEXT \(adopt failed\)\./);
  assert.doesNotMatch(pgShellErr.notice, /own window/);

  const pgNoShellErr = await ev(`
    window.__TEST__.apiCalls = [];
    window.__TEST__.ipcCalls = [];
    window.__TEST__.openMode = 'defer';
    const el = document.getElementById('pg-root');
    el.querySelector('[data-pick="43"]').click();
    await new Promise(r => setTimeout(r, 120));
    // Simulate shell becoming unavailable before plugin_frame_open error settles
    delete window.__TAURI__;
    window.__TEST__.pendingOpen.reject(new Error('shell gone'));
    await new Promise(r => setTimeout(r, 80));
    return {
      revealCalls: window.__TEST__.apiCalls.filter(c => c.url.endsWith('/reveal')),
      notice: el.querySelector('.pg-notice')?.textContent || '',
    };
  `);

  assert.equal(pgNoShellErr.revealCalls.length, 1);
  assert.equal(pgNoShellErr.revealCalls[0].url, '/api/plugins/43/host/reveal');
  assert.deepEqual(pgNoShellErr.revealCalls[0].body, { frameless: true });
  assert.match(pgNoShellErr.notice, /It stays in its own window\./);

  // 3. Container opens FIRST with hwnd=null during 'starting', then attaches editor_hwnd once 'open' arrives.
  const pgContainerFirst = await ev(`
    window.__TAURI__ = {
      core: {
        invoke: async (cmd, args) => {
          window.__TEST__.ipcCalls.push({ cmd, args });
          return {};
        },
      },
      event: { listen: async () => () => {} },
    };
    window.__TEST__.apiCalls = [];
    window.__TEST__.ipcCalls = [];
    const el = document.getElementById('pg-root');
    el.querySelector('[data-pick="44"]').click();
    await new Promise(r => setTimeout(r, 60));
    const whileStarting = window.__TEST__.ipcCalls.filter(c => c.cmd === 'plugin_frame_open');
    window.__TEST__.pluginStates[44] = { state: 'open', editor_hwnd: 55555, editor_width: 820, editor_height: 540 };
    await new Promise(r => setTimeout(r, 220));
    const afterOpen = window.__TEST__.ipcCalls.filter(c => c.cmd === 'plugin_frame_open');
    return { whileStarting, afterOpen };
  `);
  assert.equal(pgContainerFirst.whileStarting.length, 1, 'container opens immediately on starting');
  assert.equal(pgContainerFirst.whileStarting[0].args.hwnd, null);
  assert.equal(pgContainerFirst.whileStarting[0].args.name, 'Amazynth');
  assert.equal(pgContainerFirst.afterOpen.length, 2, 'editor hwnd attached once open');
  assert.equal(pgContainerFirst.afterOpen[1].args.hwnd, 55555);
  assert.equal(pgContainerFirst.afterOpen[1].args.width, 820);

  assert.deepEqual(errors, [], `Uncaught browser errors: ${JSON.stringify(errors)}`);
  await collectCoverage(send, root, 'patcher-gb-playground');
  console.log('PASS test_patcher_gb_frame.mjs');
} finally {
  if (ws) ws.close();
  browser.kill();
  server.close();
}
