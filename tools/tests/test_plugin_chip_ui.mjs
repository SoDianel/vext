// Headless Chromium test for the plugin chip (app/static/js/plugin-chip.js, css/toolbar-metrics.css): hidden
// while no plugin frame is open; shown (minimized or not) on the opened event and the load-time query; a click
// toggles the frame with plugin_frame_toggle {mode: 'toggle'} and follows its answer; a failed toggle keeps the
// chip and says so; the closed event hides it for that plugin only; no buffer line and no polling; the chip sits
// right before Bubble mode in the header's actions; a static equalizer under reduced motion.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');

// The header as index.html lays it out (title, actions with the chip before Bubble mode and the metrics), with
// the real stylesheets. VEXT.toast is stood in for: it records the messages the chip shows.
const fixtureHtml = `<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <link rel="stylesheet" href="/static/style.css">
  <link rel="stylesheet" href="/static/css/toolbar-metrics.css">
</head>
<body>
  <header class="toolbar">
    <div class="toolbar-title">
      <h1 id="page-title">Dashboard</h1>
      <span id="toolbar-meta" class="toolbar-meta">Library of 1,234 plugins, last scanned a long time ago</span>
    </div>
    <div class="toolbar-actions">
      <button type="button" id="tb-plugin" class="tb-plugin" hidden aria-pressed="false" aria-label="Plugin" title="Minimize plugin">
        <span class="tb-plugin-eq" aria-hidden="true"><span></span><span></span><span></span></span>
        <span class="tb-plugin-name"></span>
      </button>
      <button type="button" id="bubble-enter" class="toolbar-bubble"><span>Bubble mode</span></button>
      <div class="tb-metrics" aria-label="VEXT status">
        <span id="tb-mem" class="tb-metric tb-mem"><span class="tb-value">512 MB</span></span>
      </div>
    </div>
  </header>
  <script>
    window.__TOASTS__ = [];
    window.VEXT = { toast: (msg, isError) => window.__TOASTS__.push({ msg, isError: !!isError }) };
  </script>
  <script src="/static/js/plugin-chip.js"></script>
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
    if (!file.startsWith(staticRoot) || !fs.existsSync(file)) { res.statusCode = 404; return res.end(); }
    const ctype = rel.endsWith('.js') ? 'text/javascript; charset=utf-8'
      : rel.endsWith('.css') ? 'text/css; charset=utf-8' : 'text/plain';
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
const browser = spawn(chrome, ['--headless', '--disable-gpu', `--remote-debugging-port=${debugPort}`, '--window-size=1280,900', 'about:blank'], { windowsHide: true, stdio: 'ignore' });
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

  // The Tauri bridge: invoke records every call and answers like the shell (the toggle flips the frame's mode;
  // __FAIL_TOGGLE__ makes the next toggle fail); listen keeps the handlers so the test can fire the events.
  await send('Page.addScriptToEvaluateOnNewDocument', {
    source: `
      window.__IPC__ = [];
      window.__LISTENERS__ = {};
      window.__FRAME_MODE__ = null; // no frame at load
      window.__TAURI__ = {
        core: {
          invoke: async (cmd, args) => {
            window.__IPC__.push([cmd, args || null]);
            if (cmd === 'plugin_frame_minimized') {
              return window.__FRAME_MODE__ ? { minimized: window.__FRAME_MODE__ === 'minimize', name: 'Test Synth', pluginId: 7, instanceId: null, patcher: false } : null;
            }
            if (cmd === 'plugin_frame_toggle') {
              if (window.__FAIL_TOGGLE__) { window.__FAIL_TOGGLE__ = false; throw new Error('no plugin is open'); }
              window.__FRAME_MODE__ = window.__FRAME_MODE__ === 'minimize' ? 'normal' : 'minimize';
              return { mode: window.__FRAME_MODE__ };
            }
            return null;
          },
        },
        event: {
          listen: async (name, cb) => { window.__LISTENERS__[name] = cb; return () => {}; },
        },
      };
    `,
  });

  await send('Page.navigate', { url: `http://127.0.0.1:${port}/` });
  await sleep(400);

  // 1. Hidden with no frame; the three events are wired; the load-time query is the only call.
  const start = await ev(`
    const chip = document.getElementById('tb-plugin');
    return {
      hidden: chip.hidden,
      listening: Object.keys(window.__LISTENERS__).sort(),
      invoked: window.__IPC__.map(c => c[0]),
      hasBuffer: !!chip.querySelector('.tb-plugin-buf'),
    };
  `);
  assert.equal(start.hidden, true);
  assert.deepEqual(start.listening, ['plugin-frame://closed', 'plugin-frame://minimized', 'plugin-frame://opened']);
  assert.deepEqual(start.invoked, ['plugin_frame_minimized']);
  assert.equal(start.hasBuffer, false);

  // 2. A frame opened and shown: the chip shows (pressed = shown), named, with the animated equalizer running.
  await ev(`window.__FRAME_MODE__ = 'normal'; return true;`);
  const opened = await ev(`
    window.__LISTENERS__['plugin-frame://opened']({ payload: { minimized: false, name: 'Test Synth', pluginId: 7, instanceId: null, patcher: false } });
    await new Promise(r => setTimeout(r, 60));
    const chip = document.getElementById('tb-plugin');
    return {
      hidden: chip.hidden,
      name: chip.querySelector('.tb-plugin-name').textContent,
      pressed: chip.getAttribute('aria-pressed'),
      label: chip.getAttribute('aria-label'),
      title: chip.title,
      minimizedClass: chip.classList.contains('is-minimized'),
      eq: getComputedStyle(chip.querySelector('.tb-plugin-eq span')).animationName,
    };
  `);
  assert.equal(opened.hidden, false);
  assert.equal(opened.name, 'Test Synth');
  assert.equal(opened.pressed, 'true');
  assert.equal(opened.label, 'Test Synth plugin');
  assert.equal(opened.title, 'Minimize plugin');
  assert.equal(opened.minimizedClass, false);
  assert.equal(opened.eq, 'tb-plugin-eq');

  // 3. Minimized (the frame's own button, or the chip): still shown, not pressed, resting equalizer.
  await ev(`window.__FRAME_MODE__ = 'minimize'; return true;`);
  const minimized = await ev(`
    window.__LISTENERS__['plugin-frame://minimized']({ payload: { minimized: true, name: 'Test Synth', pluginId: 7, instanceId: null, patcher: false } });
    await new Promise(r => setTimeout(r, 60));
    const chip = document.getElementById('tb-plugin');
    return {
      hidden: chip.hidden,
      pressed: chip.getAttribute('aria-pressed'),
      title: chip.title,
      minimizedClass: chip.classList.contains('is-minimized'),
      eq: getComputedStyle(chip.querySelector('.tb-plugin-eq span')).animationName,
    };
  `);
  assert.equal(minimized.hidden, false);
  assert.equal(minimized.pressed, 'false');
  assert.equal(minimized.title, 'Show plugin');
  assert.equal(minimized.minimizedClass, true);
  assert.equal(minimized.eq, 'none');

  // 4. A click shows it: plugin_frame_toggle {mode: 'toggle'}, and the chip follows the answer.
  const shownByClick = await ev(`
    document.getElementById('tb-plugin').click();
    await new Promise(r => setTimeout(r, 120));
    const chip = document.getElementById('tb-plugin');
    return {
      toggles: window.__IPC__.filter(c => c[0] === 'plugin_frame_toggle').map(c => c[1]),
      hidden: chip.hidden,
      pressed: chip.getAttribute('aria-pressed'),
    };
  `);
  assert.deepEqual(shownByClick.toggles, [{ mode: 'toggle' }]);
  assert.equal(shownByClick.hidden, false);
  assert.equal(shownByClick.pressed, 'true');

  // 5. A second click minimizes it again (the same toggle), and the chip stays.
  const minimizedByClick = await ev(`
    document.getElementById('tb-plugin').click();
    await new Promise(r => setTimeout(r, 120));
    const chip = document.getElementById('tb-plugin');
    return { hidden: chip.hidden, pressed: chip.getAttribute('aria-pressed'), toggles: window.__IPC__.filter(c => c[0] === 'plugin_frame_toggle').length };
  `);
  assert.equal(minimizedByClick.hidden, false);
  assert.equal(minimizedByClick.pressed, 'false');
  assert.equal(minimizedByClick.toggles, 2);

  // 6. A toggle that fails: the chip stays, a message says so, and the frame's state is read again.
  const failed = await ev(`
    window.__FAIL_TOGGLE__ = true;
    const before = window.__IPC__.length;
    document.getElementById('tb-plugin').click();
    await new Promise(r => setTimeout(r, 150));
    const chip = document.getElementById('tb-plugin');
    return {
      hidden: chip.hidden,
      calls: window.__IPC__.slice(before).map(c => c[0]),
      toasts: window.__TOASTS__.slice(),
    };
  `);
  assert.equal(failed.hidden, false);
  assert.deepEqual(failed.calls, ['plugin_frame_toggle', 'plugin_frame_minimized']);
  assert.equal(failed.toasts.length, 1);
  assert.equal(failed.toasts[0].isError, true);
  assert.match(failed.toasts[0].msg, /Could not show the plugin: no plugin is open/);

  // 7. The closed event hides the chip for its own plugin only.
  const closing = await ev(`
    const fire = (name, payload) => window.__LISTENERS__[name]({ payload });
    fire('plugin-frame://closed', { pluginId: 8, instanceId: null, patcher: false });
    await new Promise(r => setTimeout(r, 50));
    const otherPlugin = document.getElementById('tb-plugin').hidden;
    fire('plugin-frame://closed', { pluginId: 7, instanceId: null, patcher: false });
    await new Promise(r => setTimeout(r, 50));
    return { otherPlugin, afterClosed: document.getElementById('tb-plugin').hidden };
  `);
  assert.equal(closing.otherPlugin, false);
  assert.equal(closing.afterClosed, true);

  // 8. Shown again by a new open: the chip returns (the app hid the frame, then showed it).
  const reopened = await ev(`
    window.__LISTENERS__['plugin-frame://opened']({ payload: { minimized: false, name: 'Test Synth', pluginId: 7, instanceId: null, patcher: false } });
    await new Promise(r => setTimeout(r, 50));
    return document.getElementById('tb-plugin').hidden;
  `);
  assert.equal(reopened, false);

  // 9. Reduced motion: a static equalizer.
  await send('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-reduced-motion', value: 'reduce' }] });
  const reduced = await ev(`return getComputedStyle(document.querySelector('.tb-plugin-eq span')).animationName;`);
  assert.equal(reduced, 'none');
  await send('Emulation.setEmulatedMedia', { features: [] });

  // 10. Layout: right before Bubble mode, in the same group, vertically centered on it and as tall; no overlap
  // with the title or the metrics; at a narrow width the name goes and the equalizer stays.
  const layout = `
    const r = el => el.getBoundingClientRect();
    const overlaps = (a, b) => a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
    const chip = document.getElementById('tb-plugin');
    const bubble = document.getElementById('bubble-enter');
    const header = document.querySelector('header.toolbar');
    const c = r(chip), b = r(bubble), h = r(header);
    return {
      beforeBubble: chip.nextElementSibling === bubble,
      sameGroup: chip.parentElement === bubble.parentElement,
      chipWidth: c.width,
      heightDelta: Math.abs(c.height - b.height),
      centerDelta: Math.abs((c.top + c.bottom) / 2 - (b.top + b.bottom) / 2),
      overlapTitle: overlaps(r(document.querySelector('.toolbar-title')), c),
      overlapMetrics: overlaps(c, r(document.querySelector('.tb-metrics'))),
      insideHeader: c.left >= h.left && c.right <= h.right + 0.5,
      nameDisplay: getComputedStyle(chip.querySelector('.tb-plugin-name')).display,
      eqWidth: r(chip.querySelector('.tb-plugin-eq')).width,
    };
  `;
  await ev(`window.__LISTENERS__['plugin-frame://opened']({ payload: { minimized: false, name: 'Test Synth', pluginId: 7, instanceId: null, patcher: false } }); await new Promise(r => setTimeout(r, 60)); return true;`);
  const wide = await ev(layout);
  assert.equal(wide.beforeBubble, true);
  assert.equal(wide.sameGroup, true);
  assert.ok(wide.chipWidth > 60, `chip has a width (${wide.chipWidth})`);
  assert.ok(wide.heightDelta <= 1, `chip as tall as Bubble mode (delta ${wide.heightDelta})`);
  assert.ok(wide.centerDelta <= 1, `chip vertically centered on Bubble mode (delta ${wide.centerDelta})`);
  assert.equal(wide.overlapTitle, false);
  assert.equal(wide.overlapMetrics, false);
  assert.equal(wide.insideHeader, true);
  assert.equal(wide.nameDisplay, 'block');

  await send('Emulation.setDeviceMetricsOverride', { width: 600, height: 800, deviceScaleFactor: 1, mobile: false });
  await sleep(150);
  const narrow = await ev(layout);
  assert.equal(narrow.beforeBubble, true);
  assert.equal(narrow.overlapTitle, false);
  assert.equal(narrow.overlapMetrics, false);
  assert.equal(narrow.insideHeader, true);
  assert.equal(narrow.nameDisplay, 'none');
  assert.ok(narrow.eqWidth >= 10, `equalizer kept (${narrow.eqWidth})`);
  await send('Emulation.clearDeviceMetricsOverride');

  assert.deepEqual(errors, [], `Uncaught browser errors: ${JSON.stringify(errors)}`);
  console.log('PASS: plugin chip UI (opened and minimized, toggle, failed toggle, closed, layout beside Bubble mode)');
} finally {
  if (ws) ws.close();
  browser.kill();
  server.close();
}
