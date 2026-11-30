// Small declaration loader for focused regression tests; no production exports required.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
function source(file) { return fs.readFileSync(path.join(__dirname, '../..', file), 'utf8').replaceAll('\r\n', '\n'); }
function declaration(text, name, optional = false) {
  const match = new RegExp(String.raw`^( *)(?:async )?function ${name}\(`, 'm').exec(text);
  if (!match && optional) return '';
  assert(match, `Missing declaration ${name}`);
  const end = text.indexOf(`\n${match[1]}}`, match.index);
  assert(end > match.index, `Missing end of ${name}`);
  return text.slice(match.index, end + match[1].length + 2);
}
function load(file, bindings, names, helpers = []) {
  const VEXT = bindings.VEXT || {};
  const ctx = vm.createContext({ window: { VEXT }, VEXT, V: VEXT, ...bindings });
  const text = source(file);
  for (const name of [...helpers, ...names]) vm.runInContext(declaration(text, name, helpers.includes(name)), ctx);
  return ctx;
}
const plain = value => JSON.parse(JSON.stringify(value));
module.exports = { source, declaration, load, plain };
