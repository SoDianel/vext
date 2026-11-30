// Merges the raw V8 precise-coverage dumps collected by js_coverage_client.mjs
// (coverage/raw/*.json, one per browser-driven test) into one coverage/lcov.info
// for SonarQube (sonar.javascript.lcov.reportPaths). Approximate line coverage,
// not branch coverage: a line counts as covered if any byte on it falls inside
// a V8 range with count > 0, after resolving nested ranges (V8 emits them so
// that a more specific/nested range's count overrides its parent's for the
// sub-interval it covers).
//
//   node tools/sonarqube/merge_js_coverage.mjs
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const rawDirs = [
  path.join(root, 'coverage', 'raw'),
  path.join(root, 'coverage', 'raw-v8'),
];
const outFile = path.join(root, 'coverage', 'lcov.info');

function isTrackedStatic(rel) {
  const norm = rel.replaceAll('\\', '/');
  return norm.startsWith('app/static/') && !norm.startsWith('app/static/vendor/') && !norm.endsWith('.min.js');
}

function urlToFile(url) {
  if (!url) return null;
  if (url.startsWith('file://')) {
    try {
      const rel = path.relative(root, fileURLToPath(url));
      return isTrackedStatic(rel) ? rel : null;
    } catch {
      return null;
    }
  }
  // e.g. http://127.0.0.1:54321/static/js/metadata.js -> app/static/js/metadata.js
  let p;
  try { p = new URL(url).pathname; } catch { return null; }
  if (!p.startsWith('/static/')) return null;
  const rel = path.join('app', p.slice(1));
  return isTrackedStatic(rel) ? rel : null;
}

// Resolves one script's nested V8 ranges into a per-byte "was this executed"
// array: paint broader ranges first, then narrower ones on top, so the most
// specific range wins for any given byte (V8's documented nesting contract).
function paintScript(scriptCoverage, length) {
  const ranges = [];
  for (const fn of scriptCoverage.functions || []) {
    for (const r of fn.ranges || []) ranges.push(r);
  }
  ranges.sort((a, b) => (a.startOffset - b.startOffset) || (b.endOffset - a.endOffset));
  const covered = new Uint8Array(length);
  const touched = new Uint8Array(length);
  for (const r of ranges) {
    const end = Math.min(r.endOffset, length);
    for (let i = r.startOffset; i < end; i++) {
      touched[i] = 1;
      covered[i] = r.count > 0 ? 1 : 0;
    }
  }
  return { covered, touched };
}

function lineBoundaries(source) {
  const starts = [0];
  for (let i = 0; i < source.length; i++) if (source[i] === '\n') starts.push(i + 1);
  return starts;
}

const dumps = [];
for (const dir of rawDirs) {
  if (!fs.existsSync(dir)) continue;
  for (const name of fs.readdirSync(dir)) {
    if (name.endsWith('.json')) dumps.push(path.join(dir, name));
  }
}

if (!dumps.length) {
  console.log('No coverage/raw*/*.json found (no coverage-enabled JS test ran) — nothing to merge.');
  fs.mkdirSync(path.dirname(outFile), { recursive: true });
  fs.writeFileSync(outFile, '');
  process.exit(0);
}

// file path -> {length, coveredLines: Set, touchedLines: Set}
const perFile = new Map();

for (const dumpPath of dumps) {
  const parsed = JSON.parse(fs.readFileSync(dumpPath, 'utf-8'));
  const scripts = Array.isArray(parsed) ? parsed : (parsed.result || []);
  for (const script of scripts) {
    const rel = urlToFile(script.url);
    if (!rel) continue;
    const abs = path.join(root, rel);
    if (!fs.existsSync(abs)) continue;
    const key = rel.replaceAll('\\', '/');
    const source = fs.readFileSync(abs, 'utf-8');
    if (!perFile.has(key)) {
      perFile.set(key, { starts: lineBoundaries(source), length: source.length,
                         coveredLines: new Set(), touchedLines: new Set() });
    }
    const info = perFile.get(key);
    const { covered, touched } = paintScript(script, Math.min(source.length, info.length));
    for (let line = 0; line < info.starts.length; line++) {
      const from = info.starts[line];
      const to = line + 1 < info.starts.length ? info.starts[line + 1] : info.length;
      let lineTouched = false, lineCovered = false;
      for (let i = from; i < to; i++) {
        if (touched[i]) { lineTouched = true; if (covered[i]) lineCovered = true; }
      }
      if (lineTouched) info.touchedLines.add(line + 1);
      if (lineCovered) info.coveredLines.add(line + 1);
    }
  }
}

let out = '';
for (const [rel, info] of perFile) {
  out += `SF:${rel.replaceAll('\\', '/')}\n`;
  for (const line of [...info.touchedLines].sort((a, b) => a - b)) {
    out += `DA:${line},${info.coveredLines.has(line) ? 1 : 0}\n`;
  }
  out += 'end_of_record\n';
}
fs.mkdirSync(path.dirname(outFile), { recursive: true });
fs.writeFileSync(outFile, out);
console.log(`Wrote ${outFile} (${perFile.size} file(s) with coverage data from ${dumps.length} test run(s)).`);
