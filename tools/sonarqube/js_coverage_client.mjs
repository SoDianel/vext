// Opt-in (VEXT_JS_COVERAGE=1) V8/CDP precise-coverage collection for the
// browser-driven UI test drivers (tools/tests/test_*_ui.mjs and similar),
// so SonarQube can see real coverage of app/static/js/*.js instead of 0%.
// Raw per-script V8 coverage is dumped to coverage/raw/<name>.json; merge_js_coverage.mjs
// turns all of them into one coverage/lcov.info.
import fs from 'node:fs';
import path from 'node:path';

export const enabled = process.env.VEXT_JS_COVERAGE === '1';

export async function startCoverage(send) {
  if (!enabled) return;
  await send('Profiler.enable');
  await send('Profiler.startPreciseCoverage', { callCount: true, detailed: true });
}

export async function collectCoverage(send, root, name) {
  if (!enabled) return;
  // The CDP response is {id, result: {result: [...scripts]}}: the outer
  // "result" is the envelope every CDP reply has, the inner one is
  // Profiler.takePreciseCoverage's own named return value.
  const response = await send('Profiler.takePreciseCoverage');
  const scripts = response.result.result;
  await send('Profiler.stopPreciseCoverage');
  const dir = path.join(root, 'coverage', 'raw');
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, `${name}.json`), JSON.stringify(scripts));
}
