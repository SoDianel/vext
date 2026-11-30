// Real headless Chromium UI tests for Patcher frontend (GC):
// optimistic UI + 409 rollback, node states, cable select/reroute/Escape,
// bridging delete, atomic splice, drag-race guard, status persistence, Add button,
// and keyboard navigation/connect/delete.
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

function makeInitialGraph() {
  return {
    nodes: [
      { id: 'in', kind: 'input', position: { x: 40, y: 120 } },
      { id: 'fx1', kind: 'plugin', plugin_id: 1, name: 'Fixture EQ', instrument: false, bypass: false, position: { x: 240, y: 120 }, status: 'open', instance_id: 11, editor_hwnd: 9001, editor_width: 400, editor_height: 300 },
      { id: 'out', kind: 'output', position: { x: 460, y: 120 } },
      { id: 'ana_a', kind: 'analyzer_a', position: { x: 460, y: 240 } },
      { id: 'ana_b', kind: 'analyzer_b', position: { x: 460, y: 340 } },
    ],
    edges: [
      { id: 'e_in_fx1', from: 'in', to: 'fx1', type: 'audio' },
      { id: 'e_fx1_out', from: 'fx1', to: 'out', type: 'audio' },
    ],
    viewport: { x: 20, y: 20, zoom: 1, grid: false, grid_size: 20 },
  };
}

let state = {
  mode: 'patcher',
  revision: 1,
  graph: makeInitialGraph(),
  status: { processing_available: true, error: null, node_errors: {}, midi: { failed: [], missing: [] }, output_peak: 0.2, output_clipping: false },
};
let presets = {};
let nextEdgeNum = 10;
let nextNodeNum = 10;
let apiLog = [];
let nextPostEdgeBehavior = null; // { status, detail, delayMs }
let nextPatchBehavior = null; // { status, detail, delayMs }
let nextNodeExtra = null; // extra fields for the next POST /nodes (instance_id, status, …)

const catalog = [
  { id: 1, name: 'Fixture EQ', vendor: 'Acme', plugin_type: 'effect', categories: ['EQ'], has_image: false },
  { id: 2, name: 'Fixture Comp', vendor: 'Acme', plugin_type: 'effect', categories: ['Dynamics'], has_image: false },
  { id: 3, name: 'Fixture Synth', vendor: 'Beta', plugin_type: 'synth', categories: ['Synth'], has_image: false },
];

function snapshot(extra = {}) {
  return { ...JSON.parse(JSON.stringify(state)), ...extra };
}

function bridgeDeleteNode(nodeId) {
  const ins = state.graph.edges.filter((e) => e.to === nodeId && e.type === 'audio');
  const outs = state.graph.edges.filter((e) => e.from === nodeId && e.type === 'audio');
  const keep = state.graph.edges.filter((e) => e.from !== nodeId && e.to !== nodeId);
  const seen = new Set(keep.map((e) => `${e.from}|${e.to}|${e.type}`));
  const bridged = [];
  for (const i of ins) {
    for (const o of outs) {
      if (i.from === o.to || seen.has(`${i.from}|${o.to}|audio`)) continue;
      seen.add(`${i.from}|${o.to}|audio`);
      const id = 'e_br_' + ++nextEdgeNum;
      keep.push({ id, from: i.from, to: o.to, type: 'audio' });
      bridged.push(id);
    }
  }
  state.graph.nodes = state.graph.nodes.filter((n) => n.id !== nodeId);
  state.graph.edges = keep;
  state.revision++;
  return bridged;
}

const fixtureHtml = `<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <link rel="stylesheet" href="/static/style.css">
  <link rel="stylesheet" href="/static/css/playground.css">
  <style>
    body { margin: 0; height: 100vh; display: flex; }
    .pg-plugins { width: 960px; height: 640px; display: flex; flex-direction: column; background: var(--bg-control); }
  </style>
</head>
<body>
  <section class="pg-plugins">
    <div class="pg-processing-switch">
      <button type="button" data-mode="single">Single</button>
      <button type="button" data-mode="patcher">Patcher</button>
    </div>
    <div class="pg-single" hidden>Single view</div>
    <div class="pg-patcher"></div>
  </section>
  <script>
    window.__TAURI_CALLS__ = [];
    window.__TAURI__ = {
      core: {
        invoke: async (cmd, args) => {
          window.__TAURI_CALLS__.push([cmd, args]);
          return {};
        },
      },
    };
    window.VEXT = {
      API_BASE: '',
      escHtml: (s) => String(s ?? '').replaceAll(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
      confirmDialog: async () => true,
      promptDialog: async () => 'TestPreset',
      api: async (url, opts = {}) => {
        const r = await fetch(url, opts);
        const body = await r.json().catch(() => ({}));
        if (!r.ok) {
          const e = new Error(body.detail || ('HTTP ' + r.status));
          e.status = r.status;
          throw e;
        }
        return body;
      },
    };
  </script>
  <script src="/static/js/playground-patcher.js"></script>
  <script>
    window.__PATCHER__ = window.VEXT.PlaygroundPatcher.create(document.querySelector('.pg-plugins'), { onLayout() {} });
  </script>
</body>
</html>`;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://127.0.0.1');
  const chunks = [];
  req.on('data', (c) => chunks.push(c));
  req.on('end', async () => {
    const raw = Buffer.concat(chunks).toString('utf8');
    const jsonBody = raw ? JSON.parse(raw) : {};
    const sendJson = (code, obj) => {
      res.statusCode = code;
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify(obj));
    };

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
      const ctype = rel.endsWith('.js')
        ? 'text/javascript; charset=utf-8'
        : rel.endsWith('.css')
          ? 'text/css; charset=utf-8'
          : rel.endsWith('.png')
            ? 'image/png'
            : 'text/plain';
      res.setHeader('Content-Type', ctype);
      return fs.createReadStream(file).pipe(res);
    }

    if (url.pathname.startsWith('/api/')) {
      apiLog.push([req.method, url.pathname, jsonBody]);
    }
    if (url.pathname === '/api/playground/plugins') return sendJson(200, catalog);
    if (url.pathname === '/api/midi/devices') return sendJson(200, { inputs: [{ id: 'm1', name: 'Keystation' }], reserved_inputs: [] });

    if (url.pathname === '/api/playground/patcher' && req.method === 'GET') {
      return sendJson(200, snapshot());
    }
    if (url.pathname === '/api/playground/patcher/presets' && req.method === 'GET') {
      return sendJson(200, Object.keys(presets));
    }
    if (url.pathname.startsWith('/api/playground/patcher/presets/') && req.method === 'POST') {
      const parts = url.pathname.split('/');
      const name = decodeURIComponent(parts[5]);
      if (parts[6] === 'load') {
        if (!presets[name]) return sendJson(404, { detail: 'Preset not found' });
        state.graph = JSON.parse(JSON.stringify(presets[name]));
        state.revision++;
        return sendJson(200, snapshot());
      }
      presets[name] = JSON.parse(JSON.stringify(state.graph));
      return sendJson(200, snapshot());
    }
    if (url.pathname === '/api/playground/patcher/edges' && req.method === 'POST') {
      const beh = nextPostEdgeBehavior;
      nextPostEdgeBehavior = null;
      if (beh?.delayMs) await sleep(beh.delayMs);
      if (beh?.status) return sendJson(beh.status, { detail: beh.detail || 'Edge rejected' });
      const edge = { id: 'e_' + ++nextEdgeNum, from: jsonBody.from, to: jsonBody.to, type: jsonBody.type || 'audio' };
      state.graph.edges.push(edge);
      state.revision++;
      return sendJson(200, snapshot());
    }
    if (url.pathname.startsWith('/api/playground/patcher/edges/') && req.method === 'DELETE') {
      const id = decodeURIComponent(url.pathname.split('/').pop());
      const exists = state.graph.edges.some((e) => e.id === id);
      if (!exists) return sendJson(404, { detail: 'Edge not found' });
      state.graph.edges = state.graph.edges.filter((e) => e.id !== id);
      state.revision++;
      return sendJson(200, snapshot());
    }
    if (url.pathname === '/api/playground/patcher/nodes' && req.method === 'POST') {
      const extra = nextNodeExtra || {};
      nextNodeExtra = null;
      const node = {
        ...jsonBody,
        ...extra,
        id: jsonBody.id || 'n_' + ++nextNodeNum,
        status: extra.status || 'open',
        name: jsonBody.kind === 'plugin' ? catalog.find((c) => c.id === jsonBody.plugin_id)?.name || 'Plugin' : undefined,
      };
      state.graph.nodes.push(node);
      state.revision++;
      return sendJson(200, snapshot());
    }
    if (url.pathname === '/api/playground/patcher/splice' && req.method === 'POST') {
      const targetEdge = state.graph.edges.find((e) => e.id === jsonBody.edge_id);
      if (!targetEdge) return sendJson(404, { detail: 'Edge missing' });
      const node = {
        ...jsonBody.node,
        id: jsonBody.node.id || 'sp_' + ++nextNodeNum,
        status: 'open',
        name: catalog.find((c) => c.id === jsonBody.node.plugin_id)?.name || 'Splice FX',
      };
      state.graph.nodes.push(node);
      state.graph.edges = state.graph.edges.filter((e) => e.id !== targetEdge.id);
      state.graph.edges.push(
        { id: 'e_' + ++nextEdgeNum, from: targetEdge.from, to: node.id, type: 'audio' },
        { id: 'e_' + ++nextEdgeNum, from: node.id, to: targetEdge.to, type: 'audio' },
      );
      state.revision++;
      return sendJson(200, snapshot({ node_id: node.id }));
    }
    if (url.pathname.startsWith('/api/playground/patcher/nodes/') && url.pathname.endsWith('/controls') && req.method === 'PATCH') {
      const beh = nextPatchBehavior;
      nextPatchBehavior = null;
      if (beh?.delayMs) await sleep(beh.delayMs);
      if (beh?.status) return sendJson(beh.status, { detail: beh.detail || 'Controls rejected' });
      const id = decodeURIComponent(url.pathname.split('/')[5]);
      const node = state.graph.nodes.find((n) => n.id === id);
      if (!node) return sendJson(404, { detail: 'Node not found' });
      Object.assign(node, jsonBody);
      if (beh?.overridePos) node.position = { ...beh.overridePos };
      state.revision++;
      return sendJson(200, snapshot());
    }
    if (url.pathname === '/api/playground/patcher/mode' && req.method === 'POST') {
      state.mode = jsonBody.mode || 'patcher';
      state.revision++;
      return sendJson(200, snapshot());
    }
    if (url.pathname.startsWith('/api/playground/patcher/nodes/') && url.pathname.endsWith('/editor') && req.method === 'POST') {
      return sendJson(200, snapshot());
    }
    if (url.pathname.startsWith('/api/playground/patcher/nodes/') && req.method === 'DELETE') {
      const id = decodeURIComponent(url.pathname.split('/')[5]);
      const bridged = bridgeDeleteNode(id);
      return sendJson(200, snapshot({ bridged }));
    }
    if (url.pathname === '/api/playground/patcher/graph' && req.method === 'PUT') {
      state.graph = jsonBody.graph || jsonBody;
      state.revision++;
      return sendJson(200, snapshot());
    }
    return sendJson(404, { detail: 'Unknown route: ' + url.pathname });
  });
});

await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
const port = server.address().port;
const free = net.createServer();
await new Promise((resolve) => free.listen(0, '127.0.0.1', resolve));
const debugPort = free.address().port;
await new Promise((resolve) => free.close(resolve));

const chrome =
  process.env.VEXT_TEST_CHROME ||
  path.join(
    process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData/Local'),
    'ms-playwright/chromium_headless_shell-1252/chrome-headless-shell-win64/chrome-headless-shell.exe',
  );
const browser = spawn(
  chrome,
  ['--headless', '--disable-gpu', `--remote-debugging-port=${debugPort}`, '--window-size=1280,900', 'about:blank'],
  { windowsHide: true, stdio: 'ignore' },
);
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
  await new Promise((r) => ws.addEventListener('open', r));

  let seq = 0;
  const pending = new Map();
  const pageErrors = [];
  ws.addEventListener('message', (e) => {
    const m = JSON.parse(e.data);
    if (m.id && pending.has(m.id)) {
      pending.get(m.id)(m);
      pending.delete(m.id);
    }
    if (m.method === 'Runtime.exceptionThrown') pageErrors.push(m.params.exceptionDetails);
  });

  const send = (method, params = {}) =>
    new Promise((resolve, reject) => {
      const id = ++seq;
      const t = setTimeout(() => reject(new Error('CDP timeout: ' + method)), 20000);
      pending.set(id, (msg) => {
        clearTimeout(t);
        resolve(msg);
      });
      ws.send(JSON.stringify({ id, method, params }));
    });
  const ev = async (code) => {
    const r = await send('Runtime.evaluate', {
      expression: `(async()=>{${code}})()`,
      awaitPromise: true,
      returnByValue: true,
    });
    if (r.result?.exceptionDetails) throw new Error(JSON.stringify(r.result.exceptionDetails));
    return r.result.result.value;
  };

  await send('Runtime.enable');
  await send('Page.enable');
  await startCoverage(send);
  await send('Page.navigate', { url: `http://127.0.0.1:${port}/` });
  await ev(`
    while (!document.querySelector('[data-node="fx1"]')) await new Promise((r) => setTimeout(r, 30));
  `);

  // 0. Empty hint: top-center of the canvas and dismissed by the first interaction.
  // Loaded on a graph with only built-ins so no removable node hides it.
  state.graph = {
    nodes: [
      { id: 'in', kind: 'input', position: { x: 40, y: 120 } },
      { id: 'out', kind: 'output', position: { x: 460, y: 120 } },
      { id: 'ana_a', kind: 'analyzer_a', position: { x: 460, y: 240 } },
      { id: 'ana_b', kind: 'analyzer_b', position: { x: 460, y: 340 } },
    ],
    edges: [{ id: 'e_in_out', from: 'in', to: 'out', type: 'audio' }],
    viewport: { x: 20, y: 20, zoom: 1, grid: false, grid_size: 20 },
  };
  state.revision++;
  await send('Page.navigate', { url: `http://127.0.0.1:${port}/` });
  const hintRes = await ev(`
    for (let i = 0; i < 100 && !document.querySelector('[data-node="out"]'); i++) await new Promise((r) => setTimeout(r, 30));
    await new Promise((r) => setTimeout(r, 120));
    const hint = document.querySelector('.patch-empty-hint');
    const shown = !hint.hidden;
    const top = getComputedStyle(hint).top;
    const canvas = document.querySelector('.patch-canvas');
    canvas.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, pointerId: 31, clientX: 430, clientY: 330 }));
    canvas.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, button: 0, pointerId: 31, clientX: 430, clientY: 330 }));
    const dismissedImmediately = hint.hidden;
    await new Promise((r) => setTimeout(r, 1300));
    return { shown, top, dismissedImmediately, staysHidden: hint.hidden };
  `);
  assert.equal(hintRes.shown, true, 'Empty hint shows when only built-ins remain');
  assert.equal(hintRes.top, '14px', 'Empty hint sits at the top of the canvas, off the wires');
  assert.equal(hintRes.dismissedImmediately, true, 'Empty hint hides immediately on canvas interaction');
  assert.equal(hintRes.staysHidden, true, 'Empty hint stays hidden after dismissal');

  // 0b. A newly added plugin auto-opens its container first (hwnd null), then its editor.
  state.graph = makeInitialGraph();
  state.revision++;
  await sleep(1300);
  nextNodeExtra = { instance_id: 501, editor_hwnd: null, status: 'loading' };
  const autoOpenFirst = await ev(`
    document.querySelector('[data-action="add"]').click();
    const srch = document.querySelector('[data-search]');
    srch.value = 'Fixture Comp';
    srch.dispatchEvent(new Event('input', { bubbles: true }));
    document.querySelector('[data-add-plugin="2"]').click();
    await new Promise((r) => setTimeout(r, 200));
    const node = [...document.querySelectorAll('.patch-node')].find((el) => (el.getAttribute('aria-label') || '').includes('Fixture Comp'));
    const calls = window.__TAURI_CALLS__.filter(([cmd, a]) => cmd === 'plugin_frame_open' && a.pluginId === 501).map(([, a]) => a);
    return { nodeId: node?.dataset.node || null, callCount: calls.length, firstHwnd: calls[0]?.hwnd, mode: calls[0]?.mode };
  `);
  assert.ok(autoOpenFirst.nodeId, 'New plugin node rendered');
  assert.equal(autoOpenFirst.callCount, 1, 'Container opens once while the plugin still loads');
  assert.equal(autoOpenFirst.firstHwnd, null, 'Container opens first, without an editor window');
  assert.equal(autoOpenFirst.mode, 'patcher');

  const autoOpenedNode = state.graph.nodes.find((n) => n.id === autoOpenFirst.nodeId);
  assert.ok(autoOpenedNode, 'Server holds the added node');
  autoOpenedNode.status = 'open';
  autoOpenedNode.editor_hwnd = 9022;
  autoOpenedNode.editor_width = 320;
  autoOpenedNode.editor_height = 240;
  state.revision++;
  const autoOpenReady = await ev(`
    await new Promise((r) => setTimeout(r, 1400));
    const calls = window.__TAURI_CALLS__.filter(([cmd, a]) => cmd === 'plugin_frame_open' && a.pluginId === 501).map(([, a]) => a);
    const last = calls[calls.length - 1] || {};
    return { callCount: calls.length, lastHwnd: last.hwnd, width: last.width, height: last.height };
  `);
  assert.equal(autoOpenReady.callCount, 2, 'Editor opens once the plugin is ready');
  assert.equal(autoOpenReady.lastHwnd, 9022, 'Second open passes the editor hwnd');
  assert.equal(autoOpenReady.width, 320);
  assert.equal(autoOpenReady.height, 240);

  // Cleanup: drop the added node and start the rest of the suite on a fresh page.
  state.graph.nodes = state.graph.nodes.filter((n) => n.id !== autoOpenFirst.nodeId);
  state.graph.edges = state.graph.edges.filter((e) => e.from !== autoOpenFirst.nodeId && e.to !== autoOpenFirst.nodeId);
  state.revision++;
  apiLog = [];
  await send('Page.navigate', { url: `http://127.0.0.1:${port}/` });
  await ev(`
    while (!document.querySelector('[data-node="fx1"]')) await new Promise((r) => setTimeout(r, 30));
  `);

  // 1. Optimistic connect then rollback on 409 + status kept across poll
  nextPostEdgeBehavior = { status: 409, detail: 'Graph revision conflict on connect', delayMs: 220 };
  const connectRollback = await ev(`
    const outPort = document.querySelector('[data-node="in"] [data-port="out"]');
    const inPort = document.querySelector('[data-node="ana_a"] [data-port="in"]');
    outPort.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, pointerId: 1 }));
    outPort.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, button: 0, pointerId: 1 }));
    inPort.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, pointerId: 2 }));
    // Immediately (0 ms, before 220 ms server 409) cable must already be optimistically drawn!
    const optimisticCount = document.querySelectorAll('g[data-edge-group]').length;
    await new Promise((r) => setTimeout(r, 350));
    const rolledBackCount = document.querySelectorAll('g[data-edge-group]').length;
    const errText = document.querySelector('.patch-status').textContent;
    const errClass = document.querySelector('.patch-status').classList.contains('is-error');
    const targetErrVisible = !document.querySelector('.patch-connect-error').hidden;
    // Wait > 1.2s so pollState fires at least once, verify error message is NOT wiped!
    await new Promise((r) => setTimeout(r, 1250));
    const statusAfterPoll = document.querySelector('.patch-status').textContent;
    return { optimisticCount, rolledBackCount, errText, errClass, targetErrVisible, statusAfterPoll };
  `);
  assert.equal(connectRollback.optimisticCount, 3, 'Optimistic connect drew cable immediately');
  assert.equal(connectRollback.rolledBackCount, 2, '409 rolled back optimistic cable');
  assert.match(connectRollback.errText, /Graph revision conflict on connect/);
  assert.equal(connectRollback.errClass, true);
  assert.equal(connectRollback.targetErrVisible, true, 'Rejection reason shown beside target');
  assert.match(connectRollback.statusAfterPoll, /Graph revision conflict/, 'Poll must not wipe rejection reason');

  // 2. Cable click selects but does NOT delete; Escape cancels reroute and restores edge
  const cableRes = await ev(`
    const hit = document.querySelector('.patch-wire-hit[data-edge="e_in_fx1"]');
    const r = hit.getBoundingClientRect();
    hit.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, pointerId: 3, clientX: r.left + 10, clientY: r.top + 5 }));
    hit.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, button: 0, pointerId: 3, clientX: r.left + 10, clientY: r.top + 5 }));
    await new Promise((res) => setTimeout(res, 50));
    const selectedAfterClick = document.querySelector('.patch-wire[data-edge="e_in_fx1"]').classList.contains('is-selected');
    const countAfterClick = document.querySelectorAll('g[data-edge-group]').length;
    // Now start dragging cable end (reroute) then press Escape
    hit.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, pointerId: 4, clientX: r.left + 20, clientY: r.top + 5 }));
    document.querySelector('.patch-canvas').dispatchEvent(new PointerEvent('pointermove', { bubbles: true, pointerId: 4, clientX: r.left + 60, clientY: r.top + 40 }));
    const isRerouting = document.querySelector('.patch-wire[data-edge="e_in_fx1"]').classList.contains('is-rerouting');
    document.querySelector('.pg-patcher').dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    const restoredAfterEsc = !document.querySelector('.patch-wire[data-edge="e_in_fx1"]').classList.contains('is-rerouting');
    const countAfterEsc = document.querySelectorAll('g[data-edge-group]').length;
    return { selectedAfterClick, countAfterClick, isRerouting, restoredAfterEsc, countAfterEsc };
  `);
  assert.equal(cableRes.selectedAfterClick, true, 'Cable click selects cable');
  assert.equal(cableRes.countAfterClick, 2, 'Cable click must not delete cable');
  assert.equal(cableRes.isRerouting, true, 'Dragging cable enters reroute');
  assert.equal(cableRes.restoredAfterEsc, true, 'Escape cancels reroute');
  assert.equal(cableRes.countAfterEsc, 2, 'Escape preserves original edge');
  assert.equal(apiLog.some(([m]) => m === 'DELETE'), false, 'No DELETE called on click or cancelled reroute');

  // 3. Bypass class applied + BYPASSED badge + bypassed cable class + node state classes (loading/error/missing/unavailable)
  const bypassRes = await ev(`
    const btn = document.querySelector('[data-node="fx1"] [data-node-action="bypass"]');
    btn.click();
    const immediateBypassed = document.querySelector('[data-node="fx1"]').classList.contains('is-bypassed');
    const badgeText = document.querySelector('[data-node="fx1"] .patch-node-badge')?.textContent;
    const wireBypassed = document.querySelector('.patch-wire[data-edge="e_fx1_out"]').classList.contains('is-bypassed');
    await new Promise((r) => setTimeout(r, 80));
    btn.click();
    await new Promise((r) => setTimeout(r, 80));
    const cleared = !document.querySelector('[data-node="fx1"]').classList.contains('is-bypassed');
    return { immediateBypassed, badgeText, wireBypassed, cleared };
  `);
  assert.equal(bypassRes.immediateBypassed, true, 'Optimistic bypass class applied to .patch-node');
  assert.equal(bypassRes.badgeText, 'BYPASSED', 'BYPASSED badge rendered');
  assert.equal(bypassRes.wireBypassed, true, 'Cable from bypassed node gets is-bypassed');
  assert.equal(bypassRes.cleared, true, 'Bypass toggles off cleanly');

  // Inject loading, missing, unavailable, error states via poll and check classes + light/dark CSS contrast tokens
  state.graph.nodes.push(
    { id: 'n_load', kind: 'plugin', plugin_id: 2, name: 'Loading FX', position: { x: 80, y: 260 }, status: 'loading' },
    { id: 'n_miss', kind: 'plugin', plugin_id: 99, name: 'Missing FX', position: { x: 200, y: 260 }, status: 'missing', error: 'Missing from disk' },
    { id: 'n_unavail', kind: 'plugin', plugin_id: 98, name: 'FL Native', position: { x: 320, y: 260 }, status: 'unavailable', error: 'Format unsupported' },
  );
  state.revision++;
  const statesRes = await ev(`
    await new Promise((r) => setTimeout(r, 1200));
    const l = document.querySelector('[data-node="n_load"]').classList.contains('is-loading');
    const m = document.querySelector('[data-node="n_miss"]').classList.contains('is-missing');
    const mReason = document.querySelector('[data-node="n_miss"] .patch-node-reason')?.textContent;
    const u = document.querySelector('[data-node="n_unavail"]').classList.contains('is-unavailable');
    const uTitle = document.querySelector('[data-node="n_unavail"]').title;
    document.documentElement.dataset.theme = 'dark';
    const darkBg = getComputedStyle(document.querySelector('[data-node="n_miss"] .patch-node-badge')).backgroundColor;
    document.documentElement.dataset.theme = 'light';
    return { l, m, mReason, u, uTitle, darkBg };
  `);
  assert.equal(statesRes.l, true);
  assert.equal(statesRes.m, true);
  assert.equal(statesRes.mReason, 'Missing from disk');
  assert.equal(statesRes.u, true);
  assert.match(statesRes.uTitle, /Format unsupported/);

  // Clean up synthetic test nodes before drag & delete tests
  state.graph.nodes = state.graph.nodes.filter((n) => !['n_load', 'n_miss', 'n_unavail'].includes(n.id));
  state.revision++;
  await sleep(1200);

  // 4. No DOM replace during a drag (both delayed in-flight PATCH response and poll)
  nextPatchBehavior = { delayMs: 250, overridePos: { x: 460, y: 155 } };
  const dragRes = await ev(`
    // Trigger an in-flight PATCH on 'out' BEFORE starting drag of 'fx1'
    const outEl = document.querySelector('[data-node="out"]');
    outEl.focus();
    outEl.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }));
    await new Promise((res) => setTimeout(res, 110)); // fires the delayed PATCH
    const art = document.querySelector('[data-node="fx1"]');
    const r = art.getBoundingClientRect();
    art.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, pointerId: 9, clientX: r.left + 20, clientY: r.top + 20 }));
    document.querySelector('.patch-canvas').dispatchEvent(new PointerEvent('pointermove', { bubbles: true, pointerId: 9, clientX: r.left + 70, clientY: r.top + 45 }));
    await new Promise((res) => requestAnimationFrame(() => requestAnimationFrame(res)));
    window.__DRAG_EL__ = art;
    return { leftDuringDrag: parseFloat(art.style.left) };
  `);
  // Wait for delayed PATCH response (returns y=155) + poll while drag is still active
  await sleep(1250);
  const dragFinishRes = await ev(`
    const artNow = document.querySelector('[data-node="fx1"]');
    const sameElement = artNow === window.__DRAG_EL__;
    const outTopDuringDrag = parseFloat(document.querySelector('[data-node="out"]').style.top);
    const r = artNow.getBoundingClientRect();
    document.querySelector('.patch-canvas').dispatchEvent(new PointerEvent('pointerup', { bubbles: true, pointerId: 9, clientX: r.left + 20, clientY: r.top + 20 }));
    await new Promise((res) => setTimeout(res, 120));
    const outTopAfterDrop = parseFloat(document.querySelector('[data-node="out"]').style.top);
    return { sameElement, outTopDuringDrag, outTopAfterDrop };
  `);
  assert.ok(dragRes.leftDuringDrag > 240, 'Node moved during drag');
  assert.equal(dragFinishRes.sameElement, true, 'DOM element was NOT replaced during drag');
  assert.equal(dragFinishRes.outTopDuringDrag, 130, 'Deferred PATCH did not re-render DOM mid-drag');
  assert.equal(dragFinishRes.outTopAfterDrop, 155, 'Deferred snapshot applied once drag ended');

  // 5. Add button opens picker (normal & fullscreen) and Splice uses single POST /splice
  const addAndSpliceRes = await ev(`
    const addBtn = document.querySelector('[data-action="add"]');
    addBtn.click();
    const openNormal = !document.querySelector('.patch-picker').hidden;
    document.querySelector('[data-action="fullscreen"]').click();
    const inFullscreen = document.querySelector('.pg-patcher').classList.contains('is-fullscreen');
    const addVisibleFs = addBtn.offsetWidth > 0 && addBtn.offsetHeight > 0;
    document.querySelector('[data-action="fullscreen"]').click();
    document.querySelector('[data-action="close-picker"]').click();

    // Test splice via context menu on e_in_fx1
    const hit = document.querySelector('.patch-wire-hit[data-edge="e_in_fx1"]');
    hit.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 160, clientY: 140 }));
    const addFxBtn = [...document.querySelectorAll('.patch-ctxmenu button')].find((b) => b.textContent.includes('Add effect'));
    addFxBtn.click();
    const search = document.querySelector('[data-search]');
    search.value = 'Fixture Comp';
    search.dispatchEvent(new Event('input', { bubbles: true }));
    document.querySelector('[data-add-plugin="2"]').click();
    await new Promise((r) => setTimeout(r, 120));
    return { openNormal, inFullscreen, addVisibleFs, nodeCount: document.querySelectorAll('.patch-node').length };
  `);
  assert.equal(addAndSpliceRes.openNormal, true, 'Add button opens picker');
  assert.equal(addAndSpliceRes.inFullscreen, true);
  assert.equal(addAndSpliceRes.addVisibleFs, true, 'Add button visible in fullscreen');
  assert.equal(addAndSpliceRes.nodeCount, 6, 'Splice added 1 node');
  assert.equal(apiLog.filter(([m, p]) => m === 'POST' && p === '/api/playground/patcher/splice').length, 1, 'Splice used single POST /splice');

  // 6. Delete shows bridged cable + status + deleteSelection skips already-gone edge (no 404)
  apiLog = [];
  const deleteBridgeRes = await ev(`
    const comp = [...document.querySelectorAll('.patch-node')].find((el) => el.textContent.includes('Fixture Comp'));
    const compId = comp.dataset.node;
    comp.querySelector('[data-node-action="remove"]').click();
    const statusImmediately = document.querySelector('.patch-status').textContent;
    const bridgedWireImmediate = document.querySelector('.patch-wire.is-bridged');
    await new Promise((r) => setTimeout(r, 120));
    const edgesAfter = document.querySelectorAll('g[data-edge-group]').length;
    return { compId, statusImmediately, hasBridgedAnim: !!bridgedWireImmediate, edgesAfter };
  `);
  assert.match(deleteBridgeRes.statusImmediately, /Removed Fixture Comp — General Input is now connected to Fixture EQ/);
  assert.equal(deleteBridgeRes.hasBridgedAnim, true, 'Bridged cable animated in');
  assert.equal(deleteBridgeRes.edgesAfter, 2, 'Bridged edge kept total edges at 2');

  // 7. Keyboard: Tab/focus node, Enter opens editor, arrow nudges, C connects, Delete deletes cable & node
  apiLog = [];
  const kbRes = await ev(`
    const inNode = document.querySelector('[data-node="in"]');
    const fx1Node = document.querySelector('[data-node="fx1"]');
    const nodeAria = fx1Node.getAttribute('aria-label');
    const portAria = fx1Node.querySelector('[data-port="in"]').getAttribute('aria-label');
    const wireAria = document.querySelector('.patch-wire-hit').getAttribute('aria-label');

    // Focus fx1 -> Enter opens editor
    fx1Node.focus();
    fx1Node.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    await new Promise((r) => setTimeout(r, 80));
    const tauriOpened = window.__TAURI_CALLS__.some(([cmd, a]) => cmd === 'plugin_frame_open' && a.pluginId === 11);

    // ArrowRight nudges fx1
    const beforeLeft = parseFloat(fx1Node.style.left);
    fx1Node.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
    const afterLeft = parseFloat(fx1Node.style.left);
    await new Promise((r) => setTimeout(r, 150));

    // Focus 'in', press C, pick Analyzer A to connect via keyboard!
    inNode.focus();
    inNode.dispatchEvent(new KeyboardEvent('keydown', { key: 'c', bubbles: true }));
    const menuOpen = !document.querySelector('.patch-connect-menu').hidden;
    const targetBtn = document.querySelector('.patch-connect-menu [data-connect-target="ana_a"]');
    targetBtn.click();
    await new Promise((r) => setTimeout(r, 120));
    const hasAnaWire = [...document.querySelectorAll('.patch-wire-hit')].some((w) => w.getAttribute('aria-label').includes('Analyzer A'));

    // Select that new cable and press Delete to delete it via keyboard
    const anaWire = [...document.querySelectorAll('.patch-wire-hit')].find((w) => w.getAttribute('aria-label').includes('Analyzer A'));
    anaWire.focus();
    anaWire.dispatchEvent(new KeyboardEvent('keydown', { key: 'Delete', bubbles: true }));
    await new Promise((r) => setTimeout(r, 120));
    const anaWireGone = ![...document.querySelectorAll('.patch-wire-hit')].some((w) => w.getAttribute('aria-label').includes('Analyzer A'));

    // Select both fx1 AND its incident cable (Shift+click), press Delete -> must bridge without 404 on edge!
    const fx1Again = document.querySelector('[data-node="fx1"]');
    const fxWire = [...document.querySelectorAll('.patch-wire-hit')].find((w) => w.dataset.edge);
    fx1Again.focus();
    const wr = fxWire.getBoundingClientRect();
    fxWire.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, pointerId: 12, shiftKey: true, clientX: wr.left + 10, clientY: wr.top + 5 }));
    fxWire.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, button: 0, pointerId: 12, shiftKey: true, clientX: wr.left + 10, clientY: wr.top + 5 }));
    document.querySelector('.pg-patcher').dispatchEvent(new KeyboardEvent('keydown', { key: 'Delete', bubbles: true }));
    await new Promise((r) => setTimeout(r, 120));
    const fx1Gone = !document.querySelector('[data-node="fx1"]');
    const statusAfterDelBoth = document.querySelector('.patch-status').textContent;
    const statusErrAfterDelBoth = document.querySelector('.patch-status').classList.contains('is-error');

    return { nodeAria, portAria, wireAria, tauriOpened, beforeLeft, afterLeft, menuOpen, hasAnaWire, anaWireGone, fx1Gone, statusAfterDelBoth, statusErrAfterDelBoth };
  `);
  assert.match(kbRes.nodeAria, /Fixture EQ/);
  assert.match(kbRes.portAria, /Fixture EQ audio input/);
  assert.match(kbRes.wireAria, /Audio cable from .* to .*/);
  assert.equal(kbRes.tauriOpened, true, 'Enter on plugin node opens editor');
  assert.ok(kbRes.afterLeft > kbRes.beforeLeft, 'ArrowRight nudged selected node');
  assert.equal(kbRes.menuOpen, true, 'Pressing C opens keyboard connect list');
  assert.equal(kbRes.hasAnaWire, true, 'Choosing target connects via keyboard');
  assert.equal(kbRes.anaWireGone, true, 'Keyboard Delete removes selected cable');
  assert.equal(kbRes.fx1Gone, true, 'Keyboard Delete removes selected node');
  assert.equal(kbRes.statusErrAfterDelBoth, false, 'Deleting node+edge together caused no 404 error: ' + kbRes.statusAfterDelBoth);

  // 8. Picker tree (Built-ins + Category + right-click), MIDI inspector, reroute commit, toolbar, marquee, validation, hide/destroy
  nextPatchBehavior = null;
  const extraRes = await ev(`
    // Add Built-ins -> MIDI device and Router via flyout menus
    const addBtn = document.querySelector('[data-action="add"]');
    addBtn.click();
    document.querySelector('[data-open-root="builtins"]').click();
    document.querySelector('[data-add-midi]').click();
    await new Promise((r) => setTimeout(r, 80));

    // Right-click canvas -> switch groupBy to category -> open Instruments -> Beta -> Fixture Synth
    const canvas = document.querySelector('.patch-canvas');
    canvas.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 300, clientY: 320 }));
    const catRadio = document.querySelector('input[name="patch-groupby"][value="category"]');
    catRadio.checked = true;
    catRadio.dispatchEvent(new Event('change', { bubbles: true }));
    document.querySelector('[data-open-root="instruments"]').click();
    document.querySelector('[data-open-items="instruments|Synth"]').click();
    document.querySelector('[data-add-plugin="3"]').click();
    await new Promise((r) => setTimeout(r, 80));

    // Add Router via search
    addBtn.click();
    const srch = document.querySelector('[data-search]');
    srch.value = 'router';
    srch.dispatchEvent(new Event('input', { bubbles: true }));
    document.querySelector('[data-add-router]').click();
    await new Promise((r) => setTimeout(r, 80));

    // Open MIDI inspector via double-click / Enter and set device & channel
    const midiNode = [...document.querySelectorAll('.patch-node')].find((n) => n.getAttribute('aria-label').includes('MIDI'));
    midiNode.focus();
    midiNode.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    const inspVisible = !document.querySelector('.patch-inspector').hidden;
    const devSel = document.querySelector('[data-control="device"]');
    devSel.value = 'm1';
    devSel.dispatchEvent(new Event('change', { bubbles: true }));
    const chSel = document.querySelector('[data-control="channel"]');
    chSel.value = '3';
    chSel.dispatchEvent(new Event('change', { bubbles: true }));
    await new Promise((r) => setTimeout(r, 80));
    document.querySelector('[data-action="close-inspector"]').click();

    // Keyboard port connect: MIDI out -> Synth in (via Enter on ports)
    const synthNode = [...document.querySelectorAll('.patch-node')].find((n) => n.getAttribute('aria-label').includes('Fixture Synth'));
    const midiOut = midiNode.querySelector('[data-port="out"]');
    const synthIn = synthNode.querySelector('[data-port="in"]');
    midiOut.focus();
    midiOut.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    synthIn.focus();
    synthIn.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    await new Promise((r) => setTimeout(r, 80));
    const midiWireLabel = document.querySelector('.patch-wire-label')?.textContent;

    // Client-side validation errors: duplicate & audio into instrument
    const inOut = document.querySelector('[data-node="in"] [data-port="out"]');
    inOut.focus();
    inOut.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    synthIn.focus();
    synthIn.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    const badConnMsg = document.querySelector('.patch-status').textContent;
    document.querySelector('.pg-patcher').dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));

    // Successful cable reroute: drag Synth->? or input->out cable to Router in
    const routerNode = [...document.querySelectorAll('.patch-node')].find((n) => n.getAttribute('aria-label').includes('Router'));
    const routerInRect = routerNode.querySelector('[data-port="in"]').getBoundingClientRect();
    const outWireHit = [...document.querySelectorAll('.patch-wire-hit')].find((w) => w.getAttribute('aria-label').includes('Audio cable from General Input'));
    const wr = outWireHit.getBoundingClientRect();
    outWireHit.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, pointerId: 21, clientX: wr.right - 6, clientY: wr.top + 4 }));
    canvas.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, pointerId: 21, clientX: routerInRect.left + 8, clientY: routerInRect.top + 8 }));
    canvas.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, pointerId: 21, clientX: routerInRect.left + 8, clientY: routerInRect.top + 8 }));
    await new Promise((r) => setTimeout(r, 120));
    const reroutedToRouter = [...document.querySelectorAll('.patch-wire-hit')].some((w) => w.getAttribute('aria-label').includes('to Router'));

    // Node context menu + keyboard ArrowDown/Home/End + Escape
    routerNode.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 250, clientY: 200 }));
    const ctxEl = document.querySelector('.patch-ctxmenu');
    ctxEl.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }));
    ctxEl.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true }));
    ctxEl.dispatchEvent(new KeyboardEvent('keydown', { key: 'End', bubbles: true }));
    ctxEl.dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true }));
    document.querySelector('.pg-patcher').dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));

    // Toolbar: grid, fit, wheel zoom, middle-drag pan, Ctrl+A, marquee, save preset, load preset
    document.querySelector('[data-action="grid"]').click();
    document.querySelector('[data-action="fit"]').click();
    canvas.dispatchEvent(new WheelEvent('wheel', { bubbles: true, cancelable: true, deltaY: -120, clientX: 200, clientY: 200 }));
    canvas.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 1, pointerId: 22, clientX: 200, clientY: 200 }));
    canvas.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, pointerId: 22, clientX: 240, clientY: 220 }));
    canvas.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, pointerId: 22, clientX: 240, clientY: 220 }));

    canvas.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, pointerId: 23, clientX: 15, clientY: 15 }));
    canvas.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, pointerId: 23, clientX: 500, clientY: 500 }));
    canvas.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, pointerId: 23, clientX: 500, clientY: 500 }));
    canvas.dispatchEvent(new KeyboardEvent('keydown', { key: 'a', ctrlKey: true, bubbles: true }));
    canvas.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));

    document.querySelector('[data-action="save"]').click();
    await new Promise((r) => setTimeout(r, 80));
    const presetsBtn = document.querySelector('[data-action="presets"]');
    presetsBtn.click();
    document.querySelector('[data-load-preset="TestPreset"]').click();
    await new Promise((r) => setTimeout(r, 80));

    // Clear all removable nodes, then mode switch single -> patcher
    document.querySelector('[data-action="clear"]').click();
    await new Promise((r) => setTimeout(r, 120));
    const clearedCount = document.querySelectorAll('.patch-node').length;
    document.querySelector('[data-mode="single"]').click();
    await new Promise((r) => setTimeout(r, 60));
    document.querySelector('[data-mode="patcher"]').click();
    await new Promise((r) => setTimeout(r, 60));

    return { inspVisible, midiWireLabel, badConnMsg, reroutedToRouter, clearedCount };
  `);
  assert.equal(extraRes.inspVisible, true);
  assert.equal(extraRes.midiWireLabel, 'Ch 3');
  assert.match(extraRes.badConnMsg, /Choose a compatible audio input|Incompatible port type|MIDI/);
  assert.equal(extraRes.reroutedToRouter, true, 'Cable reroute committed to Router');
  assert.equal(extraRes.clearedCount, 4, 'Clear left only the 4 built-ins');

  // Exercise non-409 rollback on PATCH + transient timer expiry + destroy lifecycle
  nextPatchBehavior = { status: 400, detail: 'Bad control value' };
  const errAndDestroy = await ev(`
    const outNode = document.querySelector('[data-node="out"]');
    outNode.focus();
    outNode.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }));
    await new Promise((r) => setTimeout(r, 160));
    const errText = document.querySelector('.patch-status').textContent;
    window.__PATCHER__.hide();
    window.__PATCHER__.destroy();
    return { errText };
  `);
  assert.match(errAndDestroy.errText, /Bad control value/);

  assert.equal(pageErrors.length, 0, 'Zero uncaught page exceptions: ' + JSON.stringify(pageErrors));
  await collectCoverage(send, root, 'patcher-gc-ui');
  console.log('test_patcher_gc_ui.mjs passed all assertions.');
} finally {
  if (ws) ws.close();
  browser.kill();
  server.close();
}
