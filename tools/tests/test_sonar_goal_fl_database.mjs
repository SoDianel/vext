// Run the existing FL catalog UI regression fixture headlessly and collect its real script coverage.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { startCoverage, collectCoverage } from '../sonarqube/js_coverage_client.mjs';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const fixture = fs.readFileSync(path.join(root, 'tools/tests/fl_database_ui_fixture.html'), 'utf8')
  .replaceAll('/app/static/', '/static/');
const driver = fs.readFileSync(path.join(root, 'tools/tests/test_fl_database_ui.js'), 'utf8');
const server = http.createServer((request, response) => {
  const url = new URL(request.url, 'http://localhost');
  if (url.pathname === '/') {
    response.setHeader('Content-Type', 'text/html; charset=utf-8');
    response.end(fixture);
    return;
  }
  const file = path.resolve(root, 'app', '.' + url.pathname);
  if (!file.startsWith(path.join(root, 'app/static') + path.sep) || !fs.existsSync(file)) {
    response.writeHead(404).end();
    return;
  }
  response.setHeader('Content-Type', file.endsWith('.js') ? 'text/javascript; charset=utf-8' : 'text/css');
  fs.createReadStream(file).pipe(response);
});
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const port = server.address().port;
const free = net.createServer();
await new Promise(resolve => free.listen(0, '127.0.0.1', resolve));
const debugPort = free.address().port;
await new Promise(resolve => free.close(resolve));
const chrome = process.env.VEXT_TEST_CHROME || path.join(process.env.LOCALAPPDATA,
  'ms-playwright/chromium_headless_shell-1252/chrome-headless-shell-win64/chrome-headless-shell.exe');
const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'vext-fl-ui-'));
const browser = spawn(chrome, ['--headless', '--disable-gpu', `--user-data-dir=${profile}`,
  `--remote-debugging-port=${debugPort}`, 'about:blank'], { windowsHide: true, stdio: 'ignore' });
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
let ws;
try {
  let target;
  for (let attempt = 0; attempt < 100 && !target; attempt++) {
    try {
      const targets = await (await fetch(`http://127.0.0.1:${debugPort}/json`)).json();
      target = targets.find(item => item.type === 'page');
    } catch { /* browser startup */ }
    if (!target) await sleep(100);
  }
  assert.ok(target, 'Chromium must start');
  ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise(resolve => ws.addEventListener('open', resolve));
  const pending = new Map(), errors = [];
  let sequence = 0;
  ws.addEventListener('message', event => {
    const message = JSON.parse(event.data);
    if (message.id && pending.has(message.id)) {
      pending.get(message.id)(message);
      pending.delete(message.id);
    }
    if (message.method === 'Runtime.exceptionThrown') errors.push(message.params.exceptionDetails);
  });
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++sequence;
    const timer = setTimeout(() => reject(new Error(`${method} timed out`)), 20000);
    pending.set(id, message => { clearTimeout(timer); resolve(message); });
    ws.send(JSON.stringify({ id, method, params }));
  });
  await send('Runtime.enable');
  await send('Page.enable');
  await startCoverage(send);
  await send('Emulation.setDeviceMetricsOverride', {
    width: 1280, height: 900, deviceScaleFactor: 1, mobile: false,
  });
  await send('Page.navigate', { url: `http://127.0.0.1:${port}/` });
  await sleep(400);
  const result = await send('Runtime.evaluate', {
    expression: driver, awaitPromise: true, returnByValue: true,
  });
  assert.equal(result.result.exceptionDetails, undefined, JSON.stringify(result.result.exceptionDetails));
  const checks = JSON.parse(result.result.result.value);
  assert.equal(checks.passed, 17);
  assert.deepEqual(errors, []);
  await collectCoverage(send, root, 'sonar-goal-fl-database');
  console.log(`PASS FL database browser fixture: ${checks.passed} checks`);
} finally {
  ws?.close();
  browser.kill();
  server.close();
}
