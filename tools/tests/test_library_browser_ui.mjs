// Production bubble HTML/CSS/JS in Chromium with disposable FL and IPC fixtures.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import path from 'node:path';
import { startCoverage, collectCoverage } from '../sonarqube/js_coverage_client.mjs';

const root = process.cwd();
const out = path.join(root, '.scratch/fst-drag-ui');
fs.mkdirSync(out, { recursive: true });
const preset = (id, name, vendor, type, format, categories, hasImage = false) => ({
  id, name, vendor, plugin_type: type, format, categories,
  key: `Installed/${type === 'synth' ? 'Generators' : 'Effects'}/${format}/${name}.fst`,
  has_image: hasImage, has_preset_image: false,
});
const rows = [
  preset(1, 'Alpha Equalizer With A Very Long Name', 'Acme Audio', 'effect', 'VST3', ['EQ'], true),
  preset(2, 'Beta Synth', 'Acme Audio', 'synth', 'CLAP', ['Synth']),
  preset(null, 'Unmatched Gamma', 'Bright Labs', 'effect', 'VST', ['EQ']),
  preset(4, 'Delta', 'Bright Labs', 'effect', 'VST3', []),
  ...Array.from({ length: 25 }, (_, i) => preset(10 + i, `Extra ${i}`, `Maker ${i}`, 'effect', 'VST3', [`Category ${i}`])),
];
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=', 'base64');
let connected = true, running = true, needsProbe = false, delayRows = 0, replyState = 'ok';
const requests = [];
const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://localhost');
  let body = '';
  req.on('data', chunk => { body += chunk; });
  req.on('end', () => {
    if (url.pathname.startsWith('/api/fl-launch/')) {
      requests.push({ path: url.pathname, method: req.method, token: req.headers['x-vext-token'], body });
      res.setHeader('Content-Type', 'application/json');
      if (req.method !== 'GET' && req.headers['x-vext-token'] !== 'fixture-token') { res.statusCode = 403; return res.end('{}'); }
      if (url.pathname.endsWith('/library')) return setTimeout(() => res.end(JSON.stringify({ plugins: rows })), delayRows);
      if (url.pathname.endsWith('/connection')) return res.end(JSON.stringify({ connected, running, needs_probe: needsProbe, message: connected ? 'Ready' : 'Offline' }));
      if (url.pathname.endsWith('/setup')) return res.end(JSON.stringify({ port: 'Fixture', outputs: ['Fixture'], script_path: 'fixture', installed: true, loopback: { managed: {} } }));
      if (url.pathname.endsWith('/preset')) {
        const row = rows.find(p => p.key === url.searchParams.get('key'));
        if (!row) { res.statusCode = 404; return res.end('{}'); }
        return res.end(JSON.stringify({ key: row.key, name: row.name, plugin_id: row.id, kind: row.plugin_type === 'synth' ? 'Generators' : 'Effects' }));
      }
      if (url.pathname.endsWith('/ping') && needsProbe) { connected = true; needsProbe = false; replyState = 'ready'; return res.end(JSON.stringify({state: 'ready'})); }
      if (url.pathname.endsWith('/status')) return res.end(JSON.stringify({ state: replyState }));
      return res.end(JSON.stringify({ port: 'Fixture', state: 'pending' }));
    }
    if (url.pathname === '/api/plugins/1/image') { res.setHeader('Content-Type', 'image/png'); return res.end(png); }
    const name = url.pathname === '/' ? 'bubble.html' : url.pathname.replace(/^\/static\//, '');
    const file = path.resolve(root, 'app/static', name);
    const staticRoot = path.resolve(root, 'app/static') + path.sep;
    if (!file.startsWith(staticRoot) || !fs.existsSync(file)) { res.statusCode = 404; return res.end(); }
    res.setHeader('Content-Type', name.endsWith('.js') ? 'text/javascript' : name.endsWith('.css') ? 'text/css' : name.endsWith('.svg') ? 'image/svg+xml' : 'text/html');
    fs.createReadStream(file).pipe(res);
  });
});
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const port = server.address().port;
const free = net.createServer();
await new Promise(resolve => free.listen(0, '127.0.0.1', resolve));
const debug = free.address().port;
await new Promise(resolve => free.close(resolve));
const chrome = process.env.VEXT_TEST_CHROME || path.join(process.env.LOCALAPPDATA, 'ms-playwright/chromium_headless_shell-1252/chrome-headless-shell-win64/chrome-headless-shell.exe');
const browser = spawn(chrome, ['--headless', '--disable-gpu', `--remote-debugging-port=${debug}`, 'about:blank'], { windowsHide: true, stdio: 'ignore' });
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
let ws;
try {
  let targets;
  for (let i = 0; i < 100; i++) {
    try { targets = await (await fetch(`http://127.0.0.1:${debug}/json`)).json(); if (targets.length) break; } catch {}
    await sleep(100);
  }
  if (!targets?.length) throw Error('Chromium did not start');
  ws = new WebSocket(targets[0].webSocketDebuggerUrl);
  await new Promise(resolve => ws.addEventListener('open', resolve));
  let seq = 0;
  const pending = new Map(), errors = [];
  ws.addEventListener('message', event => {
    const msg = JSON.parse(event.data);
    if (msg.id && pending.has(msg.id)) { pending.get(msg.id)(msg); pending.delete(msg.id); }
    if (msg.method === 'Runtime.exceptionThrown') errors.push(msg.params.exceptionDetails);
  });
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++seq, timer = setTimeout(() => reject(Error(method + ' timeout')), 20000);
    pending.set(id, msg => { clearTimeout(timer); resolve(msg); });
    ws.send(JSON.stringify({ id, method, params }));
  });
  const ev = async code => {
    const answer = await send('Runtime.evaluate', { expression: `(async()=>{${code}})()`, awaitPromise: true, returnByValue: true });
    if (answer.result.exceptionDetails) throw Error(JSON.stringify(answer.result.exceptionDetails));
    return answer.result.result.value;
  };
  await send('Runtime.enable'); await send('Page.enable'); await startCoverage(send);
  await send('Page.addScriptToEvaluateOnNewDocument', { source: `
    window.__VEXT__ = {token:'fixture-token'}; window.ipc=[]; window.holdDrag=false;
    window.__TAURI__={event:{emitTo:async(...a)=>ipc.push(['emit',...a])},core:{invoke:async(...a)=>{
      ipc.push(['invoke',...a]);
      if(a[0]==='fl_drag_preset'&&window.holdDrag)return await new Promise(r=>window.finishDrag=r);
      if(a[0]==='fl_drag_preset')return true;
      return {cx:36,cy:36,panel:{x:0,y:0,w:866,h:583},side:'left'};
    }}};` });
  await send('Emulation.setDeviceMetricsOverride', { width: 866, height: 583, deviceScaleFactor: 1, mobile: false });
  await send('Page.navigate', { url: `http://127.0.0.1:${port}/` });
  await sleep(1000);
  await ev(`let p=document.querySelector('#fb-panel');p.hidden=false;document.querySelector('#fb-collapsed').style.display='none';Object.assign(p.style,{left:'0px',top:'0px',width:'866px',height:'583px'});await VextLibraryBubble.refresh();`);
  const click = selector => ev(`document.querySelector(${JSON.stringify(selector)}).click()`);
  const value = selector => ev(`return document.querySelector(${JSON.stringify(selector)}).textContent`);
  assert.equal(await value('#fln-all-count'), '29');
  assert.equal(await ev(`return [...document.querySelectorAll('.fln-card')].find(c=>c.dataset.key.includes('Unmatched Gamma')).dataset.key`), rows[2].key);
  assert(await ev(`let a=[...document.querySelectorAll('#fln-category-list button')].map(x=>x.getBoundingClientRect());return a.every((x,i)=>!i||x.top>=a[i-1].bottom-1)&&document.querySelector('.fln-nav-scroll').scrollWidth<=document.querySelector('.fln-nav-scroll').clientWidth`));
  assert(await ev(`let c=document.querySelector('.fln-card'),p=c.querySelector('.fln-pic').getBoundingClientRect();return c.getBoundingClientRect().height>150&&Math.abs(p.width/p.height-4/3)<.03&&!!c.querySelector('.fln-name').textContent`));
  await ev(`document.querySelector('[data-facet=category][data-value=EQ]').click();document.querySelector('[data-facet=maker][data-value="Bright Labs"]').click()`);
  assert.equal(await value('#fln-count'), '1');
  assert.match(await value('#fln-heading'), /EQ.*Bright Labs/);
  assert.equal(await ev(`return document.querySelector('.fln-card').dataset.key`), rows[2].key);
  // An unmatched preset can be loaded by its .fst key, without a VEXT id.
  await click('.fln-card'); await sleep(150);
  assert.equal(await ev(`return document.querySelector('#fln-confirm').hidden`), false);
  replyState = 'sent'; await click('#fln-send'); await sleep(200);
  const load = requests.find(r => r.path === '/api/fl-launch/load');
  assert.equal(load.token, 'fixture-token');
  assert.equal(JSON.parse(load.body).key, rows[2].key);
  assert.equal(JSON.parse(load.body).plugin_id, null);
  assert.equal(await ev(`return document.querySelector('#fln-result').classList.contains('is-error')`), false);
  replyState = 'ready'; await click('#fln-status'); await sleep(150);
  await click('#fln-connection-test'); await sleep(200);
  assert.equal(await ev(`return document.querySelector('#fln-result').classList.contains('is-error')`), false);
  await click('#fln-setup-close'); replyState = 'ok';
  await click('#fln-reset');
  await ev(`let i=document.querySelector('#fln-maker-search');i.focus();for(const c of 'Bright'){i.value+=c;i.dispatchEvent(new Event('input',{bubbles:true}))}await VextLibraryBubble.refresh()`);
  assert.equal(await ev(`return document.activeElement.id`), 'fln-maker-search');
  assert.equal(await ev(`return document.querySelectorAll('[data-facet=maker]').length`), 1);
  await click('#fln-reset');
  // Each view sends the exact .fst key; a drag never triggers a load.
  for (const mode of ['cards', 'list', 'compact']) {
    await click(`[data-view=${mode}]`);
    const before = requests.filter(r => r.path === '/api/fl-launch/load').length;
    await ev(`window.holdDrag=true;let c=[...document.querySelectorAll('.fln-card')].find(x=>x.dataset.key.includes('Unmatched Gamma'));c.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true,button:0,buttons:1,clientX:10,clientY:10,pointerId:1}));c.dispatchEvent(new PointerEvent('pointermove',{bubbles:true,buttons:1,clientX:20,clientY:10,pointerId:1}))`);
    await sleep(80);
    assert.equal(await ev(`return ipc.filter(x=>x[1]==='fl_drag_preset').at(-1)[2].key`), rows[2].key);
    assert.equal(await ev(`return ipc.filter(x=>x[1]==='fl_drag_preset').at(-1)[2].pluginId`), null);
    assert.equal(await ev(`return VextLibraryBubble.isDragging()`), true);
    await ev(`document.dispatchEvent(new PointerEvent('pointerup',{bubbles:true,button:0,pointerId:1}));document.querySelector('.fln-card').click();window.finishDrag(true);window.holdDrag=false`);
    await sleep(100);
    assert.equal(requests.filter(r => r.path === '/api/fl-launch/load').length, before);
    await sleep(900);
  }
  await click('[data-view=cards]');
  // Dragging does not need the controller, but it does require FL to run.
  connected = false; await sleep(2200);
  let before = await ev(`return ipc.filter(x=>x[1]==='fl_drag_preset').length`);
  await ev(`let c=document.querySelector('.fln-card');c.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true,button:0,buttons:1,clientX:10,clientY:10,pointerId:1}));c.dispatchEvent(new PointerEvent('pointermove',{bubbles:true,buttons:1,clientX:20,clientY:10,pointerId:1}));document.dispatchEvent(new PointerEvent('pointerup',{bubbles:true,button:0,pointerId:1}))`);
  await sleep(150);
  assert.equal(await ev(`return ipc.filter(x=>x[1]==='fl_drag_preset').length`), before + 1);
  running = false; await sleep(2200); before++;
  await ev(`let c=document.querySelector('.fln-card');c.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true,button:0,buttons:1,clientX:10,clientY:10,pointerId:1}));c.dispatchEvent(new PointerEvent('pointermove',{bubbles:true,buttons:1,clientX:20,clientY:10,pointerId:1}))`);
  assert.equal(await ev(`return ipc.filter(x=>x[1]==='fl_drag_preset').length`), before);
  assert.match(await value('#fln-result'), /Open FL Studio/);
  connected = true; running = true; await sleep(2200);
  // An in-flight refresh cannot replace a card being held.
  delayRows = 300;
  assert(await ev(`let c=document.querySelector('.fln-card');let p=VextLibraryBubble.refresh();await new Promise(r=>setTimeout(r,30));c.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true,button:0,buttons:1,clientX:10,clientY:10,pointerId:1}));await p;let same=c===document.querySelector('.fln-card')&&VextLibraryBubble.isDragging();document.dispatchEvent(new PointerEvent('pointerup',{bubbles:true,button:0,pointerId:1}));return same`));
  delayRows = 0;
  for (const [width, height] of [[866, 583], [650, 500]]) for (const theme of ['dark', 'light']) {
    await send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: false });
    await ev(`document.documentElement.dataset.theme='${theme}';Object.assign(document.querySelector('#fb-panel').style,{width:'${width}px',height:'${height}px'});`);
    await sleep(200);
    const shot = await send('Page.captureScreenshot', { format: 'png' });
    fs.writeFileSync(path.join(out, `${width}x${height}-${theme}.png`), Buffer.from(shot.result.data, 'base64'));
    assert(await ev(`let p=document.querySelector('.fln-results');return p.scrollWidth<=p.clientWidth`));
  }
  // A live script alone is not connected: the bubble must prove the MIDI request path.
  connected = false; needsProbe = true;
  const beforeProbe = requests.filter(r => r.path.endsWith('/ping')).length;
  await sleep(6200);
  assert.equal(needsProbe, false);
  assert(requests.filter(r => r.path.endsWith('/ping')).length > beforeProbe);
  assert.equal(await value('#fln-status-text'), 'Connected');
  assert.deepEqual(errors, []);
  console.log('FL bubble: matched/unmatched .fst, filters, loading, three drag views, offline controller, closed FL, and layout passed.');
  await collectCoverage(send, root, 'test_library_browser_ui');
} finally {
  ws?.close(); browser.kill(); server.close();
}
