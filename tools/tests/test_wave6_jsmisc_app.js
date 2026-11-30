// Wave 6 characterization: app.js showPluginModal, setupHostControls, renderScanInfo and the
// Scan button's click listener, pinned before their S3776 extract-method refactor.
// WAVE6_PRINT=1 prints the digests instead of comparing them (only for re-pinning on purpose).
const assert = require('node:assert/strict');
const vm = require('node:vm');
const { load, plain } = require('./wave5_vm');
const { element, statement, digest } = require('./test_wave6_jsmisc_support');
const file = 'app/static/app.js';
const PRINT = !!process.env.WAVE6_PRINT;
const pin = (label, actual, expected) => { if (PRINT) console.log(`${label}: '${actual}'`); else assert.equal(actual, expected, label); };
// Planned helpers (optional until they exist; see tools/sonarqube/wave6-plan-js-misc.md).
const helpers = ['pluginModalLinkedHtml', 'pluginModalHeroFactsHtml', 'pluginModalGeneralFactsHtml', 'pluginModalFlCloudAction',
  'pluginModalSubHtml', 'pluginModalUnsetTypeHtml', 'pluginModalTypeOptionsHtml', 'pluginModalActionsHtml',
  'hostControlButtonsHtml', 'hostPictureNote', 'hostPlayableHtml', 'wireHostPictureButtons',
  'lastScanText', 'storedScanParts', 'catalogScanParts', 'finishScanUi'];
const esc = s => String(s ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
const tick = () => new Promise(resolve => setImmediate(resolve));

// ---------- showPluginModal ----------
function modalHarness(plugin, settingsValue, events) {
  const els = new Map();
  const $ = sel => { if (!els.has(sel)) els.set(sel, element({ sel, value: '' })); return els.get(sel); };
  const root = element({ querySelector: $, querySelectorAll: () => [] });
  const ref = { vendors: [{ name: 'Acme' }, { name: 'B&B' }], types: [{ name: 'effect', description: 'FX' }, { name: 'synth', description: 'Makes <sound>' }],
    categories: [{ slug: 'eq', name: 'EQ', description: 'Equalizer' }, { slug: 'comp', name: 'Comp', description: '' }] };
  const record = name => (...a) => { events.push([name, ...plain(a)]); };
  const ctx = load(file, {
    PM_TABS: [['general', 'General'], ['categories', 'Categories'], ['links', 'Links'], ['files', 'Files'], ['research', 'AI research'], ['actions', 'Actions']],
    pmTab: 'general', pmDirty: false, pmCatSel: null, _refCache: null,
    api: async (url, opts) => {
      events.push(['api', url, opts ? plain(opts) : null]);
      if (url === `/api/plugins/${plugin.id}`) { if (opts?.method === 'PATCH' && ctx.failSave) throw new Error('nope'); return opts ? {} : plugin; }
      if (url === '/api/categories') return { slug: 'new-cat' };
      if (url.endsWith('/research') && !opts) return null;
      return {};
    },
    settings: () => (settingsValue instanceof Error ? Promise.reject(settingsValue) : Promise.resolve(settingsValue)),
    loadReference: async () => { events.push(['loadReference']); ctx._refCache = ref; },
    escHtml: esc, fmtSize: n => `${n}B`, statusBadge: s => `[status:${s}]`, actionStatusBadge: a => `[action:${a.reason}]`,
    pictureHtml: (p, cls) => `[pic:${p.id}:${cls}:${!!p.has_image}]`, pluginPictureUrl: (id, v) => `/img/${id}/${v}`,
    storeIcon: p => `[store:${p.id}]`, vendorCell: p => `[vendor:${p.vendor}]`, bitBadge: p => `[bit:${p.bitness}]`, flCloudBadge: p => (p.fl_cloud ? '[cloud]' : ''),
    linkInputsHtml: ([f]) => `<input data-field="${f.field}" value="${f.value || ''}" data-none="${f.none}" data-flag="${f.flag}">`,
    pathActions: path => `[path:${path}]`,
    confirmDialog: async () => ctx.confirmed, closeModal: record('closeModal'), toast: record('toast'), handleActionError: e => events.push(['error', e.message]),
    proposeAction: record('propose'), refresh: record('refresh'), pickAgent: async () => ctx.agent, renderResearchPanel: record('research'),
    loadEfOthers: async id => { events.push(['loadEfOthers', id]); }, saveEfOthers: async id => { events.push(['saveEfOthers', id]); },
    setupLinkControls: p => events.push(['setupLinkControls', p.id]), setupHostControls: p => events.push(['setupHostControls', p.id]),
    showVendorWarnTooltip() {}, positionTooltip() {}, hideTooltip() {}, setTimeout: fn => fn(),
    document: { getElementById: id => (id === 'modal-root' ? root : null), querySelector: () => null },
    confirmed: true, agent: 'codex', failSave: false,
  }, ['showPluginModal'], helpers);
  return { ctx, root, $, els };
}

const fullPlugin = {
  id: 7, name: 'Big <Synth>', vendor: 'Acme', vendor_source: 'manual', vendor_note: 'Note <1>', vendor_status_note: 'Gone', format: 'VST3', bitness: 64,
  plugin_type: 'synth', version: '1.2', size_bytes: 2048, size_shared_with: 3, status: 'ok', has_image: true, host_path: 'C:\\P\\b.vst3',
  description_es: 'Hola', store_url: 'https://s', kvr_url: '', no_kvr: true, equipboard_url: '', link_group: 4,
  categories: [{ slug: 'eq', source: 'heuristic' }, { slug: 'comp', source: 'manual' }],
  linked: [{ name: 'Big', format: 'VST2', bitness: 64, host_path: 'C:\\a.dll' }, { name: 'Big32', format: 'VST2', bitness: 32, host_path: 'C:\\b.dll' }, { name: 'Big?', format: 'CLAP', host_path: 'C:\\c' }],
};
const minimalPlugin = { id: 8, name: 'Tiny', format: 'CLAP', status: 'broken', status_reason: 'crash <x>', action_status: { reason: 'pending move' },
  plugin_type: 'weird', has_image: false, size_bytes: 0, fl_cloud: true, no_store: true, categories: [], linked: [] };

async function testPluginModal() {
  const cases = [
    ['full + FL Studio', fullPlugin, { fl_studio_installed: true }, {}, '05f978ccc5bfd0d8'],
    ['minimal + pinned + no FL', minimalPlugin, {}, { tab: 'files' }, 'f4055768e7626209'],
    ['busy + FL Studio', { ...minimalPlugin, fl_cloud: false, plugin_type: null }, { fl_studio_installed: true }, { tab: 'nope' }, 'e7bdc35c45860afd'],
    ['settings fail', { ...fullPlugin, size_shared_with: 1, version: '', status: 'missing', action_status: { reason: 'r' } }, new Error('x'), {}, '4a93b4931dec1ff0'],
  ];
  for (const [label, plugin, settings, opts, expected] of cases) {
    const events = [];
    const { ctx, root } = modalHarness(plugin, settings, events);
    await ctx.showPluginModal(plugin.id, opts);
    pin(`modal html ${label}`, digest([root.innerHTML]), expected);
    // Sheet state the modal leaves behind.
    assert.equal(ctx.pmDirty, false);
    assert.deepEqual([...ctx.pmCatSel], (plugin.categories || []).map(c => c.slug));
    assert.equal(ctx.pmTab, opts.tab === 'nope' ? 'general' : (opts.tab || 'general'));
    assert.deepEqual(events.filter(e => ['setupLinkControls', 'setupHostControls', 'loadEfOthers'].includes(e[0])).map(e => e[0]), ['loadEfOthers', 'setupLinkControls', 'setupHostControls']);
  }
  // Readable spot checks of the same HTML.
  let events = [];
  let h = modalHarness(fullPlugin, { fl_studio_installed: true }, events);
  await h.ctx.showPluginModal(7);
  let html = h.root.innerHTML;
  assert.match(html, /<li>Big <span class="muted">VST2 x64<\/span>/); assert.match(html, /Big32 <span class="muted">VST2 x86/); assert.match(html, /Big\? <span class="muted">CLAP<\/span>/);
  assert.match(html, /<dt>Size<\/dt><dd>2048B \(its Waves bundle, shared by 3 plugins\)/); assert.match(html, /id="modal-fl-cloud" >Mark</);
  assert.match(html, /<option value="synth" title="Makes &lt;sound&gt;" selected>Synth<\/option>/); assert(!html.includes('Not set'));
  assert.match(html, /<span class="tag">manual<\/span>/); assert.match(html, /id="ef-store-url" data-field="store_url"/); assert.match(html, /data-none="true" data-flag="no_kvr"/);
  assert(!html.includes('pm-general-facts')); assert.match(html, /unlink-btn/);
  events = []; h = modalHarness(minimalPlugin, {}, events);
  await h.ctx.showPluginModal(8);
  html = h.root.innerHTML;
  assert.match(html, /<option value="" selected>Not set<\/option>/); assert.match(html, /pm-general-facts/); assert.match(html, /\[status:broken\] crash &lt;x&gt;/);
  assert.match(html, /\[action:pending move\] pending move/); assert(!html.includes('modal-fl-cloud')); assert.match(html, /No vendor/);
  assert.match(html, /id="modal-propose-reorg" disabled title="Unorganizable plugin — must stay at its install path"/);
  assert.match(html, /id="modal-ignore" disabled title="Resolve the pending\/unresolved action first"/);
  assert.match(html, /Not linked to any other copy/); assert(!html.includes('unlink-btn'));

  // Wiring: save, revert, research, FL cloud, ignore, fast-add, close.
  events = []; h = modalHarness(fullPlugin, { fl_studio_installed: true }, events);
  await h.ctx.showPluginModal(7, { focus: '#ef-name' });
  const { $, ctx } = h;
  Object.assign($('#ef-name'), { value: ' New ' }); $('#ef-vendor').value = ' '; $('#ef-store-url').value = ' https://x '; $('#ef-kvr-url').value = '';
  $('#ef-equipboard-url').value = 'e'; $('[data-flag="no_store"]').checked = true; $('#ef-type').value = 'effect'; $('#ef-description-es').value = ' d ';
  events.length = 0; await $('#ef-save').onclick(); await tick(); await tick();
  assert.deepEqual(events.map(e => e[0] === 'api' ? [e[1], e[2]?.method ?? null] : e[0]), [['/api/plugins/7', 'PATCH'], 'saveEfOthers', ['/api/plugins/7/categories', 'PUT'], 'toast', 'refresh', ['/api/plugins/7', null], ['/api/plugins/7/research', null], 'loadEfOthers', 'setupLinkControls', 'setupHostControls']);
  assert.deepEqual(JSON.parse(events[0][2].body), { name: 'New', vendor: null, store_url: 'https://x', kvr_url: null, equipboard_url: 'e', no_store: true, no_kvr: false, no_equipboard: false, plugin_type: 'effect', description_es: 'd' });
  assert.deepEqual(JSON.parse(events[2][2].body), { slugs: ['eq', 'comp'] });
  ctx.failSave = true; events.length = 0; await $('#ef-save').onclick();
  assert.deepEqual(events, [['api', '/api/plugins/7', events[0][2]], ['toast', 'nope', true]]); assert.equal($('#ef-save').disabled, false); assert.equal($('#ef-save').textContent, 'Save changes');
  ctx.failSave = false;
  events.length = 0; await $('#modal-fl-cloud').onclick();
  assert.deepEqual(events.map(e => e[0]), ['api', 'toast', 'closeModal', 'refresh']); assert.deepEqual(JSON.parse(events[0][2].body), { enabled: true });
  ctx.confirmed = false; events.length = 0; await $('#modal-ignore').onclick(); assert.deepEqual(events, []);
  ctx.confirmed = true; await $('#modal-ignore').onclick(); assert.deepEqual(events.map(e => e[0] === 'api' ? e[1] : e[0]), ['/api/plugins/7/ignore', 'toast', 'closeModal', 'refresh']);
  $('#modal-propose-reorg').onclick(); $('#modal-propose-quarantine').onclick();
  assert.deepEqual(events.slice(-2), [['propose', 7, 'reorganize', 'Move into a "Acme" subfolder'], ['propose', 7, 'quarantine', 'Manually flagged for quarantine from plugin detail']]);
  ctx.agent = null; events.length = 0; await $('#modal-research').onclick(); assert.deepEqual(events, []); assert.equal($('#modal-research').textContent, 'Researching… (can take a couple of minutes)');
  $('#modal-research').isConnected = true; ctx.agent = 'codex'; await $('#modal-research').onclick();
  assert.deepEqual(events.map(e => e[0] === 'api' ? e[1] : e[0]), ['/api/plugins/7/research?agent=codex', 'research']); assert.equal($('#modal-research').textContent, 'Research with AI');
  $('#ef-vendor-fastadd').value = ''; events.length = 0; await $('#ef-vendor-fastadd-btn').onclick(); assert.deepEqual(events, []);
  $('#ef-vendor-fastadd').value = ' Neu '; await $('#ef-vendor-fastadd-btn').onclick();
  assert.equal($('#ef-vendor').value, 'Neu'); assert.equal($('#ef-save').disabled, false); assert.equal($('#pm-dirty').textContent, 'Unsaved changes'); assert.equal(ctx.pmDirty, true);
  $('#ef-cat-fastadd-name').value = 'n'; $('#ef-cat-fastadd-desc').value = ''; events.length = 0; await $('#ef-cat-fastadd-btn').onclick();
  assert.deepEqual(events, [['toast', 'A category needs a name and a description.', true]]);
  $('#ef-cat-fastadd-desc').value = 'd'; await $('#ef-cat-fastadd-btn').onclick(); assert(ctx.pmCatSel.has('new-cat'));
  // Closing with unsaved changes asks first; the backdrop only closes on itself.
  ctx.confirmed = false; events.length = 0; await $('#modal-close').onclick(); assert.deepEqual(events, []);
  ctx.confirmed = true; await $('#modal-close').onclick(); assert.deepEqual(events, [['closeModal']]);
  events.length = 0; $('#modal-backdrop').onclick({ target: { id: 'x' } }); await tick(); assert.deepEqual(events, []);
  events.length = 0; await $('#pm-revert').onclick(); assert(events.some(e => e[0] === 'api' && e[1] === '/api/plugins/7'));
  // Category picker: filter by name / description and ticking.
  $('#ef-cat-filter').value = 'equal'; $('#ef-cat-filter').listeners.input[0]();
  assert.match($('#ef-categories').innerHTML, /class="heuristic" title="Equalizer"/); assert(!$('#ef-categories').innerHTML.includes('Comp'));
  $('#ef-cat-filter').value = 'zzz'; $('#ef-cat-filter').listeners.input[0](); assert.match($('#ef-categories').innerHTML, /No category matches/);
  $('#ef-categories').listeners.change[0]({ target: { closest: () => ({ checked: false, value: 'eq' }) } }); assert(!ctx.pmCatSel.has('eq'));
  $('#ef-categories').listeners.change[0]({ target: { closest: () => null } });
}

// ---------- setupHostControls ----------
function hostHarness(events, history = { items: [] }) {
  const byId = new Map();
  const box = element({ id: 'pm-preview' });
  const document = { getElementById: id => {
    if (id === 'pm-preview') return box;
    if (!new RegExp(`id="${id}"`).test(box.innerHTML || '')) return null;
    if (!byId.has(id)) byId.set(id, element({ id, isConnected: true }));
    return byId.get(id);
  } };
  const record = name => (...a) => { events.push([name, ...plain(a)]); };
  const ctx = load(file, {
    document, escHtml: esc, linkHost: u => `host(${u})`, VEXT: { metadata: { provenance: pic => `prov:${pic.source}` } },
    closeModal: record('closeModal'), navigate: record('navigate'), findPictureOnline: p => events.push(['find', p.id]), openImageSearch: p => events.push(['search', p.id]),
    promptDialog: async () => ctx.url, openPicturePicker: (id, o) => { events.push(['picker', id, o.selected ?? null]); o.onDone(); },
    showPluginModal: record('showPluginModal'), cropDialog: async () => ctx.crop, pluginPictureUrl: (id, v) => `/img/${id}/${v}`,
    api: async (url, opts) => { events.push(['api', url, opts?.method || 'GET']); if (ctx.fail) throw new Error('down'); if (url.endsWith('/history')) return history; return { id: 42, width: 10, height: 20 }; },
    toast: record('toast'), handleActionError: e => events.push(['error', e.message]), loadPictureIndex: record('loadPictureIndex'),
    confirmDialog: async () => ctx.confirmed, reviewPost: async url => { events.push(['reviewPost', url]); if (ctx.fail) throw new Error('down'); },
    url: '', crop: null, fail: false, confirmed: true,
  }, ['setupHostControls'], helpers);
  return { ctx, box, byId, document };
}

async function testHostControls() {
  for (const format of ['FL-NATIVE', 'AAX']) {
    const { ctx, box } = hostHarness([]);
    ctx.setupHostControls({ id: 20, format, hostable: true, host_issue: { retry: true, reason: 'unsupported format' } });
    assert(!box.innerHTML.includes('id="host-playground"'));
    assert(box.innerHTML.includes("Can't be opened in the Playground"));
  }
  for (const format of ['VST2', 'VST3']) {
    const { ctx, box } = hostHarness([]);
    ctx.setupHostControls({ id: 21, format, name: 'FL Studio VSTi', hostable: true });
    assert(box.innerHTML.includes('id="host-playground"'));
  }
  const cases = [
    ['blocked with reason + web picture', { id: 1, hostable: false, host_issue: { reason: 'license <x>' }, has_image: true, picture: { source: 'web', page_url: 'https://p/a', url: 'https://u' } }, 'fb2eb1243f49027d'],
    ['blocked, unknown reason, no picture', { id: 2, hostable: false, picture_candidates: 3 }, 'b5e8ce269c50b785'],
    ['retry with time', { id: 3, hostable: false, host_issue: { reason: 'timeout', retry: true, at: '2026-01-02T03:04:05Z' }, has_image: false }, '4c189f0067b907cf'],
    ['retry without time, local picture', { id: 4, hostable: true, host_issue: { reason: 'r', retry: false }, has_image: true, picture: { source: 'capture' } }, 'cb064574eca3875c'],
    ['playable, picture from web url only', { id: 5, hostable: true, has_image: true, picture: { source: 'web', url: 'https://u/x' }, picture_candidates: 1 }, '7490c625c10ea780'],
    ['playable, no picture', { id: 6, hostable: true, has_image: false }, '8bbc5c5bf8e7447b'],
  ];
  for (const [label, p, expected] of cases) {
    const events = [];
    const { ctx, box } = hostHarness(events);
    ctx.setupHostControls(p);
    pin(`host html ${label}`, digest([box.innerHTML.replace(/Last try [^:]+:/, 'Last try <time>:')]), expected);
    if (p.host_issue?.at) assert(box.innerHTML.includes(`Last try ${esc(new Date(p.host_issue.at).toLocaleString())}: timeout.`));
  }
  // Wiring and the history probe.
  const events = [];
  const { ctx, box, document } = hostHarness(events, { items: [1] });
  const p = { id: 9, name: 'Nine', hostable: true, has_image: true, picture_candidates: 2 };
  ctx.setupHostControls(p);
  assert.match(box.innerHTML, /Open in Playground/); assert.match(box.innerHTML, /Choose picture… \(2\)/); assert(!box.innerHTML.includes('id="pm-find-pic"'));
  await tick();
  assert.equal(document.getElementById('pm-undo-pic').hidden, false);
  events.length = 0; document.getElementById('host-playground').onclick(); assert.deepEqual(events, [['closeModal'], ['navigate', 'playground', { pluginId: 9 }]]);
  events.length = 0; document.getElementById('pm-search-pic').onclick(); assert.deepEqual(events, [['search', 9]]);
  events.length = 0; await document.getElementById('pm-link-pic').onclick(); assert.deepEqual(events, []);
  ctx.url = 'https://img'; await document.getElementById('pm-link-pic').onclick();
  assert.deepEqual(events, [['api', '/api/plugins/9/picture/link', 'POST'], ['picker', 9, 42], ['showPluginModal', 9]]);
  ctx.fail = true; events.length = 0; await document.getElementById('pm-link-pic').onclick(); assert.deepEqual(events.at(-1), ['toast', 'down', true]); ctx.fail = false;
  events.length = 0; await document.getElementById('pm-crop-pic').onclick(); assert.deepEqual(events, []);
  ctx.crop = { x: 1 }; await document.getElementById('pm-crop-pic').onclick();
  assert.deepEqual(events, [['api', '/api/plugins/9/picture/crop', 'POST'], ['toast', 'Picture cropped to 10 × 20.'], ['loadPictureIndex'], ['showPluginModal', 9]]);
  ctx.fail = true; events.length = 0; await document.getElementById('pm-crop-pic').onclick(); assert.deepEqual(events.at(-1), ['error', 'down']); ctx.fail = false;
  ctx.confirmed = false; events.length = 0; await document.getElementById('pm-undo-pic').onclick(); assert.deepEqual(events, []);
  ctx.confirmed = true; await document.getElementById('pm-undo-pic').onclick(); assert.deepEqual(events, [['reviewPost', '/api/plugins/9/picture/undo'], ['loadPictureIndex'], ['showPluginModal', 9]]);
  ctx.fail = true; events.length = 0; await document.getElementById('pm-undo-pic').onclick(); assert.deepEqual(events, [['reviewPost', '/api/plugins/9/picture/undo'], ['error', 'down']]); ctx.fail = false;
  events.length = 0; document.getElementById('pm-choose-pic').onclick(); assert.deepEqual(events, [['picker', 9, null], ['showPluginModal', 9]]);
  // No picture: Find a picture online is offered and wired; no history -> Undo stays hidden.
  const e2 = [];
  const h2 = hostHarness(e2, {});
  h2.ctx.setupHostControls({ id: 10, hostable: false });
  await tick();
  assert.equal(h2.document.getElementById('pm-undo-pic').hidden, true);
  h2.document.getElementById('pm-find-pic').onclick(); assert.deepEqual(e2.at(-1), ['find', 10]);
  assert.equal(h2.document.getElementById('host-playground'), null); assert.equal(h2.document.getElementById('pm-crop-pic'), null);
}

// ---------- renderScanInfo ----------
async function testRenderScanInfo() {
  const last = element(), summary = element();
  const ctx = load(file, {
    scanRunning: false, lastStats: null, stored: null, dash: null, dashFail: false,
    document: { getElementById: id => ({ 'scan-last': last, 'scan-summary': summary })[id] },
    storedScan: () => ctx.stored, timeAgo: d => `ago:${d.toISOString()}`,
    api: async () => { if (ctx.dashFail) throw new Error('old'); if (ctx.flipRunning) ctx.scanRunning = true; return ctx.dash; },
  }, ['renderScanInfo'], helpers);
  const at = '2026-05-01T10:00:00.000Z', when = new Date(at);
  const lastText = `Last scan ${when.toLocaleString()} (ago:${at})`;
  async function run(state) { last.textContent = 'untouched'; summary.textContent = 'untouched'; Object.assign(ctx, { scanRunning: false, flipRunning: false, dashFail: false, lastStats: null, stored: null, dash: null }, state); await ctx.renderScanInfo(); return [last.textContent, summary.textContent]; }
  assert.deepEqual(await run({ scanRunning: true }), ['untouched', 'untouched']);
  assert.deepEqual(await run({ flipRunning: true, dash: { last_scan_at: at } }), ['untouched', 'untouched']);
  const full = { at: '2026-05-01T09:59:30.000Z', found: 12, new: 2, flagged: 1, vendor_filled_installer: 3, vendor_filled_research: 4, category_heuristic_tagged: 5, still_missing_vendor: 6, full: true };
  assert.deepEqual(await run({ dash: { last_scan_at: at }, stored: full, lastStats: { total: 1, flagged: 0 } }),
    [lastText, '12 plugins found · 2 new · 1 flagged · 3 vendors from installers · 4 vendors from research · 5 categories guessed from names · 6 still without a vendor · full C: scan']);
  assert.deepEqual(await run({ dash: { last_scan_at: at }, stored: { at, found: 0, flagged: 0 } }), [lastText, '0 plugins found · 0 flagged']);
  // A stored result over a minute older than the database's scan belongs to another run.
  assert.deepEqual(await run({ dash: { last_scan_at: at }, stored: { ...full, at: '2026-05-01T09:58:59.000Z' }, lastStats: { total: 9, flagged: 2, out_of_scope: 1 } }), [lastText, '9 plugins in the catalog · 2 flagged · 1 out of scope']);
  assert.deepEqual(await run({ dash: { last_scan_at: at }, lastStats: { total: 9, flagged: 2 } }), [lastText, '9 plugins in the catalog · 2 flagged']);
  assert.deepEqual(await run({ dashFail: true, stored: { at, found: 1, flagged: 0 } }), [lastText, '1 plugins found · 0 flagged']);
  assert.deepEqual(await run({ dash: {}, lastStats: { total: 3, flagged: 0 } }), ['When the last scan ran isn\'t known.', '3 plugins in the catalog · 0 flagged']);
  assert.deepEqual(await run({ dash: null }), ['No scan yet. Press Scan to catalog every plugin.', '']);
  assert.deepEqual(await run({ dash: { last_scan_at: 'not a date' }, lastStats: { total: 0, flagged: 0 } }), ['No scan yet. Press Scan to catalog every plugin.', '0 plugins in the catalog · 0 flagged']);
}

// ---------- the Scan button ----------
async function testRescanClick() {
  const events = [];
  const label = element(), btn = element({ querySelector: s => (s === '.scan-btn-label' ? label : null) });
  const els = { 'rescan-btn': btn, 'full-scan-checkbox': element(), 'scan-last': element(), 'scan-summary': element(), 'scan-tab-new': element() };
  let clickHandler = null;
  btn.addEventListener = (type, fn) => { if (type === 'click') clickHandler = fn; };
  let now = 1000;
  class FakeDate extends Date { constructor(...a) { super(...(a.length ? a : [now])); } static now() { return now; } }
  const store = {};
  const ctx = load(file, {
    document: { getElementById: id => els[id], dispatchEvent: e => events.push(['event', plain(e.detail)]) },
    CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init.detail; } }, Date: FakeDate,
    storedScan: () => ctx.prev, localStorage: { setItem: (k, v) => { if (ctx.storageFails) throw new Error('quota'); store[k] = k === 'pa-scan-tab' ? v : JSON.parse(v); } },
    api: async url => { events.push(['api', url]); now += 500; if (ctx.scanError) throw new Error(ctx.scanError); return { ...ctx.summary }; },
    toast: (...a) => events.push(['toast', ...a]), loadStats: async () => { events.push(['loadStats', btn.disabled, label.textContent]); },
    navigate: (...a) => events.push(['navigate', ...plain(a)]), loadSection: (...a) => events.push(['loadSection', ...plain(a)]), renderScanInfo: () => events.push(['renderScanInfo']),
    scanRunning: false, scanTab: 'scan', scanNewestPending: false, activeSection: 'scan', prev: null, summary: null, scanError: '', storageFails: false,
  }, [], helpers);
  vm.runInContext(statement(file, "document.getElementById('rescan-btn').addEventListener('click'"), ctx);
  assert.equal(typeof clickHandler, 'function');
  async function click(state) {
    events.length = 0; for (const k of Object.keys(store)) delete store[k];
    Object.assign(ctx, { scanRunning: false, scanTab: 'scan', scanNewestPending: false, activeSection: 'scan', prev: null, summary: null, scanError: '', storageFails: false }, state);
    els['full-scan-checkbox'].checked = !!state.full;
    const pending = clickHandler();
    const during = { running: ctx.scanRunning, disabled: btn.disabled, busy: btn.attrs['aria-busy'], scanning: btn.classes.has('scanning'), label: label.textContent, last: els['scan-last'].textContent, summary: els['scan-summary'].textContent };
    await pending;
    return { during, events: plain(events), after: { running: ctx.scanRunning, disabled: btn.disabled, busy: btn.attrs['aria-busy'] ?? null, scanning: btn.classes.has('scanning'), label: label.textContent, badge: els['scan-tab-new'].textContent, badgeHidden: els['scan-tab-new'].hidden, scanTab: ctx.scanTab, pending: ctx.scanNewestPending, store: plain(store) } };
  }
  // Success with new plugins while Scan is open; the last full scan's duration ramps the effect.
  let r = await click({ full: true, prev: { ms: 4000, full: true }, summary: { found: 1234, new: 1500, flagged: 2, log: ['x'], per_root: {} } });
  assert.deepEqual(r.during, { running: true, disabled: true, busy: 'true', scanning: true, label: 'Scanning…', last: 'Scanning every known folder, then the whole C: drive. This takes a while.', summary: '' });
  assert.deepEqual(r.events, [['event', { phase: 'start', at: 1000, expectedMs: 4000, full: true }], ['api', '/api/rescan?full_scan=true'],
    ['toast', 'Scan complete: 1234 plugins, 1500 new, 2 flagged.'], ['event', { phase: 'end', ok: true, found: 1234, flagged: 2 }], ['loadStats', false, 'Scan'], ['navigate', 'scan', { tab: 'plugins', newest: true }]]);
  assert.deepEqual(r.after, { running: false, disabled: false, busy: null, scanning: false, label: 'Scan', badge: '1,500 new', badgeHidden: false, scanTab: 'scan', pending: false,
    store: { 'pa-last-scan': { found: 1234, new: 1500, flagged: 2, full: true, at: new FakeDate(1500).toISOString(), ms: 500 } } });
  // New plugins while another section shows: Scan opens on them next time.
  r = await click({ activeSection: 'actions', prev: { ms: 4000, full: true }, summary: { found: 3, new: 1, flagged: 0 } });
  assert.equal(r.events[0][1].expectedMs, 0);
  assert.deepEqual(r.events.slice(-3), [['loadStats', false, 'Scan'], ['loadSection', 'actions', { refresh: true }], ['renderScanInfo']]);
  assert.equal(r.events[2][1], 'Scan complete: 3 plugins, 1 new, 0 flagged.'); assert.equal(r.after.scanTab, 'plugins'); assert.equal(r.after.pending, true); assert.equal(r.after.store['pa-scan-tab'], 'plugins');
  // Nothing new, no active section; storage failing is ignored.
  r = await click({ activeSection: '', storageFails: true, summary: { found: 3, new: 0, flagged: 0 } });
  assert.deepEqual(r.events.slice(-2), [['loadStats', false, 'Scan'], ['renderScanInfo']]); assert.equal(r.after.badge, ''); assert.equal(r.after.badgeHidden, true); assert.equal(r.after.scanTab, 'scan');
  assert.equal(r.events[2][1], 'Scan complete: 3 plugins, 0 flagged.');
  // New plugins but storage fails while another section shows: the tab still switches.
  r = await click({ activeSection: 'scan-other', storageFails: true, summary: { found: 3, new: 2, flagged: 0 } });
  assert.equal(r.after.scanTab, 'plugins'); assert.deepEqual(r.events.slice(-2), [['loadSection', 'scan-other', { refresh: true }], ['renderScanInfo']]);
  // Failure: the end event carries the message, nothing is stored, Scan is still the active section.
  r = await click({ scanError: 'backend down' });
  assert.equal(r.during.last, 'Scanning every known plugin folder…');
  assert.deepEqual(r.events, [['event', { phase: 'start', at: r.events[0][1].at, expectedMs: 0, full: false }], ['api', '/api/rescan?full_scan=false'], ['toast', 'backend down', true],
    ['event', { phase: 'end', ok: false, message: 'backend down' }], ['loadStats', false, 'Scan'], ['loadSection', 'scan', { refresh: true }]]);
  assert.deepEqual(r.after.store, {}); assert.equal(r.after.badgeHidden, true);
}

(async () => {
  await testPluginModal(); await testHostControls(); await testRenderScanInfo(); await testRescanClick();
  console.log('PASS: app.js plugin sheet, host controls, scan info and Scan button characterization');
})().catch(e => { console.error(e); process.exitCode = 1; });
