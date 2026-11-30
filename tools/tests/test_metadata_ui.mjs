// Real Chromium + production page/routes with isolated fixture data and fake AI/capture workers.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import net from 'node:net';
import os from 'node:os';
import { fileURLToPath } from 'node:url';
import { startCoverage, collectCoverage } from '../sonarqube/js_coverage_client.mjs';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const chrome = process.env.VEXT_TEST_CHROME || path.join(process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData/Local'), 'ms-playwright/chromium_headless_shell-1252/chrome-headless-shell-win64/chrome-headless-shell.exe');
const python = path.join(root, '.venv-native/Scripts/python.exe');
const sleep = ms => new Promise(r => setTimeout(r, ms));
async function freePort() { const s = net.createServer(); await new Promise(r => s.listen(0, '127.0.0.1', r)); const p = s.address().port; await new Promise(r => s.close(r)); return p; }
const port = await freePort(), debug = await freePort(), processes = [];
const artifacts = path.join(root, '.scratch/metadata-ui'); fs.mkdirSync(artifacts, { recursive: true });
let serverLog = '', ws;
try {
  const server = spawn(python, ['tools/tests/metadata_ui_server.py', String(port)], { cwd: root, windowsHide: true }); processes.push(server);
  server.stdout.on('data', x => { serverLog += x; }); server.stderr.on('data', x => { serverLog += x; });
  for (let i = 0; ; i++) { try { if ((await fetch(`http://127.0.0.1:${port}/api/metadata/summary`)).ok) break; } catch {} if (i > 100) throw Error('Fixture server failed: ' + serverLog); await sleep(100); }
  const browser = spawn(chrome, ['--headless', '--disable-gpu', `--remote-debugging-port=${debug}`, '--window-size=1280,900', 'about:blank'], { windowsHide: true, stdio: 'ignore' }); processes.push(browser);
  let targets;
  for (let i = 0; ; i++) { try { targets = await (await fetch(`http://127.0.0.1:${debug}/json`)).json(); if (targets.length) break; } catch {} if (i > 100) throw Error('Chromium failed to start'); await sleep(100); }
  ws = new WebSocket(targets.find(x => x.type === 'page').webSocketDebuggerUrl); await new Promise(r => ws.addEventListener('open', r));
  let seq = 0; const pending = new Map(), errors = [];
  ws.addEventListener('message', e => { const m = JSON.parse(e.data); if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); } if (m.method === 'Runtime.exceptionThrown') errors.push(m.params.exceptionDetails); });
  const send = (method, params = {}) => new Promise((resolve, reject) => { const id = ++seq; const t = setTimeout(() => reject(Error('CDP timeout: ' + method)), 20000); pending.set(id, x => { clearTimeout(t); resolve(x); }); ws.send(JSON.stringify({ id, method, params })); });
  const evaluate = async code => { const r = await send('Runtime.evaluate', { expression: `(async()=>{${code}})()`, awaitPromise: true, returnByValue: true }); if (r.result?.exceptionDetails) throw Error(JSON.stringify(r.result.exceptionDetails)); return r.result.result.value; };
  await send('Runtime.enable'); await send('Page.enable'); await startCoverage(send);
  await send('Page.addScriptToEvaluateOnNewDocument', { source: `const originalFetch = window.fetch; window.fetch = (url, init) => String(url).includes('/api/ai/agents') ? Promise.resolve(new Response(JSON.stringify({agents:[{id:'codex',label:'Fixture AI',ready:true,models:[{id:'fixture',label:'Fixture'}],model:'fixture'}]}),{headers:{'Content-Type':'application/json'}})) : originalFetch(url,init);` });
  await send('Page.navigate', { url: `http://127.0.0.1:${port}/` });
  for (let i = 0; ; i++) { if (await evaluate('return !!window.VEXT?.metadata')) break; if (i > 70) throw Error('Page did not initialize: ' + JSON.stringify(errors)); await sleep(100); }
  await evaluate(`window.uiSleep = ms=>new Promise(r=>setTimeout(r,ms)); window.uiWait = async (f)=>{for(let i=0;i<100;i++){if(f())return;await uiSleep(50)}throw Error('UI wait timed out: '+document.body.innerText.slice(-2500))}; VEXT.navigate('actions',{group:'metadata',chip:'ambiguous'}); await uiWait(()=>document.querySelector('#metadata-filter-select')?.value==='ambiguous');`);
  assert.equal(await evaluate('return document.querySelectorAll("#metadata-sections button").length'), 5);
  assert.equal(await evaluate('return !!document.querySelector("#panel-actions #metadata-sections").offsetParent'), true);
  assert.equal(await evaluate('return document.querySelector("#metadata-list strong").textContent'), 'B Ambiguous');
  const counts = await evaluate(`const s=await VEXT.api('/api/metadata/summary'); return {server:s.metadata_total,ui:+document.querySelector('#actions-groups [data-count="metadata"]').textContent}`); assert.equal(counts.server, counts.ui);
  await evaluate(`await VEXT.metadata.load({section:'vendor',filter:'all'});`);
  assert.equal(await evaluate('return document.querySelectorAll(".metadata-row").length'), 200);
  await evaluate(`const first=document.querySelector('[data-meta-pick]');first.click();const fourth=document.querySelectorAll('[data-meta-pick]')[3];fourth.dispatchEvent(new MouseEvent('click',{bubbles:true,shiftKey:true}));`);
  assert.equal(await evaluate('return document.querySelectorAll("[data-meta-pick]:checked").length'), 4);
  assert.equal(await evaluate('return document.querySelector("[data-master]").getAttribute("aria-checked")'), 'mixed');
  await evaluate(`const row=document.querySelector('.metadata-row');row.focus();row.dispatchEvent(new KeyboardEvent('keydown',{key:'a',ctrlKey:true,bubbles:true}));`);
  assert.equal(await evaluate('return document.querySelector("[data-selected]").textContent'), '212 selected');
  await evaluate(`document.querySelector('.metadata-row').dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));document.querySelector('[data-meta="more"]').click();`);
  assert.equal(await evaluate('return document.querySelectorAll(".metadata-row").length'), 212);
  await evaluate(`await VEXT.api('/test/hold-scan',{method:'POST'});document.querySelector('[data-verb="reanalyze"]').click();document.querySelectorAll('#metadata-menu button')[1].click();await uiWait(()=>document.querySelector('[data-confirm-ok]'));document.querySelector('[data-confirm-ok]').click();await uiWait(()=>document.querySelector('#metadata-activity').textContent.includes('Waiting for the scan'));await uiWait(()=>document.querySelector('#metadata-activity').textContent.includes('212 of 212 finished'));`);
  await evaluate(`const i=document.querySelector('[data-meta-search]');i.value='Owner';i.dispatchEvent(new Event('input',{bubbles:true}));document.querySelector('[data-verb="reinvestigate"]').click();document.querySelectorAll('#metadata-menu button')[1].click();await uiWait(()=>document.querySelector('[data-confirm-manual]'));`);
  assert.match(await evaluate('return document.querySelector("#confirm-root").textContent'), /0 plugins/);
  await evaluate(`document.querySelector('[data-confirm-manual]').click();await uiWait(()=>document.querySelector('[data-confirm-ok]')?.textContent.includes('1'));`);
  assert.match(await evaluate('return document.querySelector("#confirm-root").textContent'), /1 AI calls/);
  await evaluate(`document.querySelector('[data-confirm-ok]').click();await uiWait(()=>document.querySelector('#metadata-list .review-suggestion')?.textContent.includes('Test Vendor'));`);
  await evaluate(`document.querySelector('[data-act="apply"]').click();await uiWait(()=>document.querySelector('#confirm-ok'));`);
  assert.match(await evaluate('return document.querySelector("#confirm-root").textContent'), /replaces your own edits/);
  await evaluate(`document.querySelector('#confirm-ok').click();await uiWait(()=>!document.querySelector('#metadata-list .review-suggestion') && document.querySelector('#metadata-list .info')?.textContent.includes('Test Vendor'));`);
  await evaluate(`const d=document.querySelector('#metadata-activity details');d.open=true;await VEXT.metadata.poll();if(!document.querySelector('#metadata-activity details').open)throw Error('Progress poll closed job details');`);
  await evaluate(`await VEXT.metadata.load({section:'pictures',filter:'carried_over',q:''});`);
  assert.equal(await evaluate('return document.querySelectorAll(".metadata-row").length'), 3);
  assert.match(await evaluate('return document.querySelector("#metadata-banner").textContent'), /3 Waves/);
  await evaluate(`document.querySelector('[data-meta="repair-capture"]').click();await uiWait(()=>document.querySelector('[data-confirm-share]'));`);
  assert.match(await evaluate('return document.querySelector("#confirm-root").textContent'), /1 captures saved/);
  await evaluate(`document.querySelector('[data-confirm-ok]').click();await uiWait(()=>!document.querySelector('#confirm-backdrop'));await uiWait(()=>document.querySelector('#metadata-banner').textContent==='');await VEXT.metadata.load({section:'pictures',filter:'all',q:'C1'});`);
  assert.equal(await evaluate('return document.querySelectorAll("[data-act=undo]").length'), 3);
  assert.match(await evaluate('return document.querySelector("#metadata-list").textContent'), /Same window as C1 comp Stereo/);
  await evaluate(`await uiWait(()=>document.querySelector('[data-meta="refresh-fl"]'));document.querySelector('[data-meta="refresh-fl"]').click();await uiWait(()=>!document.querySelector('[data-meta="refresh-fl"]'));`);
  await evaluate(`document.querySelector('[data-act="undo"]').click();await uiWait(()=>document.querySelector('#confirm-ok'));document.querySelector('#confirm-ok').click();await uiWait(()=>document.querySelector('#metadata-banner').textContent.includes('1 Waves'));`);
  await evaluate(`await VEXT.metadata.load({section:'links',filter:'all',q:''});await VEXT.metadata.poll();`);
  assert.match(await evaluate('return document.querySelector("#metadata-activity").textContent'), /Interrupted by a restart: 1 not done/);
  await evaluate(`document.querySelector('[data-job-resume]').click();await uiWait(()=>document.querySelector('#confirm-ok'));`);
  assert.match(await evaluate('return document.querySelector("#confirm-root").textContent'), /1 AI calls/);
  await evaluate(`document.querySelector('#confirm-cancel').click();await VEXT.metadata.load({section:'vendor',filter:'missing',q:''});`);
  await evaluate(`for(const section of ['vendor','type','categories','links','pictures','vendors']){await VEXT.metadata.load({section,filter:'all',q:''});const apiSection=section;const result=await VEXT.api('/api/metadata/'+apiSection+'?filter=all&limit=0');if(document.querySelector('[data-listed]').textContent!==result.total+' listed')throw Error('Section count mismatch: '+section)} VEXT.navigate('actions',{group:'metadata',chip:'ambiguous'});await uiWait(()=>document.querySelector('#metadata-filter-select')?.value==='ambiguous');if(document.querySelector('#metadata-vendor-view [data-view=plugins]').getAttribute('aria-selected')!=='true')throw Error('Legacy vendor link kept the Vendors view');await VEXT.metadata.load({section:'vendor',view:'plugins',filter:'missing',q:''});`);
  await send('Emulation.setDeviceMetricsOverride', { width: 600, height: 900, deviceScaleFactor: 1, mobile: false });
  assert.equal(await evaluate('return getComputedStyle(document.querySelector(".metadata-wide-verbs")).display'), 'none');
  assert.notEqual(await evaluate('return getComputedStyle(document.querySelector(".metadata-narrow-verbs")).display'), 'none');
  for (const theme of ['light', 'dark']) { await evaluate(`document.documentElement.dataset.theme='${theme}';await uiSleep(500)`); const shot = await send('Page.captureScreenshot', { format: 'png' }); fs.writeFileSync(path.join(artifacts, theme + '.png'), Buffer.from(shot.result.data, 'base64')); }
  await send('Emulation.clearDeviceMetricsOverride');
  await evaluate(`await VEXT.metadata.load({section:'pictures',filter:'all',q:'C1'});await uiSleep(500);`);
  const shot = await send('Page.captureScreenshot', { format: 'png' }); fs.writeFileSync(path.join(artifacts, 'pictures.png'), Buffer.from(shot.result.data, 'base64'));
  // Exercise app.js plugin detail sheet, host controls, scan info & rescan button on the live page.
  const appCheck = await evaluate(`
    // 1. Real plugin modal (with picture + history) and tabs / categories / save / close
    document.querySelector('[data-act="details"]').click();
    await uiWait(() => document.querySelector('.plugin-modal'));
    for (const tab of ['categories', 'links', 'files', 'research', 'actions', 'general']) {
      document.querySelector('[data-pm-tab="' + tab + '"]').click();
    }
    const catFilter = document.querySelector('#ef-cat-filter');
    catFilter.value = 'eq'; catFilter.dispatchEvent(new Event('input', { bubbles: true }));
    catFilter.value = ''; catFilter.dispatchEvent(new Event('input', { bubbles: true }));
    await uiWait(() => document.querySelector('#link-list option'));
    const hasPlaygroundBtn = !!document.querySelector('#host-playground');
    const hasCropBtn = !!document.querySelector('#pm-crop-pic');
    document.querySelector('#modal-close').click();
    await uiWait(() => !document.querySelector('.plugin-modal'));

    // 2. Plugin modal with synthetic rich branches (linked copies, Waves bundle, action_status, fl_cloud, web picture, FL-NATIVE blocked)
    const origFetch = window.fetch;
    let rescanMode = 'ok';
    let dashIso = null;
    window.fetch = async (url, init) => {
      const u = String(url);
      if (u.includes('/api/ai/agents')) {
        return new Response(JSON.stringify({
          npm_available: true,
          agents: [
            { id: 'codex', label: 'Codex', installed: true, supported: true, signed_in: true, ready: true, recommended: true, version: '1.0', auth_detail: 'ChatGPT', blurb: 'Fast agent', billing_note: 'Uses API credits', allow_billed: true, models: [{ id: 'gpt-5', label: 'GPT-5', description: 'Flagship', efforts: ['low', 'high'] }], model: 'gpt-5', effort: 'high', models_source: 'live', models_note: 'Latest' },
            { id: 'claude', label: 'Claude', installed: true, supported: true, signed_in: false, ready: false, billing_note: 'Paid usage', allow_billed: false, models: [{ id: 'sonnet', label: 'Sonnet', efforts: [] }], model: '', models_source: 'cached' },
            { id: 'other', label: 'Other', installed: false, supported: false, signed_in: false, install_url: 'https://example.com', issue_url: 'https://example.com/issue', unsupported_reason: 'Coming soon', blurb: 'Preview', models: [] },
          ],
        }), { headers: { 'Content-Type': 'application/json' } });
      }
      if (u.includes('/api/log')) {
        return new Response(JSON.stringify({
          entries: [
            { ts: '2026-05-01T10:00:00Z', level: 'info', category: 'scan', message: 'Scan started' },
            { ts: '2026-05-01T10:00:01Z', level: 'warning', category: 'scan', message: 'Slow folder' },
            { ts: '2026-05-01T10:00:02Z', level: 'error', category: 'host', message: 'Load failed' },
          ],
        }), { headers: { 'Content-Type': 'application/json' } });
      }
      if (u.endsWith('/api/pictures/candidates/99991')) {
        return new Response(JSON.stringify({
          name: 'Mock Bundle Synth',
          has_picture: true,
          suggestion: [
            { id: 11, origin: 'page', width: 800, height: 600, page_url: 'https://example.com/p', image_url: 'https://example.com/p.png' },
            { id: 12, origin: 'ai', width: 640, height: 480, image_url: 'https://example.com/a.png' },
            { id: 13, origin: 'link', note: 'From the image search', width: 400, height: 300, image_url: 'https://example.com/b.png' },
          ],
        }), { headers: { 'Content-Type': 'application/json' } });
      }
      if (u.endsWith('/api/plugins/99991/picture/history')) {
        return new Response(JSON.stringify({ items: [{ id: 1 }] }), { headers: { 'Content-Type': 'application/json' } });
      }
      if (u.endsWith('/api/plugins/99992/picture/history')) {
        return new Response(JSON.stringify({ items: [] }), { headers: { 'Content-Type': 'application/json' } });
      }
      if (u.includes('/api/plugins/99991/research') || u.includes('/api/plugins/99992/research')) {
        return new Response(JSON.stringify(null), { headers: { 'Content-Type': 'application/json' } });
      }
      if (u.includes('/api/plugins/99991/other-vendors') || u.includes('/api/plugins/99992/other-vendors')) {
        return new Response(JSON.stringify([]), { headers: { 'Content-Type': 'application/json' } });
      }
      if (u.endsWith('/api/plugins/99991')) {
        return new Response(JSON.stringify({
          id: 99991, name: 'Mock Bundle Synth', vendor: 'MockCo', vendor_source: 'manual', vendor_note: 'Note',
          vendor_status_note: 'Deprecated', format: 'FL-NATIVE', bitness: 64, plugin_type: 'synth', version: '2.0',
          size_bytes: 4096, size_shared_with: 3, status: 'missing', status_reason: 'file moved',
          action_status: { action: 'reorganize', reason: 'pending move' }, fl_cloud: true, has_image: true,
          picture_candidates: 2, picture: { source: 'web', page_url: 'https://example.com/synth' },
          host_issue: { code: 'format', reason: 'FL-Native cannot host', retry: false }, hostable: false,
          host_path: 'C:\\\\Plugins\\\\Mock.dll', link_group: 1,
          categories: [{ slug: 'eq', source: 'heuristic' }],
          linked: [{ name: 'Mock32', format: 'VST2', bitness: 32, host_path: 'C:\\\\a.dll' }, { name: 'Mock64', format: 'VST3', bitness: 64, host_path: 'C:\\\\b.vst3' }],
        }), { headers: { 'Content-Type': 'application/json' } });
      }
      if (u.endsWith('/api/plugins/99992')) {
        return new Response(JSON.stringify({
          id: 99992, name: 'Retry Plugin', vendor: '', format: 'VST3', bitness: 64, plugin_type: '',
          size_bytes: 0, status: 'ok', fl_cloud: false, has_image: false,
          host_issue: { code: 'load', reason: 'timed out', retry: true, at: '2026-05-01T10:00:00Z' }, hostable: false,
          host_path: 'C:\\\\Plugins\\\\Retry.vst3', categories: [], linked: [],
        }), { headers: { 'Content-Type': 'application/json' } });
      }
      if (u.includes('/api/settings') && (!init || !init.method || init.method === 'GET')) {
        return new Response(JSON.stringify({ fl_studio_installed: true }), { headers: { 'Content-Type': 'application/json' } });
      }
      if (u.includes('/api/dashboard') && dashIso) {
        return new Response(JSON.stringify({ last_scan_at: dashIso }), { headers: { 'Content-Type': 'application/json' } });
      }
      if (u.includes('/api/rescan')) {
        if (rescanMode === 'fail') return new Response(JSON.stringify({ detail: 'scan boom' }), { status: 500, headers: { 'Content-Type': 'application/json' } });
        return new Response(JSON.stringify({
          found: 212, new: rescanMode === 'new' ? 2 : 0, flagged: 1,
          vendor_filled_installer: 1, vendor_filled_research: 2, category_heuristic_tagged: 3, still_missing_vendor: 4,
        }), { headers: { 'Content-Type': 'application/json' } });
      }
      return origFetch(url, init);
    };
    try {
      await VEXT.showPluginModal(99991, { tab: 'actions' });
      await uiWait(() => document.querySelector('#link-list option'));
      const blockedNote = document.querySelector('#pm-preview .pm-hero-note')?.textContent || '';
      const hasFlCloudBtn = !!document.querySelector('#modal-fl-cloud');
      document.querySelector('#modal-close').click();
      await VEXT.showPluginModal(99992, { tab: 'general' });
      await uiWait(() => document.querySelector('#link-list option'));
      const retryText = document.querySelector('#host-playground')?.textContent || '';
      const hasFindBtn = !!document.querySelector('#pm-find-pic');
      document.querySelector('#modal-close').click();

      // 3. Scan section: renderScanInfo (catalog fallback first, then stored scan) + rescan-btn click
      localStorage.removeItem('pa-last-scan');
      VEXT.navigate('scan', { tab: 'scan' });
      await uiWait(() => document.getElementById('scan-summary').textContent.includes('212 plugins in the catalog'));
      const summaryCatalog = document.getElementById('scan-summary').textContent;
      rescanMode = 'new';
      document.getElementById('rescan-btn').click();
      await uiWait(() => !document.getElementById('rescan-btn').disabled);
      await uiSleep(80);
      const badgeText = document.getElementById('scan-tab-new').textContent;
      dashIso = new Date().toISOString();
      VEXT.navigate('scan', { tab: 'scan' });
      await uiWait(() => document.getElementById('scan-summary').textContent.includes('212 plugins found'));
      const summaryAfterNew = document.getElementById('scan-summary').textContent;
      rescanMode = 'fail';
      document.getElementById('rescan-btn').click();
      await uiWait(() => !document.getElementById('rescan-btn').disabled);
      // Background scan with new plugins while on actions section
      VEXT.navigate('actions', { group: 'metadata' });
      await uiSleep(50);
      rescanMode = 'new';
      document.getElementById('rescan-btn').click();
      await uiWait(() => !document.getElementById('rescan-btn').disabled);

      // 4. Real-page navigation sweep across Database, Config (AI/DAWs/Locations), Log, Actions, Quarantine, Picture Picker
      VEXT.navigate('database', { kind: 'vendors' });
      await uiSleep(80);
      VEXT.navigate('database', { kind: 'categories' });
      await uiSleep(80);
      VEXT.navigate('config');
      await uiSleep(50);
      document.querySelector('#panel-config button[data-pane="ai"]')?.click();
      document.getElementById('ai-check')?.click();
      await uiWait(() => document.querySelectorAll('#ai-agents .agent-card').length >= 3);
      const agentCards = document.querySelectorAll('#ai-agents .agent-card').length;
      document.querySelector('#panel-config button[data-pane="daws"]')?.click();
      await uiSleep(80);
      document.querySelector('#panel-config button[data-pane="locations"]')?.click();
      await uiSleep(80);
      VEXT.navigate('log');
      await uiSleep(80);
      VEXT.navigate('actions', { group: 'pending' });
      await uiSleep(60);
      VEXT.navigate('actions', { group: 'cleanup' });
      await uiSleep(60);
      VEXT.navigate('actions', { group: 'organize' });
      await uiSleep(60);
      VEXT.navigate('quarantine');
      await uiSleep(60);
      await VEXT.openPicturePicker(99991, {});
      await uiWait(() => document.querySelector('#picker-root .modal'));
      document.querySelector('#picker-root .close-x')?.click();
      await uiWait(() => !document.querySelector('#picker-root .modal'));
      return { hasPlaygroundBtn, hasCropBtn, blockedNote, hasFlCloudBtn, retryText, hasFindBtn, badgeText, summaryCatalog, summaryAfterNew, agentCards };
    } finally {
      window.fetch = origFetch;
    }
  `);
  assert.equal(appCheck.hasPlaygroundBtn, true);
  assert.equal(appCheck.hasCropBtn, true);
  assert.match(appCheck.blockedNote, /Can't be opened in the Playground/);
  assert.match(appCheck.blockedNote, /example\.com/);
  assert.equal(appCheck.hasFlCloudBtn, true);
  assert.match(appCheck.retryText, /Try again in Playground/);
  assert.equal(appCheck.hasFindBtn, true);
  assert.equal(appCheck.badgeText, '2 new');
  assert.match(appCheck.summaryCatalog, /212 plugins in the catalog/);
  assert.match(appCheck.summaryAfterNew, /212 plugins found/);
  assert.match(appCheck.summaryAfterNew, /3 categories guessed from names/);
  assert.equal(appCheck.agentCards, 3);
  assert.deepEqual(errors, [], 'No browser runtime errors');
  console.log('Metadata UI passed: five sections/counts, legacy navigation, 212-row selection/pagination/search, manual AI preview+Apply, fake capture/layout sharing/Undo, restart Resume confirmation, narrow/light/dark layouts, plus plugin modal/host controls/scan info coverage.');
  await collectCoverage(send, root, 'test_metadata_ui');
} finally {
  ws?.close(); for (const p of processes.reverse()) p.kill();
  fs.writeFileSync(path.join(artifacts, 'server.log'), serverLog);
}
