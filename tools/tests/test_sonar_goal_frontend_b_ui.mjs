// Real headless Chromium behavioral + V8/CDP coverage test for the Frontend B Sonar targets:
// plugin-frame.js, contextmenu.js, metadata.js, fx.js, fx-scan3d.js, scan-wall.js.
// Compatible with VEXT_JS_COVERAGE=1 / tools/sonarqube/js_coverage_client.mjs.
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
const png = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAQAAAADCAIAAAA7ljmRAAAADklEQVQI12P4z8DAwAAABgMBAY0o9sMAAAAASUVORK5CYII=',
  'base64',
);

const fixtureHtml = `<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    :root { --bg-content: rgb(242, 244, 243); --vext-taupe: rgb(169, 146, 125); --accent: rgb(169, 146, 125); --fg: rgb(10, 9, 8); --fg-3: rgb(138, 148, 151); --danger: rgb(196, 40, 47); }
    body { margin: 0; font-family: sans-serif; }
    #scan-hero { width: 500px; height: 280px; position: relative; }
    #scan-wall-canvas { width: 500px; height: 280px; display: block; }
    #scan-stage { width: 200px; height: 200px; position: relative; }
    #flip-box { width: 320px; height: 220px; position: relative; }
    .flip-row { height: 28px; width: 200px; }
    .cm { position: fixed; width: 180px; }
    .cm-item { display: block; width: 100%; height: 24px; }
  </style>
</head>
<body>
  <div id="modal-root"></div>
  <div id="confirm-root"></div>
  <div id="hover-tooltip" style="display:block"></div>
  <div id="plugin-list">
    <div class="row" data-plugin-id="42">
      <span>Synth 42</span>
      <button type="button" class="row-menu-btn" data-plugin-id="42">⋯</button>
    </div>
  </div>
  <div data-group="metadata" class="actions-group active">
    <div id="metadata-sections"></div>
    <div id="metadata-vendor-view"></div>
    <div id="metadata-banner"></div>
    <div id="metadata-filters"></div>
    <p id="metadata-hint"></p>
    <div id="metadata-toolbar"></div>
    <div id="metadata-activity"></div>
    <div id="metadata-list"></div>
  </div>
  <div id="scan-hero">
    <canvas id="scan-wall-canvas"></canvas>
    <div id="scan-stage"><button id="rescan-btn" type="button">Scan</button></div>
  </div>
  <div id="flip-box"></div>

  <script>
    window.__TEST__ = {
      section: 'actions',
      toasts: [],
      errors: [],
      navs: [],
      modals: [],
      proposals: [],
      apiLog: [],
      confirmAnswer: true,
      agent: 'codex',
      nativeArea: null,
      activity: {
        ai: { batches: [{ id: 'ai-1', target: 'vendor', running: true, total: 2, counts: { done: 1 }, items: [{ id: 1, state: 'running', name: 'P1' }] }] },
        local: [{ id: 'loc-1', section: 'vendor', verb: 'reanalyze', running: true, total: 1, counts: { done: 0 }, items: [] }],
        capture: { id: 'cap-1', running: true, total: 1, counts: { done: 0 }, items: [] },
        interrupted: [
          { id: 'int-ai', kind: 'ai', section: 'vendor', remaining: 2 },
          { id: 'int-cap', kind: 'capture', section: 'pictures', remaining: 1 },
        ],
      },
    };
    window.VEXT = {
      API_BASE: '',
      currentSection: () => window.__TEST__.section,
      isTauri: () => false,
      escHtml: s => String(s ?? '').replaceAll(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])),
      toast: (msg, err) => window.__TEST__.toasts.push({ msg, err: !!err }),
      handleActionError: e => window.__TEST__.errors.push(e?.message || String(e)),
      closeModal: () => window.__TEST__.modals.push('close'),
      navigate: (sec, p) => window.__TEST__.navs.push([sec, p]),
      showPluginModal: id => window.__TEST__.modals.push(['modal', id]),
      showPluginEditForm: p => window.__TEST__.modals.push(['edit', p.id]),
      proposeAction: (...a) => window.__TEST__.proposals.push(a),
      refresh: () => window.__TEST__.modals.push('refresh'),
      confirmDialog: async () => window.__TEST__.confirmAnswer,
      pickAgent: async () => window.__TEST__.agent,
      nativeArea: () => window.__TEST__.nativeArea,
      settings: async () => ({ visual_effects: 'on', fl_studio_installed: true }),
      api: async (url, opts = {}) => {
        window.__TEST__.apiLog.push([opts.method || 'GET', url]);
        if (url === '/api/plugins/42') {
          return { id: 42, name: 'Test Synth', format: 'VST3', vendor: 'Acme', hostable: true, host_path: 'C:\\\\VST\\\\Test.vst3' };
        }
        if (url === '/api/plugins/43') {
          return { id: 43, name: 'Locked FX', format: 'VST3', vendor: 'Acme', hostable: false, fl_cloud: true, action_status: { action: 'move', applied: true }, host_issue: { code: 'load', retry: false, reason: 'missing license' }, host_path: 'C:\\\\VST\\\\Locked.vst3' };
        }
        if (url.startsWith('/api/metadata/vendor?')) {
          return {
            filter: 'inferred',
            counts: { missing: 1, inferred: 2, all: 2 },
            rows: [
              { id: 1, name: 'Alpha', vendor: 'Acme', format: 'VST3', host_path: 'C:\\\\a.vst3', status: 'ok', flags: ['inferred', 'missing'], fl_vendor: 'Acme FL', suggestion: { vendor: 'Acme' } },
              { id: 2, name: 'Beta', vendor: 'BetaCo', format: 'CLAP', host_path: 'C:\\\\b.clap', status: 'ok', flags: ['inferred'] },
            ],
          };
        }
        if (url.startsWith('/api/metadata/pictures?')) {
          return {
            filter: 'carried_over',
            counts: { missing: 1, carried_over: 1, all: 1 },
            rows: [{ id: 1, name: 'Alpha', format: 'VST3', host_path: 'C:\\\\a.vst3', status: 'ok', has_picture: true, picture: { stamp: '1', provenance: 'bundle' }, history: true }],
          };
        }
        if (url.startsWith('/api/metadata/vendors?')) {
          return { filter: 'all', counts: { all: 1 }, rows: [{ vendor: 'Acme', plugins: 2 }] };
        }
        if (url === '/api/metadata/activity') return window.__TEST__.activity;
        if (url === '/api/fl-database/stale-thumbnails') return { stale: [{ plugin_id: 1 }] };
        if (url === '/api/fl-database/refresh-thumbnails') return { updated: 1, removed: 0 };
        if (url === '/api/metadata/preview') return { eligible: 1, ai_calls_max: 1, names: ['Alpha'], skipped: [] };
        if (url === '/api/metadata/run') return { jobs: [{ id: 'j-new', queued: 1 }] };
        if (url === '/api/pictures/index') return { '1': 's1', '2': 's2', '3': 's3', '4': 's4', '5': 's5', '6': 's6' };
        return { ok: true, applied: 1, discarded: 1 };
      },
    };
  </script>
  <script src="/static/js/contextmenu.js"></script>
  <script src="/static/js/metadata.js"></script>
  <script src="/static/js/fx.js"></script>
  <script src="/static/js/scan-wall.js"></script>
</body>
</html>`;

let hostState = { state: 'open', is_instrument: false, bypass: false, gain: { in_db: -2, out_db: 1, auto_balance: true, balance_db: 1.5 }, no_output_note: '' };
const backendHits = [];

const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://127.0.0.1');
  let body = '';
  req.on('data', chunk => { body += chunk; });
  req.on('end', () => {
    if (url.pathname === '/') {
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      return res.end(fixtureHtml);
    }
    if (url.pathname.startsWith('/api/plugins/') && url.pathname.endsWith('/image')) {
      res.setHeader('Content-Type', 'image/png');
      return res.end(png);
    }
    if (url.pathname.includes('/host')) {
      backendHits.push([req.method, url.pathname, body]);
      res.setHeader('Content-Type', 'application/json');
      if (url.pathname.endsWith('/gain') && req.method === 'POST') {
        const patch = JSON.parse(body || '{}');
        hostState = { ...hostState, gain: { ...hostState.gain, ...patch } };
        return res.end(JSON.stringify(hostState));
      }
      if (url.pathname.endsWith('/bypass') && req.method === 'POST') {
        hostState = { ...hostState, bypass: !!JSON.parse(body || '{}').on };
        return res.end(JSON.stringify({ ok: true }));
      }
      if (url.pathname.endsWith('/capture') && req.method === 'POST') {
        return res.end(JSON.stringify({ ok: true, path: 'C:\\Pictures\\VEXT\\p.png', catalogPluginId: 7 }));
      }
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
  await startCoverage(send);

  // ---- Part A: fixture page with contextmenu.js, metadata.js, fx.js, fx-scan3d.js, scan-wall.js ----
  await send('Page.navigate', { url: `http://127.0.0.1:${port}/` });
  await sleep(300);

  const cmRes = await ev(`
    const btn = document.querySelector('.row-menu-btn');
    btn.click();
    await new Promise(r => setTimeout(r, 80));
    const items = [...document.querySelectorAll('.cm-item')];
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }));
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true }));
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true }));
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'End', bubbles: true }));
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'PageUp', bubbles: true }));
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'PageDown', bubbles: true }));
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'e', bubbles: true }));
    const activeLabel = document.activeElement?.textContent || '';
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    const afterEsc = !!document.querySelector('.cm');
    // Also exercise contextmenu right-click + native area avoidance + Enter activation
    window.__TEST__.nativeArea = { x: 0, y: 0, width: 220, height: 220 };
    document.querySelector('.row').dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, button: 2, clientX: 20, clientY: 20 }));
    await new Promise(r => setTimeout(r, 80));
    const movedLeft = parseInt(document.querySelector('.cm').style.left, 10);
    // Hover / leave menu items + keyboard Home & Enter
    const cmMenu = document.querySelector('.cm');
    const secondItem = document.querySelectorAll('.cm-item')[1];
    secondItem.dispatchEvent(new PointerEvent('pointermove', { bubbles: true }));
    cmMenu.dispatchEvent(new PointerEvent('pointerleave', { bubbles: true }));
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true }));
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    // Exercise locked/fl_cloud/host_issue plugin entries + outside pointerdown dismiss + action clicks
    VEXT.contextMenu.openForPlugin(43, { x: 40, y: 40, keyboard: true });
    await new Promise(r => setTimeout(r, 80));
    const lockedCount = document.querySelectorAll('.cm-item').length;
    document.body.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
    const afterOutside = !!document.querySelector('.cm');
    // Exercise Unmark Unorganizable (fl-cloud) and Ignore actions via menu click
    VEXT.contextMenu.openForPlugin(43, { x: 40, y: 40 });
    await new Promise(r => setTimeout(r, 80));
    const cloudBtn = [...document.querySelectorAll('.cm-item')].find(b => b.textContent.includes('Unorganizable'));
    cloudBtn?.click();
    await new Promise(r => setTimeout(r, 40));
    VEXT.contextMenu.openForPlugin(42, { x: 40, y: 40 });
    await new Promise(r => setTimeout(r, 80));
    const ignoreBtn = [...document.querySelectorAll('.cm-item')].find(b => b.textContent.includes('Ignore'));
    ignoreBtn?.click();
    await new Promise(r => setTimeout(r, 40));
    return { count: items.length, activeLabel, afterEsc, movedLeft, lockedCount, afterOutside, modals: window.__TEST__.modals };
  `);
  assert.ok(cmRes.count >= 5);
  assert.equal(cmRes.afterEsc, false);
  assert.ok(cmRes.movedLeft >= 220);
  assert.ok(cmRes.lockedCount >= 5);
  assert.equal(cmRes.afterOutside, false);
  assert.ok(cmRes.modals.some(m => Array.isArray(m) && m[0] === 'modal' && m[1] === 42));

  const metaRes = await ev(`
    const H = {
      reviewConfig: k => ({ key: k }),
      vendorSiteRowHtml: (r, st) => '<div class="candidate-card"><span class="review-row-mark"></span>' + r.vendor + '</div>',
      linkChips: () => '',
      pluginPictureUrl: (id, v, s) => '/api/plugins/' + id + '/image?variant=' + v + '&t=' + (s || ''),
      pictureCandidatesHtml: () => '',
      reviewSuggestionHtml: () => '<div class="review-suggestion">Acme</div>',
      rowMenuBtn: id => '<button class="row-menu-btn" data-plugin-id="' + id + '">⋯</button>',
      shortDate: s => s,
      storeIcon: () => '',
      manualFormHtml: () => '',
      chunkOptions: () => '<option value="20">20</option>',
      chunkPref: () => 20,
      setChunkPref: () => {},
      loadStats: () => {},
      loadPictureIndex: () => {},
      openPluginEditor: () => {},
      toggleManualForm: () => {},
      chosenCandidate: () => null,
      setPictureChoice: () => {},
      zoomCandidate: () => {},
      pictureChoices: () => ({}),
    };
    const meta = window.createVextMetadata(window.VEXT, H);
    window.VEXT.metadata = meta;
    meta.setSummary({ sections: { vendor: { attention: 2, waiting: 1 }, vendors: { attention: 1 }, type: { attention: 0 }, categories: { attention: 0 }, links: { attention: 0 }, pictures: { attention: 1 } }, waves_repair: { carried_over: 1 } });
    await meta.load({ section: 'vendor', filter: 'inferred' });
    await meta.poll();
    // Click redo menu, job stop (ai & local), job resume (ai), meta actions (confirm-inferred, clear, apply)
    document.querySelector('[data-redo]').click();
    document.querySelector('#metadata-menu button:not(:disabled)')?.click();
    document.querySelector('[data-job-stop][data-kind="ai"]')?.click();
    await new Promise(r => setTimeout(r, 30));
    document.querySelector('[data-job-stop][data-kind="local"]')?.click();
    await new Promise(r => setTimeout(r, 30));
    document.querySelector('[data-job-resume="int-ai"]')?.click();
    await new Promise(r => setTimeout(r, 30));
    document.querySelector('[data-meta="confirm-inferred"]')?.click();
    await new Promise(r => setTimeout(r, 30));
    // Keyboard shortcuts on row and tabs
    const firstRow = document.querySelector('[data-meta-id]');
    firstRow.focus();
    firstRow.dispatchEvent(new KeyboardEvent('keydown', { key: 'a', ctrlKey: true, bubbles: true }));
    const selectedAfterAll = document.querySelector('[data-selected]').textContent;
    firstRow.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    firstRow.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true }));
    firstRow.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', shiftKey: true, bubbles: true }));
    const selectedAfterShiftDown = document.querySelector('[data-selected]').textContent;
    // Switch to pictures section to cover banner repair-remove and capture stop
    await meta.load({ section: 'pictures', filter: 'carried_over' });
    await meta.poll();
    document.querySelector('[data-meta="repair-remove"]')?.click();
    await new Promise(r => setTimeout(r, 30));
    return { selectedAfterAll, selectedAfterShiftDown, apiCount: window.__TEST__.apiLog.length };
  `);
  assert.equal(metaRes.selectedAfterAll, '2 selected');
  assert.equal(metaRes.selectedAfterShiftDown, '2 selected');
  assert.ok(metaRes.apiCount >= 8);

  const fxRes = await ev(`
    // Exercise fx.js flip (move + enter + long list + flashMarked)
    const box = document.getElementById('flip-box');
    box.innerHTML = '<div class="flip-row" data-fx-key="k1">1</div><div class="flip-row" data-fx-key="k2">2</div>';
    VEXT.fx.mark('k3');
    VEXT.fx.flip(box, () => {
      box.innerHTML = '<div class="flip-row" data-fx-key="k2">2</div><div class="flip-row" data-fx-key="k1">1</div><div class="flip-row" data-fx-key="k3">3</div>';
    });
    const flashed = box.querySelector('[data-fx-key="k3"]').classList.contains('fx-flash');
    // Long list branch (>150)
    VEXT.fx.flip(box, () => {
      box.innerHTML = Array.from({ length: 155 }, (_, i) => '<div class="flip-row" data-fx-key="x' + i + '">' + i + '</div>').join('');
    });
    const freshLong = box.classList.contains('fx-fresh');
    // Exercise scan-wall.js + fx-scan3d.js on Scan section
    window.__TEST__.section = 'scan';
    document.dispatchEvent(new CustomEvent('vext:sectionchange', { detail: { section: 'scan' } }));
    await new Promise(r => setTimeout(r, 200));
    const wallStats = VEXT.scanWall.stats();
    // Trigger scan start, error end, and ok end in fx-scan3d
    document.dispatchEvent(new CustomEvent('vext:scan', { detail: { phase: 'start', at: Date.now(), expectedMs: 1000 } }));
    await new Promise(r => setTimeout(r, 120));
    document.dispatchEvent(new CustomEvent('vext:scan', { detail: { phase: 'end', ok: false } }));
    await new Promise(r => setTimeout(r, 120));
    document.dispatchEvent(new CustomEvent('vext:scan', { detail: { phase: 'end', ok: true } }));
    await new Promise(r => setTimeout(r, 120));
    const fxStats = VEXT.fx.stats();
    document.dispatchEvent(new CustomEvent('vext:sectionchange', { detail: { section: 'actions' } }));
    return { flashed, freshLong, wallReady: wallStats.ready, wallPics: wallStats.pictures, scanFrames: fxStats.scan3d?.frames || 0 };
  `);
  assert.equal(fxRes.flashed, true);
  assert.equal(fxRes.freshLong, true);
  assert.equal(fxRes.wallReady, true);
  assert.equal(fxRes.wallPics, 6);
  assert.ok(fxRes.scanFrames >= 1);

  // Collect Part A V8 coverage BEFORE navigating away (navigation resets per-page V8 script ranges).
  await collectCoverage(send, root, 'sonar-goal-frontend-b-main');
  await startCoverage(send);

  // ---- Part B: real plugin-frame.html + plugin-frame.js in Chromium (normal + patcher) ----
  await send('Page.addScriptToEvaluateOnNewDocument', {
    source: `
      window.__VEXT__ = { apiBase: 'http://127.0.0.1:${port}', token: 'tok' };
      window.__IPC__ = [];
      window.__LISTENERS__ = {};
      window.__TAURI__ = {
        core: {
          invoke: async (cmd, args) => {
            window.__IPC__.push([cmd, args || null]);
            if (cmd === 'plugin_frame_info') return { pluginId: 7, name: 'Test Synth', mode: 'normal', titleHeight: 32, controlsHeight: 36, view: { contentW: 800, contentH: 600, viewW: 400, viewH: 300, x: 10, y: 20, barX: true, barY: true } };
            if (cmd === 'plugin_frame_toggle') return { mode: args.mode };
            return {};
          },
        },
        event: {
          listen: (name, cb) => { window.__LISTENERS__[name] = cb; },
          emitTo: async (...a) => { window.__IPC__.push(['emit', ...a]); },
        },
        menu: {
          MenuItem: { new: async opts => opts },
          Menu: { new: async ({ items }) => ({ popup: async () => { window.__MENU_ITEMS__ = items; } }) },
        },
        dpi: { LogicalPosition: class { constructor(x, y) { this.x = x; this.y = y; } } },
      };
    `,
  });

  await send('Page.navigate', { url: `http://127.0.0.1:${port}/static/plugin-frame.html?id=7&name=TestSynth` });
  await sleep(250);

  const pfRes = await ev(`
    const autoText = document.getElementById('pf-auto-db').textContent;
    const autoTitle = document.getElementById('pf-auto').title;
    const bypassTitleBefore = document.getElementById('pf-bypass').title;
    // Toggle auto-balance and bypass
    document.getElementById('pf-auto').click();
    document.getElementById('pf-bypass').click();
    await new Promise(r => setTimeout(r, 80));
    const bypassPressed = document.getElementById('pf-bypass').getAttribute('aria-pressed');
    const bypassTitleAfter = document.getElementById('pf-bypass').title;
    // Knob drag + keyboard + dblclick + wheel
    const inKnob = document.getElementById('pf-in');
    inKnob.setPointerCapture = () => {};
    inKnob.dispatchEvent(new PointerEvent('pointerdown', { button: 0, pointerId: 1, clientY: 100, bubbles: true }));
    inKnob.dispatchEvent(new PointerEvent('pointermove', { pointerId: 1, clientY: 88, bubbles: true }));
    inKnob.dispatchEvent(new PointerEvent('pointerup', { pointerId: 1, clientY: 88, bubbles: true }));
    inKnob.dispatchEvent(new WheelEvent('wheel', { deltaY: -100, bubbles: true, cancelable: true }));
    inKnob.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true }));
    inKnob.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
    // Capture menu
    document.getElementById('pf-capture').click();
    await new Promise(r => setTimeout(r, 40));
    if (window.__MENU_ITEMS__?.[0]) await window.__MENU_ITEMS__[0].action();
    // Minimize / Space
    document.getElementById('pf-min').click();
    document.dispatchEvent(new KeyboardEvent('keydown', { code: 'Space', bubbles: true, cancelable: true }));
    await new Promise(r => setTimeout(r, 40));
    return { autoText, autoTitle, bypassTitleBefore, bypassPressed, bypassTitleAfter, ipcCount: window.__IPC__.length };
  `);
  assert.equal(pfRes.autoText, '+1.5');
  assert.match(pfRes.autoTitle, /Applying \+1\.5 dB now/);
  assert.match(pfRes.bypassTitleBefore, /Bypass: hear the sound/);
  assert.equal(pfRes.bypassPressed, 'true');
  assert.match(pfRes.bypassTitleAfter, /Bypassed: you hear the sound/);
  assert.ok(pfRes.ipcCount >= 4);

  await collectCoverage(send, root, 'sonar-goal-frontend-b-pf-normal');
  await startCoverage(send);

  // Patcher instrument mode
  hostState = { state: 'open', is_instrument: true, bypass: false, gain: { in_db: 0, out_db: 0, auto_balance: false, balance_db: 0 }, no_output_note: 'No audio output' };
  await send('Page.navigate', { url: `http://127.0.0.1:${port}/static/plugin-frame.html?id=7&name=PatchInst&patcher=true` });
  await sleep(250);
  const pfPatcher = await ev(`
    const res = {
      autoDisabled: document.getElementById('pf-auto').disabled,
      autoTitle: document.getElementById('pf-auto').title,
      bypassDisabled: document.getElementById('pf-bypass').disabled,
      bypassTitle: document.getElementById('pf-bypass').title,
      noteText: document.getElementById('pf-note').textContent,
    };
    document.getElementById('pf-bypass').click();
    await new Promise(r => setTimeout(r, 60));
    res.bypassTitleAfter = document.getElementById('pf-bypass').title;
    return res;
  `);
  assert.equal(pfPatcher.autoDisabled, true);
  assert.match(pfPatcher.autoTitle, /not available in the patcher/);
  assert.equal(pfPatcher.bypassDisabled, false);
  assert.equal(pfPatcher.bypassTitle, 'Mute instrument');
  assert.equal(pfPatcher.bypassTitleAfter, 'Unmute instrument');
  assert.equal(pfPatcher.noteText, 'No audio output');

  assert.deepEqual(errors, [], `Uncaught browser errors: ${JSON.stringify(errors)}`);
  await collectCoverage(send, root, 'sonar-goal-frontend-b-pf-patcher');
  console.log('PASS: Sonar goal frontend B Chromium UI & coverage suite');
} finally {
  if (ws) ws.close();
  browser.kill();
  server.close();
}
