// Real headless Chromium UI tests for untested frontend modules under app/static/js:
// dashboard.js, audio-settings.js, config-storage.js, database-metadata.js,
// toolbar-metrics.js, analyzer-knob.js, analyzer-timeline.js, fx.js, fx-scan3d.js, scan-wall.js.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { startCoverage, collectCoverage } from '../sonarqube/js_coverage_client.mjs';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const png = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAQAAAADCAIAAAA7ljmRAAAADklEQVQI12P4z8DAwAAABgMBAY0o9sMAAAAASUVORK5CYII=',
  'base64',
);

function makeVxpk(kind, channels, count) {
  const per = kind === 2 ? channels * 2 : channels;
  const buf = Buffer.alloc(16 + count * per * 4);
  buf.writeUInt32LE(0x4b505856, 0); // "VXPK"
  buf.writeUInt32LE(kind, 4);
  buf.writeUInt32LE(channels, 8);
  buf.writeUInt32LE(count, 12);
  for (let i = 0; i < count * per; i++) {
    buf.writeFloatLE(((i % 7) - 3) / 4, 16 + i * 4);
  }
  return buf;
}

const fixtureHtml = `<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    :root { --bg-content: rgb(242, 244, 243); --vext-taupe: rgb(169, 146, 125); --mx-soft: #888; --mx-hot: #e65a39; }
    body { margin: 0; font-family: sans-serif; }
    .mx-categories { height: 180px; padding-bottom: 8px; }
    .mx-category-list { display: grid; grid-template-columns: 1fr 1fr; }
    .an-tl-track { width: 320px; height: 48px; position: relative; }
    .an-tl-canvas { width: 320px; height: 48px; color: #4c8dff; outline-color: #999; }
    #scan-hero { width: 640px; height: 320px; position: relative; }
    #scan-stage { width: 220px; height: 220px; position: relative; }
    #scan-wall-canvas { width: 640px; height: 320px; }
  </style>
</head>
<body>
  <div id="tb-wrap">
    <span id="tb-mem"><span class="tb-value"></span></span>
    <div id="tb-midi-wrap">
      <button id="tb-midi" type="button"><span class="tb-value"></span></button>
      <div id="tb-midi-pop" hidden></div>
    </div>
  </div>
  <div id="fx-controls">
    <button type="button" data-fx-choice="auto">Auto</button>
    <button type="button" data-fx-choice="on">On</button>
    <button type="button" data-fx-choice="off">Off</button>
    <span id="fx-status"></span>
  </div>
  <div id="modal-root"></div>
  <div id="confirm-root"></div>
  <div id="scan-hero">
    <canvas id="scan-wall-canvas"></canvas>
    <div id="scan-stage"><button id="rescan-btn" type="button">Scan</button></div>
  </div>
  <div id="dashboard-root"></div>
  <div id="audio-root"></div>
  <div id="storage-root"></div>
  <div id="dbmeta-root"></div>
  <div id="knob-root"></div>
  <div id="timeline-root"></div>
  <div id="fx-list"></div>
  <div id="scope-root" style="width:420px;height:200px"></div>
  <div id="wave-root" style="width:520px;height:220px"></div>
  <div id="an-pane" style="width:480px;height:260px"><canvas id="an-canvas" width="480" height="260" style="color:#444"></canvas></div>

  <script>
    window.__STATE__ = {
      tauri: true,
      section: 'dashboard',
      nav: [],
      toasts: [],
      errors: [],
      confirmAnswer: true,
      confirmMessages: [],
      revealed: [],
      revealFail: false,
      apiCalls: [],
      apiHandlers: {},
      settingsData: { visual_effects: 'on', audio_driver: 'wasapi', audio_output_device: '', audio_sample_rate: '48000', audio_block_size: '512', audio_safe_mode: '0', audio_plugin_buffer: 'auto', midi_inputs: '', midi_output: '', midi_channel: '0', midi_block_pitchbend: '0', plugin_memory_limit_gb: '1', audio_auto_fade: '1', audio_auto_normalize: '0', audio_auto_balance: '0' },
      timelineState: null,
      pgActions: [],
    };
    window.VEXT = {
      API_BASE: '',
      _sections: {},
      registerSection(name, impl) { this._sections[name] = impl; },
      currentSection() { return window.__STATE__.section; },
      isTauri() { return window.__STATE__.tauri; },
      escHtml(s) { return String(s == null ? '' : s).replaceAll(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); },
      fmtSize(n) {
        if (!n) return '0 B';
        if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB';
        if (n >= 1024) return (n / 1024).toFixed(1) + ' KB';
        return n + ' B';
      },
      navigate(sec, params) { window.__STATE__.nav.push({ sec, params }); },
      toast(msg, err) { window.__STATE__.toasts.push({ msg, err: !!err }); },
      handleActionError(err) { window.__STATE__.errors.push(err?.message || String(err)); },
      async confirmDialog(msg) { window.__STATE__.confirmMessages.push(msg); return window.__STATE__.confirmAnswer; },
      async revealInExplorer(p) {
        window.__STATE__.revealed.push(p);
        if (window.__STATE__.revealFail) throw new Error('explorer failed');
      },
      async settings() { return { ...window.__STATE__.settingsData }; },
      async api(url, opts) {
        window.__STATE__.apiCalls.push({ url, opts });
        for (const [prefix, fn] of Object.entries(window.__STATE__.apiHandlers)) {
          if (url.startsWith(prefix)) return await fn(url, opts);
        }
        throw new Error('Unhandled API: ' + url);
      },
      playground: {
        timeline() { return window.__STATE__.timelineState; },
        seek(t) { window.__STATE__.pgActions.push(['seek', t]); },
        select(s) { window.__STATE__.pgActions.push(['select', s]); },
        setLoop(m) { window.__STATE__.pgActions.push(['loop', m]); },
      },
    };
    window.__STATE__.apiHandlers['/api/system/memory'] = async () => ({
      total: 512 * 1048576,
      processes: 4,
      parts: [
        { key: 'app', bytes: 300 * 1048576, processes: 2 },
        { key: 'backend', bytes: 112 * 1048576, processes: 1 },
        { key: 'plugins', bytes: 100 * 1048576, processes: 1 },
      ],
    });
    window.__STATE__.apiHandlers['/api/midi/activity'] = async () => ({
      seq: 1, selected: ['Keystation'], owner: 'monitor', open: ['Keystation'], failed: [],
      events: [{ seq: 1, text: 'Note On · C4 (60)', device: 'Keystation', bytes: [0x90, 60, 100], flags: [] }],
    });
    window.__STATE__.apiHandlers['/api/settings/visual_effects'] = async () => ({ ok: true });
    window.__STATE__.apiHandlers['/api/pictures/index'] = async () => ({
      '1': 's1', '2': 's2', '3': 's3', '4': 's4', '5': 's5', '6': 's6',
    });
  </script>
  <script src="/static/js/fx.js"></script>
  <script src="/static/js/scan-wall.js"></script>
  <script src="/static/js/dashboard.js"></script>
  <script src="/static/js/audio-settings.js"></script>
  <script src="/static/js/config-storage.js"></script>
  <script src="/static/js/database-metadata.js"></script>
  <script src="/static/js/toolbar-metrics.js"></script>
  <script src="/static/js/analyzer-dsp.js"></script>
  <script src="/static/js/analyzer-knob.js"></script>
  <script src="/static/js/analyzer-timeline.js"></script>
  <script src="/static/js/analyzer-stereo.js"></script>
  <script src="/static/js/analyzer-waveform.js"></script>
  <script src="/static/js/signal-scope.js"></script>
  <script src="/static/js/playground-wave.js"></script>
  <script src="/static/js/playground-signal.js"></script>
</body>
</html>`;

const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://127.0.0.1');
  if (url.pathname === '/') {
    res.setHeader('Content-Type', 'text/html; charset=utf-8');
    return res.end(fixtureHtml);
  }
  if (url.pathname === '/api/playground/audio/peaks') {
    const kind = url.searchParams.get('width') === '2' ? 1 : 2;
    res.setHeader('Content-Type', 'application/octet-stream');
    return res.end(makeVxpk(kind, 2, 64));
  }
  if (url.pathname.startsWith('/api/plugins/') && url.pathname.endsWith('/image')) {
    res.setHeader('Content-Type', 'image/png');
    return res.end(png);
  }
  if (url.pathname.startsWith('/static/')) {
    const rel = url.pathname.replace(/^\/static\//, '');
    const file = path.resolve(root, 'app/static', rel);
    const staticRoot = path.resolve(root, 'app/static') + path.sep;
    if (!file.startsWith(staticRoot) || !fs.existsSync(file)) {
      res.statusCode = 404;
      return res.end();
    }
    res.setHeader('Content-Type', rel.endsWith('.js') ? 'text/javascript; charset=utf-8' : 'text/plain');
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
  await sleep(600);

  // -----------------------------------------------------------------------
  // 1. Dashboard (empty, full, all 5 modals, nav/category clicks, error+retry)
  // -----------------------------------------------------------------------
  const dashResult = await ev(`
    const el = document.getElementById('dashboard-root');
    const sec = VEXT._sections.dashboard;
    // Empty never scanned
    __STATE__.apiHandlers['/api/dashboard'] = async () => ({ total: 0, last_scan_at: null });
    await sec.load(el);
    const emptyNever = el.textContent;

    // Empty scanned
    __STATE__.apiHandlers['/api/dashboard'] = async () => ({ total: 0, last_scan_at: '2026-11-20T10:00:00Z' });
    await sec.load(el);
    const emptyScanned = el.textContent;

    // Full catalog
    const full = {
      total: 250,
      total_size_bytes: 15 * 1024 * 1024 * 1024,
      vendors_total: 42,
      last_scan_at: '2026-11-20T10:00:00Z',
      by_format: [
        { format: 'VST3', count: 180, size_bytes: 10 * 1024 ** 3 },
        { format: 'CLAP', count: 50, size_bytes: 3 * 1024 ** 3 },
        { format: 'FL-NATIVE', count: 19, size_bytes: 1024 ** 3 },
        { format: 'WAVES', count: 1, size_bytes: 1024 ** 2 },
      ],
      by_type: [
        { type: 'effect', count: 200 },
        { type: 'synth', count: 50 },
      ],
      by_bitness: { '64': 248, '32': 1, unknown: 1 },
      by_vendor: [{ name: 'FabFilter', count: 14, size_bytes: 500 * 1024 * 1024 }],
      by_category: [{ name: 'EQ', count: 22 }, { name: 'Reverb', count: 15 }],
      health: { missing_vendor: 2, missing_type: 0, without_categories: 5, missing_links: 249, inferred_vendor: 3, ambiguous_vendor: 1 },
      playground: { hostable: 230, with_image: 190, catalog: 250 },
      fl: { installed: true, detected: 200, fl_cloud: 10 },
      usage: { total: 80, week: 12, top: [{ name: 'Pro-Q 3', format: 'VST3', count: 30 }], top_week: [{ name: 'Pro-Q 3', format: 'VST3', week: 8 }] },
    };
    __STATE__.apiHandlers['/api/dashboard'] = async () => full;
    await sec.load(el);
    const titles = [];
    for (const kind of ['health', 'formats', 'categories', 'vendors', 'usage']) {
      el.querySelector('[data-dialog="' + kind + '"]').click();
      titles.push(el.querySelector('#mx-dialog-title').textContent);
      if (kind !== 'usage') el.querySelector('[data-dialog-close]').click();
    }
    // Refresh keeps open usage dialog open
    await sec.load(el);
    const keptOpen = el.querySelector('.mx-dialog').open && el.querySelector('#mx-dialog-title').textContent === 'Plugin usage';
    // Backdrop click closes
    const dlg = el.querySelector('.mx-dialog');
    dlg.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    const closedByBackdrop = !dlg.open;
    // Category and nav clicks
    el.querySelector('[data-category="EQ"]').click();
    el.querySelector('[data-nav="playground"]').click();
    // Unload & error retry path
    sec.unload();
    el.innerHTML = '';
    __STATE__.apiHandlers['/api/dashboard'] = async () => { throw new Error('offline'); };
    await sec.load(el);
    const hasRetry = !!el.querySelector('[data-retry]');
    return { emptyNever, emptyScanned, titles, keptOpen, closedByBackdrop, hasRetry, navCount: __STATE__.nav.length };
  `);
  assert.match(dashResult.emptyNever, /No plugins cataloged yet/);
  assert.match(dashResult.emptyScanned, /last scan found no plugins/);
  assert.deepEqual(dashResult.titles, ['Plugin health', 'Formats', 'Categories', 'Top vendors', 'Plugin usage']);
  assert.equal(dashResult.keptOpen, true);
  assert.equal(dashResult.closedByBackdrop, true);
  assert.equal(dashResult.hasRetry, true);
  assert.equal(dashResult.navCount, 2);

  // -----------------------------------------------------------------------
  // 2. Audio Settings (audio, midi, performance panes)
  // -----------------------------------------------------------------------
  const audResult = await ev(`
    const el = document.getElementById('audio-root');
    const sec = VEXT._sections['config-audio'];
    let audioDriver = 'wasapi';
    const savedPuts = [];
    __STATE__.apiHandlers['/api/settings/'] = async (url, opts) => {
      const key = decodeURIComponent(url.split('/').pop());
      const val = JSON.parse(opts.body).value;
      savedPuts.push([key, val]);
      __STATE__.settingsData[key] = val;
      if (key === 'audio_driver') audioDriver = val;
      return { ok: true };
    };
    __STATE__.apiHandlers['/api/audio/config'] = async (url) => {
      const drv = new URL(url, location.origin).searchParams.get('driver') || audioDriver;
      if (drv === 'asio') {
        return {
          driver: 'asio',
          drivers: [
            { id: 'wasapi', label: 'WASAPI', available: true },
            { id: 'asio', label: 'ASIO', available: true },
          ],
          outputs: [{ id: 'Focusrite, ASIO', name: 'Focusrite', hostapi: 'ASIO', api_default: true }],
          device: 'Focusrite, ASIO',
          device_rate: 44100,
          rates: { rates: [44100, 96000], native: [44100] },
          error: null,
        };
      }
      return {
        driver: 'wasapi',
        drivers: [
          { id: 'wasapi', label: 'WASAPI', available: true },
          { id: 'asio', label: 'ASIO', available: true },
        ],
        outputs: [{ id: 'Speakers, Windows WASAPI', name: 'Speakers', hostapi: 'Windows WASAPI', api_default: true }],
        device: 'Speakers, Windows WASAPI',
        device_rate: 48000,
        rates: { rates: [44100, 48000, 96000], native: [48000] },
        error: null,
      };
    };
    __STATE__.apiHandlers['/api/playground/decoding'] = async () => ({
      ok: true, engine: 'PyAV', ffmpeg: '7.0', pyav: '13.0', formats: 'WAV, MP3, FLAC',
    });
    __STATE__.apiHandlers['/api/audio/test'] = async () => ({
      ok: true, via: 'plugin',
      audio: { driver: 'wasapi', device_name: 'Speakers', rate: 48000, block: 512, latency_ms: 12.5, safe: true, xruns: 1 },
      notes: ['Rate matched'],
    });
    __STATE__.apiHandlers['/api/audio/panel'] = async () => ({
      ok: true, buffer_size: 260, rates: { rates: [44100, 96000], native: [44100] },
    });
    __STATE__.apiHandlers['/api/midi/loopback'] = async () => ({ state: 'available' });
    __STATE__.apiHandlers['/api/midi/devices'] = async () => ({
      inputs: [
        { id: 'Keystation', name: 'Keystation' },
        { id: 'Keystation #2', name: 'Keystation' },
        { id: 'VEXT Control', name: 'VEXT Control' },
      ],
      outputs: [
        { id: 'LoopOut', name: 'LoopOut' },
        { id: 'VEXT', name: 'VEXT' },
      ],
      reserved_inputs: ['VEXT Control'],
      reserved_outputs: ['VEXT'],
      open: ['Keystation'],
      failed: [{ id: 'MissingPort', error: 'not connected' }],
    });

    // Audio pane with disconnected saved device
    __STATE__.settingsData.audio_output_device = 'OldDAC, Windows WASAPI';
    await sec.load(el, { part: 'audio' });
    const hasMissingNote = el.textContent.includes('saved device isn');
    const wasapiNoPluginBuffer = !el.querySelector('#aud-plugin-buffer');
    const wasapiBufferSlot = el.querySelector('.aud-buffer-slot')?.textContent || '';
    const wasapiBlock = !!el.querySelector('#aud-block');
    // Toggle safe mode + auto switch + run test
    const safe = el.querySelector('#aud-safe');
    safe.checked = true; safe.dispatchEvent(new Event('change', { bubbles: true }));
    await new Promise(r => setTimeout(r, 20));
    const autoSw = el.querySelector('[data-auto-key="audio_auto_normalize"]');
    autoSw.checked = true; autoSw.dispatchEvent(new Event('change', { bubbles: true }));
    await new Promise(r => setTimeout(r, 20));
    el.querySelector('[data-act="test"]').click();
    await new Promise(r => setTimeout(r, 30));
    const testText = el.querySelector('.aud-test-result').textContent;
    // Switch driver to ASIO -> clears output device, fits unsupported 48000 -> 44100, shows panel button
    const drvSel = el.querySelector('#aud-driver');
    drvSel.value = 'asio'; drvSel.dispatchEvent(new Event('change', { bubbles: true }));
    await new Promise(r => setTimeout(r, 50));
    // The buffer slot itself follows the driver change, without a full re-render.
    const asioImmediate = !!el.querySelector('#aud-asio-buffer[data-act="panel"]') && !el.querySelector('#aud-block');
    // Re-render to pick up ASIO's Buffer length button & click it
    await sec.load(el, { part: 'audio' });
    const asioPanelActs = el.querySelectorAll('[data-act="panel"]').length;
    el.querySelector('[data-act="panel"]').click();
    await new Promise(r => setTimeout(r, 30));
    await sec.load(el, { part: 'audio' });
    const panelText = el.querySelector('.aud-panel-note').textContent;
    const asioBufferText = el.querySelector('#aud-asio-buffer')?.textContent || '';
    const asioNoPluginBuffer = !el.querySelector('#aud-plugin-buffer');

    // Stale config.buffer_size (2048) must never shadow the ASIO panel's new value.
    const asioConfig = __STATE__.apiHandlers['/api/audio/config'];
    __STATE__.apiHandlers['/api/audio/config'] = async (url) => ({ ...(await asioConfig(url)), buffer_size: 2048 });
    // Refresh drops stale panel state and shows the driver's saved 2048.
    el.querySelector('[data-act="refresh"]').click();
    await new Promise(r => setTimeout(r, 60));
    const refreshedBufferText = el.querySelector('#aud-asio-buffer')?.textContent || '';
    // The panel now reports a non-block size (16): show and save it exactly.
    __STATE__.apiHandlers['/api/audio/panel'] = async () => ({
      ok: true, buffer_size: 16, rates: { rates: [44100], native: [44100] },
    });
    const putMark = savedPuts.length;
    el.querySelector('[data-act="panel"]').click();
    await new Promise(r => setTimeout(r, 60));
    const exactBufferText = el.querySelector('#aud-asio-buffer')?.textContent || '';
    const exactPuts = savedPuts.slice(putMark);
    __STATE__.apiHandlers['/api/audio/config'] = asioConfig;

    // MIDI pane
    __STATE__.settingsData.midi_inputs = '["OldKeys"]';
    await sec.load(el, { part: 'midi' });
    const midiText = el.textContent;
    const outSel = el.querySelector('#aud-midi-output');
    const reservedOutOpt = [...outSel.options].find(o => o.value === 'VEXT');
    const reservedOutDisabled = !!reservedOutOpt?.disabled;
    const reservedOutLabel = reservedOutOpt?.textContent || '';
    outSel.value = 'LoopOut'; outSel.dispatchEvent(new Event('change', { bubbles: true }));
    await new Promise(r => setTimeout(r, 20));
    const savedOutValue = el.querySelector('#aud-midi-output').value;
    // Verify revert on error when changing midi_output fails
    const prevSettingsHandler = __STATE__.apiHandlers['/api/settings/'];
    __STATE__.apiHandlers['/api/settings/'] = async (url, opts) => {
      if (url === '/api/settings/midi_output') throw new Error('port busy');
      return prevSettingsHandler ? prevSettingsHandler(url, opts) : { ok: true };
    };
    const outSel2 = el.querySelector('#aud-midi-output');
    outSel2.value = ''; outSel2.dispatchEvent(new Event('change', { bubbles: true }));
    await new Promise(r => setTimeout(r, 20));
    const revertedOutValue = el.querySelector('#aud-midi-output').value;
    __STATE__.apiHandlers['/api/settings/'] = prevSettingsHandler;
    const allBox = el.querySelector('[data-midi="all"]');
    allBox.checked = true; allBox.dispatchEvent(new Event('change', { bubbles: true }));
    await new Promise(r => setTimeout(r, 20));
    const bend = el.querySelector('#aud-bend');
    bend.checked = true; bend.dispatchEvent(new Event('change', { bubbles: true }));
    await new Promise(r => setTimeout(r, 20));
    el.querySelector('[data-act="refresh-midi"]').click();
    await new Promise(r => setTimeout(r, 20));

    // Performance pane
    await sec.load(el, { part: 'performance' });
    const memSel = el.querySelector('#aud-memory');
    memSel.value = '4'; memSel.dispatchEvent(new Event('change', { bubbles: true }));
    await new Promise(r => setTimeout(r, 20));
    sec.unload();
    return { hasMissingNote, testText, panelText, midiText, savedPuts, reservedOutDisabled, reservedOutLabel, savedOutValue, revertedOutValue,
      wasapiNoPluginBuffer, wasapiBufferSlot, wasapiBlock, asioImmediate, asioPanelActs, asioBufferText, asioNoPluginBuffer,
      refreshedBufferText, exactBufferText, exactPuts };
  `);
  assert.equal(audResult.hasMissingNote, true);
  assert.match(audResult.testText, /1 dropout/);
  assert.match(audResult.panelText, /260 samples/);
  assert.equal(audResult.wasapiNoPluginBuffer, true, 'the retired Plugin buffer control is gone');
  assert.equal(audResult.wasapiBlock, true, 'non-ASIO drivers still choose their own Buffer length');
  assert.match(audResult.wasapiBufferSlot, /Buffer length/);
  assert.equal(audResult.asioImmediate, true, 'switching to ASIO swaps the buffer control in place');
  assert.equal(audResult.asioPanelActs, 1, 'ASIO has a single buffer/panel button');
  assert.match(audResult.asioBufferText, /260 samples/);
  assert.match(audResult.asioBufferText, /Show ASIO panel/);
  assert.equal(audResult.asioNoPluginBuffer, true);
  assert.match(audResult.refreshedBufferText, /2,048 samples/, 'Refresh shows the driver buffer config value');
  assert.match(audResult.exactBufferText, /16 samples/, 'ASIO panel keeps the exact driver buffer size');
  assert.equal(audResult.exactBufferText.includes('2,048'), false, 'Stale config.buffer_size must not shadow the panel value');
  assert.equal(audResult.exactBufferText.includes('64 samples'), false, '16 samples must not be clamped to a VEXT block');
  assert.ok(audResult.exactPuts.some(([k, v]) => k === 'audio_block_size' && v === '16'), 'ASIO panel saves the exact driver size');
  assert.match(audResult.midiText, /Reserved for MIDI commands/);
  assert.match(audResult.midiText, /Where plugins' MIDI output/);
  assert.equal(audResult.reservedOutDisabled, true);
  assert.match(audResult.reservedOutLabel, /used by FL Studio control/);
  assert.equal(audResult.savedOutValue, 'LoopOut');
  assert.equal(audResult.revertedOutValue, 'LoopOut');
  assert.ok(audResult.savedPuts.some(([k, v]) => k === 'audio_block_size' && v === '260'));
  assert.ok(audResult.savedPuts.some(([k, v]) => k === 'audio_sample_rate' && v === '44100'));
  assert.ok(audResult.savedPuts.some(([k, v]) => k === 'midi_inputs' && v === '*'));
  assert.ok(audResult.savedPuts.some(([k, v]) => k === 'midi_output' && v === 'LoopOut'));
  assert.ok(audResult.savedPuts.some(([k, v]) => k === 'plugin_memory_limit_gb' && v === '4'));

  // -----------------------------------------------------------------------
  // 3. Config Storage
  // -----------------------------------------------------------------------
  const storResult = await ev(`
    const el = document.getElementById('storage-root');
    const storageData = {
      total: 3072,
      items: [
        { key: 'web_cache', kind: 'cache', label: 'Web cache', detail: 'Browser files', location: 'C:\\\\cache', size: 2048, files: 12 },
        { key: 'empty_cache', kind: 'cache', label: 'Empty', detail: 'Nothing', location: '', size: 0, files: 0 },
        { key: 'fl_backup', kind: 'backup', label: 'FL backup', detail: 'DB backup', location: 'C:\\\\backup', size: 1024, files: 1 },
      ],
    };
    __STATE__.apiHandlers['/api/storage'] = async (url, opts) => {
      if (url === '/api/storage/clear') {
        return { freed: 2048, results: [{ key: 'web_cache', left: 1 }], now: { total: 1024, items: storageData.items.slice(1) } };
      }
      return storageData;
    };
    VEXT.configStorage.load(el);
    await new Promise(r => setTimeout(r, 30));
    // Open folder button
    el.querySelector('[data-open]').click();
    // Select all cache & tick backup
    el.querySelector('[data-act="pick-cache"]').click();
    const bkCheck = el.querySelector('input[data-pick="fl_backup"]');
    bkCheck.checked = true; bkCheck.dispatchEvent(new Event('change', { bubbles: true }));
    // Clear selected with confirm
    __STATE__.confirmAnswer = true;
    el.querySelector('[data-act="clear-picked"]').click();
    await new Promise(r => setTimeout(r, 30));
    // Refresh button
    el.querySelector('[data-act="refresh"]').click();
    await new Promise(r => setTimeout(r, 30));
    return {
      revealed: __STATE__.revealed,
      confirmMsg: __STATE__.confirmMessages.at(-1),
      toast: __STATE__.toasts.find(t => t.msg.includes('Freed'))?.msg,
    };
  `);
  assert.deepEqual(storResult.revealed, ['C:\\cache']);
  assert.match(storResult.confirmMsg, /backups are deleted for good/);
  assert.match(storResult.toast, /1 file is in use/);

  // -----------------------------------------------------------------------
  // 4. Database Metadata
  // -----------------------------------------------------------------------
  const dbmResult = await ev(`
    const el = document.getElementById('dbmeta-root');
    const items = [
      { id: 'p:1', kind: 'plugin', name: 'Alpha EQ', vendor: 'Acme', format: 'VST3', path: 'C:\\\\VST3\\\\Alpha.vst3', status: 'installed', orphan: false, fields: ['Links', 'Desc'], date: '2026-11-10T00:00:00Z' },
      { id: 'p:2', kind: 'plugin', name: 'Old Synth', vendor: 'Beta', format: 'CLAP', path: 'C:\\\\CLAP\\\\Old.clap', status: 'no_plugin', orphan: true, fields: ['Manual'], date: '2026-11-01T00:00:00Z' },
      { id: 'img:3', kind: 'picture', name: 'Orphan Pic', vendor: null, format: null, path: '', status: 'image_only', orphan: true, fields: ['Picture'], bytes: 4096, date: null },
    ];
    __STATE__.apiHandlers['/api/metadata'] = async (url) => {
      if (url === '/api/metadata/clear') return { now: { items: [items[0]], counts: {} } };
      return { items, counts: {} };
    };
    VEXT.dbMetadata.load(el);
    await new Promise(r => setTimeout(r, 30));
    // Search & filter & sort
    const search = el.querySelector('[data-role="search"]');
    search.value = 'synth'; search.dispatchEvent(new Event('input', { bubbles: true }));
    const searchCount = el.querySelectorAll('tbody tr').length;
    search.value = ''; search.dispatchEvent(new Event('input', { bubbles: true }));
    const statusSel = el.querySelector('[data-role="status"]');
    statusSel.value = 'orphan'; statusSel.dispatchEvent(new Event('change', { bubbles: true }));
    const orphanCount = el.querySelectorAll('tbody tr').length;
    statusSel.value = ''; statusSel.dispatchEvent(new Event('change', { bubbles: true }));
    const sortSel = el.querySelector('[data-role="sort-key"]');
    for (const key of ['vendor', 'status', 'date', 'name']) {
      sortSel.value = key; sortSel.dispatchEvent(new Event('change', { bubbles: true }));
    }
    el.querySelector('[data-role="sort-dir"]').click();
    // Pick one (indeterminate), then pick all, then clear selected
    const firstPick = el.querySelector('input[data-pick="p:1"]');
    firstPick.checked = true; firstPick.dispatchEvent(new Event('change', { bubbles: true }));
    const indet = el.querySelector('input[data-role="all"]').indeterminate;
    const all = el.querySelector('input[data-role="all"]');
    all.checked = true; all.dispatchEvent(new Event('change', { bubbles: true }));
    el.querySelector('[data-act="clear-selected"]').click();
    await new Promise(r => setTimeout(r, 30));
    return { searchCount, orphanCount, indet, confirmMsg: __STATE__.confirmMessages.at(-1), rowsAfter: el.querySelectorAll('tbody tr').length };
  `);
  assert.equal(dbmResult.searchCount, 1);
  assert.equal(dbmResult.orphanCount, 2);
  assert.equal(dbmResult.indet, true);
  assert.match(dbmResult.confirmMsg, /1 of these belongs to an installed plugin/);
  assert.equal(dbmResult.rowsAfter, 1);

  // -----------------------------------------------------------------------
  // 5. Toolbar Metrics (hover, pin, filtered MIDI event, Escape, seq reset, empty nav)
  // -----------------------------------------------------------------------
  const tbResult = await ev(`
    const midiBtn = document.getElementById('tb-midi');
    const pop = document.getElementById('tb-midi-pop');
    const wrap = midiBtn.parentElement;
    // Queue a newer filtered MIDI message and let pollMidi pick it up
    __STATE__.apiHandlers['/api/midi/activity'] = async () => ({
      seq: 2, selected: ['Keystation'], owner: 'plugin', open: ['Keystation'], failed: [{ id: 'Pad', error: 'busy' }],
      events: [{ seq: 2, text: 'CC 64 (Sustain) = 127 · ch 2', device: 'Keystation', bytes: [0xB1, 64, 127], flags: ['filtered'] }],
    });
    await new Promise(r => setTimeout(r, 350));
    wrap.dispatchEvent(new MouseEvent('mouseenter'));
    const hoveredHtml = pop.innerHTML;
    midiBtn.click(); // pin
    const pinned = !pop.hidden;
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    const closedOnEsc = pop.hidden;
    // Reset seq (< previous) & none selected -> click navigates to config midi
    __STATE__.apiHandlers['/api/midi/activity'] = async () => ({
      seq: 0, selected: [], owner: null, open: [], failed: [], events: [],
    });
    await new Promise(r => setTimeout(r, 350));
    midiBtn.click();
    return {
      memText: document.querySelector('#tb-mem .tb-value').textContent,
      hoveredHtml,
      pinned,
      closedOnEsc,
      lastNav: __STATE__.nav.at(-1),
    };
  `);
  assert.equal(tbResult.memText, '512 MB');
  assert.match(tbResult.hoveredHtml, /other channel/);
  assert.match(tbResult.hoveredHtml, /B1 40 7F/);
  assert.equal(tbResult.pinned, true);
  assert.equal(tbResult.closedOnEsc, true);
  assert.deepEqual(tbResult.lastNav, { sec: 'config', params: { pane: 'midi' } });

  // -----------------------------------------------------------------------
  // 6. Analyzer Knob (drag, wheel, keyboard, inline edit, Alt+dblclick reset, disabled)
  // -----------------------------------------------------------------------
  const knobResult = await ev(`
    const host = document.getElementById('knob-root');
    const seen = [];
    const k = VEXT.AnalyzerKnob.create({
      values: [-12, -6, 0, 6, 12],
      value: 0,
      reset: 0,
      bipolar: true,
      label: 'Gain',
      format: VEXT.AnalyzerKnob.fmtDb,
      onChange: v => seen.push(v),
    });
    host.appendChild(k.el);
    // Wheel up/down
    k.el.dispatchEvent(new WheelEvent('wheel', { deltaY: -10, cancelable: true }));
    k.el.dispatchEvent(new WheelEvent('wheel', { deltaY: 10, cancelable: true }));
    // Keyboard navigation
    for (const key of ['ArrowUp', 'PageUp', 'Home', 'End', 'ArrowDown']) {
      k.el.dispatchEvent(new KeyboardEvent('keydown', { key, cancelable: true }));
    }
    // Pointer drag
    k.el.dispatchEvent(new PointerEvent('pointerdown', { button: 0, pointerId: 1, clientY: 100 }));
    k.el.dispatchEvent(new PointerEvent('pointermove', { pointerId: 1, clientY: 88 }));
    k.el.dispatchEvent(new PointerEvent('pointerup', { pointerId: 1 }));
    // Inline edit via dblclick + Enter
    k.el.dispatchEvent(new MouseEvent('dblclick', { cancelable: true }));
    let inp = k.el.querySelector('input.ak-edit');
    inp.value = '−3.5';
    inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    const typedVal = k.el.getAttribute('aria-valuenow');
    // Inline edit Escape
    k.el.dispatchEvent(new MouseEvent('dblclick', { cancelable: true }));
    inp = k.el.querySelector('input.ak-edit');
    inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    // Alt + dblclick resets to 0
    k.el.dispatchEvent(new MouseEvent('dblclick', { altKey: true, cancelable: true }));
    const resetVal = k.el.getAttribute('aria-valuenow');
    // set, setDisabled, destroy, plus formatters
    k.set(6);
    k.setDisabled(true);
    k.setDisabled(false);
    k.destroy();
    return {
      seenCount: seen.length,
      typedVal,
      resetVal,
      fmtFreq: [VEXT.AnalyzerKnob.fmtFreq(1250), VEXT.AnalyzerKnob.fmtFreq(63.5)],
      parseText: [VEXT.AnalyzerKnob.parseText('1,5 kHz'), VEXT.AnalyzerKnob.parseText('−6'), Number.isNaN(VEXT.AnalyzerKnob.parseText('abc'))],
    };
  `);
  assert.ok(knobResult.seenCount >= 5);
  assert.equal(knobResult.typedVal, '-3.5');
  assert.equal(knobResult.resetVal, '0');
  assert.deepEqual(knobResult.fmtFreq, ['1.25k', '63.5']);
  assert.deepEqual(knobResult.parseText, [1500, -6, true]);

  // -----------------------------------------------------------------------
  // 7. Analyzer Timeline (empty, file peaks, seek, drag-select, loop, browser feed)
  // -----------------------------------------------------------------------
  const tlResult = await ev(`
    const host = document.getElementById('timeline-root');
    __STATE__.timelineState = { has: false, kind: 'file', duration: 0 };
    const tl = VEXT.AnalyzerTimeline.create(host);
    await new Promise(r => setTimeout(r, 40));
    const emptyMsg = host.querySelector('.an-tl-msg').textContent;

    // File mode with peaks fetch
    __STATE__.timelineState = {
      has: true, kind: 'file', title: 'Kick.wav', duration: 120, position: 30,
      loop: 'off', sel: { a: 10, b: 40 }, buffering: false, playing: true,
      track: { version: 1, frames: 480000 },
    };
    await new Promise(r => setTimeout(r, 80));
    const track = host.querySelector('.an-tl-track');
    track.setPointerCapture = () => {};
    const rect = track.getBoundingClientRect();
    // Click -> seek
    track.dispatchEvent(new PointerEvent('pointerdown', { button: 0, pointerId: 1, clientX: rect.left + 80 }));
    track.dispatchEvent(new PointerEvent('pointerup', { pointerId: 1, clientX: rect.left + 80 }));
    // Drag -> select
    track.dispatchEvent(new PointerEvent('pointerdown', { button: 0, pointerId: 2, clientX: rect.left + 40 }));
    track.dispatchEvent(new PointerEvent('pointermove', { pointerId: 2, clientX: rect.left + 160 }));
    track.dispatchEvent(new PointerEvent('pointerup', { pointerId: 2, clientX: rect.left + 160 }));
    // Loop button
    host.querySelector('[data-loop="all"]').click();

    // Browser mode + feed + recolor + destroy
    __STATE__.timelineState = {
      has: true, kind: 'browser', title: 'YouTube Demo', duration: 3700, position: 120,
      loop: 'all', sel: null, buffering: true, playing: true,
    };
    await new Promise(r => setTimeout(r, 50));
    tl.feed({ after: new Float32Array([0.2, -0.8, 0.5, 0.1]) });
    tl.recolor();
    await new Promise(r => setTimeout(r, 150));
    const durText = host.querySelector('.an-tl-dur').textContent;
    tl.destroy();
    return { emptyMsg, durText, actions: __STATE__.pgActions };
  `);
  assert.match(tlResult.emptyMsg, /Open an audio file/);
  assert.equal(tlResult.durText, '1:01:40');
  assert.equal(tlResult.actions[0][0], 'seek');
  assert.equal(tlResult.actions[1][0], 'select');
  assert.deepEqual(tlResult.actions[2], ['loop', 'all']);

  // -----------------------------------------------------------------------
  // 8. FX, FX-Scan3D, and Scan-Wall
  // -----------------------------------------------------------------------
  const fxResult = await ev(`
    const changes = [];
    const off = VEXT.fx.onChange(d => changes.push(d));
    // Switch to off, then back to on
    await VEXT.fx.setMode('off');
    await VEXT.fx.setMode('on');
    // Mount scan3d + scan-wall by switching to scan section
    __STATE__.section = 'scan';
    document.dispatchEvent(new Event('vext:sectionchange'));
    await new Promise(r => setTimeout(r, 180));
    document.dispatchEvent(new CustomEvent('vext:scan', { detail: { phase: 'start', at: Date.now(), expectedMs: 1000 } }));
    await new Promise(r => setTimeout(r, 80));
    document.dispatchEvent(new CustomEvent('vext:scan', { detail: { phase: 'end', ok: true, found: 12, flagged: 0 } }));
    const stats = VEXT.fx.stats();
    // Exercise motion helpers (flip, mark, enter, countUp, pulse, flash, leave, dismiss, swap)
    const list = document.getElementById('fx-list');
    list.innerHTML = '<div data-fx-key="a" style="height:20px">A</div><div data-fx-key="b" style="height:20px">B</div>';
    VEXT.fx.mark('b');
    VEXT.fx.flip(list, () => {
      list.innerHTML = '<div data-fx-key="b" style="height:20px">B</div><div data-fx-key="c" style="height:20px">C</div>';
    });
    VEXT.fx.enter(list, { stagger: 5 });
    const numEl = document.createElement('span');
    document.body.appendChild(numEl);
    VEXT.fx.countUp(numEl, 42, { duration: 20 });
    VEXT.fx.pulse(numEl);
    VEXT.fx.flash(numEl);
    await VEXT.fx.swap(() => { numEl.dataset.swapped = '1'; }, { morph: list });
    const modalRoot = document.getElementById('modal-root');
    const bd = document.createElement('div');
    bd.className = 'modal-backdrop';
    bd.id = 'tmp-modal';
    modalRoot.appendChild(bd);
    await new Promise(r => setTimeout(r, 20));
    bd.remove();
    await new Promise(r => setTimeout(r, 30));
    VEXT.fx.dismiss(numEl);
    // Unmount scan3d + scan-wall
    __STATE__.section = 'dashboard';
    document.dispatchEvent(new Event('vext:sectionchange'));
    off();
    return { changesCount: changes.length, hasScan3d: !!stats.scan3d };
  `);
  assert.ok(fxResult.changesCount >= 2);
  assert.equal(fxResult.hasScan3d, true);

  // -----------------------------------------------------------------------
  // 9. Analyzer Stereo (Correlation & Imager), Waveform, and Signal Scope
  // -----------------------------------------------------------------------
  const viewsResult = await ev(`
    const paneEl = document.getElementById('an-pane');
    const canvas = document.getElementById('an-canvas');
    let vp = { x0: 0, x1: 1, y0: 0, y1: 1 };
    let clockTime = 0.0;
    const ctx = {
      signals: () => ['before', 'after'],
      params: () => ({ avgTime: 0.2, history: 5 }),
      dpr: () => 1,
      color: (s) => (s === 'before' ? '#4C8DFF' : '#FF5C5C'),
      theme: () => ({ grid: 'rgba(128,128,128,0.3)', text: '#222' }),
      viewport: () => vp,
      setViewport: (next) => { vp = { ...vp, ...next }; },
      clock: () => ({ playing: true, time: clockTime }),
    };
    const stereoA = new Float32Array(2048 * 2);
    const stereoB = new Float32Array(2048 * 2);
    for (let i = 0; i < 2048; i++) {
      const s = Math.sin((2 * Math.PI * 440 * i) / 48000);
      stereoA[2 * i] = s;
      stereoA[2 * i + 1] = s * 0.8;
      stereoB[2 * i] = s * 0.6;
      stereoB[2 * i + 1] = -s * 0.6;
    }

    // Correlation view
    const corrDef = VEXT.AnalyzerViews.get('correlation');
    const corrView = corrDef.create({ el: paneEl, canvas }, ctx);
    clockTime = 0.05;
    corrView.feed('before', stereoA, 2048, 48000, { time: 0.05 });
    corrView.feed('after', stereoB, 2048, 48000, { time: 0.05 });
    clockTime = 0.12;
    corrView.feed('before', stereoA, 2048, 48000, { time: 0.12 });
    corrView.feed('after', stereoB, 2048, 48000, { replay: true });
    corrView.draw();
    const corrHover = corrView.hover(240, 120);
    const corrSnap = corrView.snapshot(['before', 'after'], 320, 180);
    corrView.reset(false);
    corrView.reset(true);
    corrView.destroy();

    // Imager view
    const imgDef = VEXT.AnalyzerViews.get('imager');
    const imgView = imgDef.create({ el: paneEl, canvas }, ctx);
    imgView.feed('before', stereoA, 2048, 48000);
    imgView.feed('after', stereoB, 2048, 48000);
    imgView.draw();
    vp = { x0: 0.1, x1: 0.9, y0: 0.1, y1: 0.9 };
    imgView.draw();
    const imgSnap = imgView.snapshot(['before', 'after'], 320, 180);
    imgView.reset(true);
    imgView.destroy();

    // Waveform view (continuous + paged + mid/side + zoom)
    vp = { x0: 0, x1: 1, y0: 0, y1: 1 };
    const wfDef = VEXT.AnalyzerViews.get('waveform');
    const wfView = wfDef.create({ el: paneEl, canvas }, ctx);
    wfView.feed('before', stereoA, 2048, 48000, { time: 0.1 });
    wfView.feed('after', stereoB, 2048, 48000, { time: 0.1 });
    wfView.draw();
    // Switch mode/trigger/continuous via controls in paneEl
    for (const sel of paneEl.querySelectorAll('select')) {
      if (sel.options.length > 1) {
        sel.selectedIndex = 1;
        sel.dispatchEvent(new Event('change', { bubbles: true }));
      }
    }
    const contBox = paneEl.querySelector('input[type="checkbox"]');
    if (contBox) {
      contBox.checked = !contBox.checked;
      contBox.dispatchEvent(new Event('change', { bubbles: true }));
    }
    wfView.feed('before', stereoA, 2048, 48000, { time: 0.3 });
    vp = { x0: 0.1, x1: 0.6, y0: 0, y1: 1 };
    wfView.draw();
    const wfSnap = wfView.snapshot(['before', 'after'], 320, 180);
    wfView.reset(true);
    wfView.destroy();

    // Signal Scope (signal preview + live bus + L/R & X-Y + freeze + span)
    let busSub = null;
    VEXT.audioBus = {
      subscribe(fn) { busSub = fn; },
      unsubscribe(fn) { if (busSub === fn) busSub = null; },
    };
    const scopeHost = document.getElementById('scope-root');
    const scope = VEXT.SignalScope.create(scopeHost);
    const prevL = Array.from({ length: 1024 }, (_, i) => Math.sin((2 * Math.PI * 1000 * i) / 48000));
    const prevR = Array.from({ length: 1024 }, (_, i) => Math.cos((2 * Math.PI * 1000 * i) / 48000));
    scope.setPreview({ rate: 48000, l: prevL, r: prevR });
    scope.show(true);
    await new Promise(r => setTimeout(r, 40));
    // Switch to X-Y
    scopeHost.querySelector('[data-seg="view"] [data-val="xy"]').click();
    await new Promise(r => setTimeout(r, 40));
    // Switch to Live mode and feed audioBus frames (both L/R and X-Y)
    scopeHost.querySelector('[data-seg="mode"] [data-val="live"]').click();
    if (busSub) busSub({ rate: 48000, n: 2048, before: stereoA, after: stereoB, quiet: false, run: 'live:1' });
    await new Promise(r => setTimeout(r, 40));
    scopeHost.querySelector('[data-seg="view"] [data-val="lr"]').click();
    await new Promise(r => setTimeout(r, 40));
    // Span select & freeze toggle
    const spanSel = scopeHost.querySelector('select');
    if (spanSel) { spanSel.value = '20'; spanSel.dispatchEvent(new Event('change', { bubbles: true })); }
    const freezeBtn = scopeHost.querySelector('[data-act="freeze"]');
    if (freezeBtn) { freezeBtn.click(); freezeBtn.click(); }
    scope.show(false);
    scope.destroy();

    const math = VEXT.AnalyzerStereo._math;
    return {
      corrSnapW: corrSnap.width,
      imgSnapW: imgSnap.width,
      wfSnapW: wfSnap.width,
      hasHover: corrHover === null || typeof corrHover === 'object',
      balanceMono: math.balanceText({ ll: 1, rr: 1, lr: 1, w: 1 }),
      widthMono: math.fmtWidth(0),
      widthAnti: math.fmtWidth(200),
    };
  `);
  assert.equal(viewsResult.corrSnapW, 320);
  assert.equal(viewsResult.imgSnapW, 320);
  assert.equal(viewsResult.wfSnapW, 320);
  assert.equal(viewsResult.hasHover, true);

  // -----------------------------------------------------------------------
  // 10. Playground WaveView (peaks + samples, zoom, scroll, selection, snapshot)
  // -----------------------------------------------------------------------
  const waveResult = await ev(`
    const host = document.getElementById('wave-root');
    const seeks = [], selects = [];
    const wv = VEXT.WaveView.create(host, {
      onSeek: (t) => seeks.push(t),
      onSelect: (s) => selects.push(s),
    });
    wv.setSource({ version: 1, frames: 480000, rate: 48000, channels: 2, duration: 10 });
    wv.setRecording({ version: 2, frames: 480000, rate: 48000, channels: 2, duration: 10 });
    wv.head('source').label.textContent = 'Source';
    wv.head('source').info.textContent = '48 kHz';
    wv.head('recording').label.textContent = 'Recording';
    wv.message('recording', 'Ready');
    await new Promise(r => setTimeout(r, 80));
    // Selection, loop, playhead follow, zoom, scroll
    wv.setSelection({ a: 1, b: 4 });
    const gotSel = wv.getSelection();
    wv.setLoop(true);
    wv.zoomAtTime(2, 0.25);
    wv.setPlayhead(8, true);
    wv.scrollBy(0.5);
    wv.zoom(0.5);
    wv.redraw();
    await new Promise(r => setTimeout(r, 60));
    // Pointer click (seek), drag (select), dblclick (select all), wheel zoom & Shift+wheel scroll, keys
    const body = host.querySelector('.pg-wv-body');
    body.setPointerCapture = () => {};
    const br = body.getBoundingClientRect();
    body.dispatchEvent(new PointerEvent('pointerdown', { button: 0, pointerId: 1, clientX: br.left + 80, bubbles: true }));
    body.dispatchEvent(new PointerEvent('pointerup', { pointerId: 1, clientX: br.left + 80, bubbles: true }));
    body.dispatchEvent(new PointerEvent('pointerdown', { button: 0, pointerId: 2, clientX: br.left + 40, bubbles: true }));
    body.dispatchEvent(new PointerEvent('pointermove', { pointerId: 2, clientX: br.left + 160, bubbles: true }));
    body.dispatchEvent(new PointerEvent('pointerup', { pointerId: 2, clientX: br.left + 160, bubbles: true }));
    body.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
    body.dispatchEvent(new WheelEvent('wheel', { deltaY: -100, clientX: br.left + 100, bubbles: true, cancelable: true }));
    body.dispatchEvent(new WheelEvent('wheel', { deltaY: 50, shiftKey: true, clientX: br.left + 100, bubbles: true, cancelable: true }));
    for (const key of ['ArrowRight', 'ArrowLeft', '+', '-', 'Home', 'End', 'Escape']) {
      wv.el.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true }));
    }
    const snapBlob = await wv.snapshot('both');
    const viewInfo = wv.view();
    const fmt = [
      VEXT.WaveView.fmtRuler(65.25, 0.1),
      VEXT.WaveView.fmtRuler(-1.5, 0.01),
      VEXT.WaveView.fmtRuler(0.005, 0.001),
      VEXT.WaveView.fmtRuler(0.0005, 0.0001),
    ];
    wv.destroy();
    return {
      gotSel,
      seeks: seeks.length,
      selects: selects.length,
      blobSize: snapBlob.size,
      duration: viewInfo.duration,
      fmt,
    };
  `);
  assert.deepEqual(waveResult.gotSel, { a: 1, b: 4 });
  assert.ok(waveResult.seeks >= 1);
  assert.ok(waveResult.selects >= 2);
  assert.ok(waveResult.blobSize > 0);
  assert.equal(waveResult.duration, 10);

  assert.equal(errors.length, 0, `Uncaught page errors: ${JSON.stringify(errors)}`);
  // Signal designer: exercise the real controls and its public live/WAV lifecycle.
  const designer = await ev(`
    const box = document.createElement('div');
    document.body.append(box);
    sessionStorage.setItem('pa-pg-signal', JSON.stringify({
      oscillators: [{ wave: 'wavetable', freq: 440 }],
    }));
    const actions = [], updates = [], renders = [];
    let playing = false, notify, rejectRender = false;
    const engine = {
      update(p) { updates.push(p); },
      show(on) { actions.push(['show', on]); },
      start(p) { playing = true; updates.push(p); actions.push(['start']); return Promise.resolve(); },
      stop() { playing = false; actions.push(['stop']); return Promise.resolve(); },
      toggle(p) { playing = !playing; updates.push(p); actions.push(['toggle']); },
      playing() { return playing; }, snapshot() { return { on: playing }; },
      destroy() { actions.push(['destroy']); },
    };
    VEXT.SignalPlayer = { create(host, onState) { notify = onState; return engine; } };
    const host = {
      live() {}, liveStatus() {}, recording: () => false, fileRecording: () => false,
      fileName: () => '', fileIsSignal: () => true, hasRecording: () => false,
      loopMode: () => 'off',
      setLoop(mode) { actions.push(['loop', mode]); },
      liveChanged(state) { actions.push(['state', !!state.on]); },
      async render(p) {
        renders.push(p);
        if (rejectRender) throw new Error('synthetic render failure');
        return { info: { peak_db: -1, rms_db: -8, crest_db: 7, seconds: p.seconds,
          rate: p.rate, clipped: true, note: 'fixture', summary: 'render details' } };
      },
    };
    const api = VEXT.PlaygroundSignal.create(box, host);
    const initial = updates[0];
    api.show(true);
    await api.start();
    const active = api.isPlaying() && api.state().on;
    api.reroute();
    notify({ wanted: true, on: true, rate: 48000, peak_db: -1, rms_db: -8,
      latency_ms: 4, xruns: 2, clipped: true, through: 'Fixture', note: 'live' });
    const liveText = box.querySelector('.pgs-info').textContent;
    box.querySelector('.pgs-live-play').click();
    notify({ error: 'device lost' });
    const errorText = box.querySelector('.pgs-info').textContent;
    notify({ on: false });
    const length = box.querySelector('select[aria-label="Length"]');
    length.value = '2'; length.dispatchEvent(new Event('change'));
    const changedSeconds = updates.at(-1).seconds;
    length.dispatchEvent(new MouseEvent('dblclick', { altKey: true, bubbles: true }));
    const resetSeconds = updates.at(-1).seconds;
    // Graphic choices support keyboard navigation and update the persisted patch.
    const waves = box.querySelector('[aria-label="Waveform"]')
      || box.querySelector('.pgs-wave-choices');
    waves.dispatchEvent(new KeyboardEvent('keydown', { key: 'End', bubbles: true }));
    const chosenWave = updates.at(-1).osc.wave;
    for (const tab of box.querySelectorAll('.pgs-tab')) tab.click();
    const source = sessionStorage.getItem('pa-pg-signal-src');
    box.querySelector('.pgs-presets').click();
    const presetItems = [...box.querySelectorAll('.pgs-menu-item')];
    for (const item of presetItems) item.click();
    const silence = updates.at(-1).osc.on === false;
    box.querySelector('.pgs-menu-item').click();
    box.querySelector('.pgs-render').click();
    await new Promise(r => setTimeout(r, 30));
    const resultText = box.querySelector('.pgs-info').textContent;
    rejectRender = true;
    box.querySelector('.pgs-render').click();
    await new Promise(r => setTimeout(r, 30));
    const failureText = box.querySelector('.pgs-info').textContent;
    await api.stop();
    api.show(false);
    api.destroy();
    return { initial, active, liveText, errorText, changedSeconds, resetSeconds,
      chosenWave, source, silence, resultText, failureText, actions, renders,
      empty: box.textContent === '' };
  `);
  assert.equal(designer.initial.osc.wave, 'sine', 'legacy wavetable migrates to sine');
  assert.equal(designer.initial.osc.freq, 440);
  assert.equal(designer.active, true);
  assert.match(designer.liveText, /Through Fixture.*2 dropouts.*clipped/);
  assert.equal(designer.errorText, 'device lost');
  assert.equal(designer.changedSeconds, 2);
  assert.equal(designer.resetSeconds, 10);
  assert.equal(designer.chosenWave, 'pulse');
  assert.equal(designer.source, 'impulse');
  assert.equal(designer.silence, true);
  assert.match(designer.resultText, /Peak.*clipped.*fixture/);
  assert.match(designer.failureText, /synthetic render failure/);
  assert.equal(designer.renders.length, 2);
  assert.equal(designer.actions.filter(a => a[0] === 'loop').length, 1);
  assert.equal(designer.empty, true);

  await collectCoverage(send, root, 'frontend-modules-ui');
  console.log('PASS test_frontend_modules_ui.mjs');
} finally {
  if (ws) ws.close();
  browser.kill();
  server.close();
}
