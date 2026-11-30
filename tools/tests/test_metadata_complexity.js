const assert = require('node:assert/strict');
const { load, plain } = require('./wave5_vm');
const file = 'app/static/js/metadata.js';
const helpers = ['metadataRowDetails', 'metadataVendorDetails', 'metadataTypeDetails', 'metadataCategoriesDetails', 'metadataPictureDetails', 'metadataRowSuggestion', 'metadataRowButtons', 'metadataPrimaryRowButtons', 'metadataHasFlValue', 'applyMetadataLoadParams', 'metadataRowActionRoute', 'saveMetadataManual'];
const esc = s => String(s ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;');
function testRowHtml() {
  let k = 'vendor';
  const c = load(file, { key: () => k, rowId: r => String(k === 'vendors' ? r.vendor : r.id), data: () => ({ picked: new Set(['7']) }), esc,
    targets: { vendor: 'vendor', type: 'types', categories: 'categories', links: 'links', pictures: 'image' },
    H: { reviewConfig: key => ({ key }), vendorSiteRowHtml: (r, state) => `<div class="candidate-card"><span class="review-row-mark">${r.vendor}:${state}:${r.plugins}</span></div>`,
      linkChips: () => 'LINKS', pluginPictureUrl: (id, size, stamp) => `${id}/${size}/${stamp}`,
      pictureCandidatesHtml: () => 'CANDIDATES', reviewSuggestionHtml: () => 'SUGGESTION',
      rowMenuBtn: () => 'MENU', shortDate: s => s, storeIcon: () => 'ICON', manualFormHtml: cfg => `FORM:${cfg.key}` },
  }, ['metadataPictureProvenance', 'rowHtml'], helpers);
  const row = { id: 7, name: '<Synth>', vendor: 'V', format: 'VST3', host_path: '<path>', status: 'ok' };
  let html = c.rowHtml({ ...row, vendor_source: 'manual', vendor_note: '<note>', fl_vendor: 'FL', flags: ['missing', 'inferred'], suggestion: {} });
  assert.match(html, /data-meta-pick="7"[\s\S]+?checked/); assert.match(html, /&lt;Synth>/); assert.match(html, /&lt;path>/);
  assert.match(html, /Your edit/); assert.match(html, /&lt;note>/); assert.match(html, /FL Studio says: FL/);
  for (const act of ['apply', 'discard', 'manual', 'confirm', 'use-fl', 'details']) assert(html.includes(`data-act="${act}"`));
  assert.match(html, /SUGGESTION/); assert(!html.includes('Investigated '));
  k = 'type'; html = c.rowHtml({ ...row, fl_type: 'synth', flags: ['conflicting'], plugin_type_basis: 'manual' });
  assert.match(html, /Your choice/); assert.match(html, /data-type="effect"/); assert.match(html, /data-type="synth"/); assert.match(html, /data-act="use-fl"/);
  html = c.rowHtml({ ...row, fl_type: 'synth', flags: [] }); assert(!html.includes('data-act="use-fl"'));
  k = 'categories'; html = c.rowHtml({ ...row, categories: [{ name: '<C>', source: 'heuristic' }, { slug: 'tag', source: 'manual' }] });
  assert.match(html, /tag heuristic/); assert.match(html, /&lt;C>/); assert.match(html, /data-act="edit"/); assert(!html.includes('data-act="manual"'));
  assert.match(c.rowHtml(row), /No categories/);
  k = 'links'; html = c.rowHtml({ ...row, suggestion: { changed: { store_url: '<url>' } } });
  assert.match(html, /LINKS/); assert.match(html, /Changed links: store: &lt;url>/);
  k = 'pictures'; html = c.rowHtml({ ...row, has_picture: true, picture: { stamp: 's', provenance: 'bundle' }, history: true, suggestion: {} });
  assert.match(html, /src="7\/thumb\/s"/); assert.match(html, /tag warn/); assert.match(html, /Carried over from the bundle/);
  for (const act of ['choose', 'apply', 'discard', 'recapture', 'undo']) assert(html.includes(`data-act="${act}"`));
  assert.match(html, />Re-capture<|>Re-capture<\/button>/); assert.match(html, /CANDIDATES/); assert(!html.includes('FORM:'));
  html = c.rowHtml({ ...row, host_issue: { reason: 'license' }, picture_capture: { ok: false, reason: 'timeout' }, investigated_at: 'yesterday', quarantined: true, status: 'bad' });
  assert.match(html, /No picture/); assert.match(html, /license/); assert.match(html, /Capture failed: timeout/); assert.match(html, /Investigated yesterday/); assert.match(html, /In quarantine/);
  assert(!html.includes('data-act="recapture"'));
  k = 'vendors'; html = c.rowHtml({ vendor: '<Vendor>', plugins: 2, suggestion: { vendor: 'wrong' } });
  assert.match(html, /metadata-row/); assert.match(html, /data-meta-id="&lt;Vendor>"/); assert.match(html, /<Vendor>:pending:2/);
}
async function testLoad() {
  const states = {}, writes = [], paints = [], requests = [], errors = [];
  const c = load(file, { section: 'vendor', vendorView: 'vendors', request: 0, fetching: 0, summary: {},
    key: () => c.section === 'vendor' && c.vendorView === 'vendors' ? 'vendors' : c.section,
    data: () => states[c.key()] || (states[c.key()] = { sort: 'name', sub: {}, rows: [] }),
    store: (...a) => writes.push(a), $: () => ({}), URLSearchParams,
    legacy: { inferred: ['vendor', 'inferred'] }, sections: ['vendor', 'type', 'pictures'],
    filters: { vendor: ['missing', 'inferred', 'all'], vendors: ['incomplete', 'all'], type: ['missing', 'all'], pictures: ['missing', 'all'] },
    defaults: { vendor: ['missing', 'inferred'], vendors: ['incomplete'], type: ['missing'], pictures: ['missing'] },
    setSummary: () => paints.push('summary'), renderFilters: () => paints.push('filters'), renderToolbar: () => paints.push('toolbar'), renderList: () => paints.push('list'), poll: () => paints.push('poll'),
    VEXT: { api: url => new Promise((resolve, reject) => requests.push({ url, resolve, reject })), handleActionError: e => errors.push(e.message) },
  }, ['load'], helpers);
  let pending = c.load({ chip: 'inferred', q: 'needle' });
  assert.equal(c.vendorView, 'plugins'); assert.match(requests[0].url, /vendor\?filter=inferred/); assert.equal(states.vendor.q, 'needle');
  requests.shift().resolve({ filter: 'inferred', rows: [{ id: 1 }], counts: { inferred: 1 } }); await pending;
  assert.equal(c.fetching, 0); assert.equal(states.vendor.loaded, true); assert.equal(paints.length, 5);
  // A late response must not overwrite a newer request's rows or repaint.
  const first = c.load({ filter: 'missing' }), second = c.load({ filter: 'all' });
  requests[1].resolve({ filter: 'all', rows: [{ id: 2 }], counts: {} }); await second;
  requests[0].resolve({ filter: 'missing', rows: [{ id: 99 }], counts: {} }); await first;
  assert.equal(states.vendor.rows[0].id, 2); assert.equal(paints.length, 10); requests.length = 0;
  // First load chooses an attention filter and repeats the server query, with balanced fetching.
  pending = c.load({ section: 'type' }); requests.shift().resolve({ filter: 'all', rows: [], counts: { missing: 3 } });
  await new Promise(resolve => setImmediate(resolve));
  assert.match(requests[0].url, /type\?filter=missing/);
  requests.shift().resolve({ filter: 'missing', rows: [{ id: 3 }], counts: { missing: 3 } }); await pending;
  assert.equal(c.fetching, 0); assert.equal(states.type.filter, 'missing');
  pending = c.load({ section: 'vendors', filter: 'all' }); assert.equal(c.section, 'vendor'); assert.equal(c.vendorView, 'vendors');
  requests.shift().reject(new Error('offline')); await pending; assert.deepEqual(errors, ['offline']); assert.equal(c.fetching, 0);
  assert(writes.some(([key, value]) => key === 'pa-meta-filter-type' && value === 'missing'));
}
async function testRowAction() {
  let k = 'vendor', pickerOptions; const events = [], r = { id: 7, name: 'P', vendor: 'A & B' };
  const record = name => (...args) => { events.push([name, ...plain(args)]); };
  const c = load(file, { key: () => k, data: () => ({ rows: [r] }), rowId: row => String(k === 'vendors' ? row.vendor : row.id), idOf: row => k === 'vendors' ? row.vendor : row.id,
    one: id => ({ kind: 'ids', ids: [id] }), run: record('run'), changed: record('changed'), post: record('post'),
    applyOrDiscard: record('apply'), renderList: record('list'), useFl: record('fl'),
    H: { openPluginEditor: record('editor'), toggleManualForm: record('form'), chosenCandidate: () => ({ id: 22 }), setPictureChoice: record('pick'), zoomCandidate: record('zoom') },
    VEXT: { showPluginModal: record('modal'), openPicturePicker: (id, options) => { pickerOptions = options; record('picker')(id, options); }, confirmDialog: async () => c.confirmed, api: record('api') }, confirmed: true,
  }, ['rowAction'], helpers);
  async function act(act, extra = {}, form = {}) { events.length = 0; await c.rowAction({}, { dataset: { id: '7', act, ...extra }, closest: () => form }); return plain(events); }
  assert.equal((await act('investigate'))[0][1], 'reinvestigate'); assert.equal((await act('recapture'))[0][1], 'recapture');
  assert.deepEqual((await act('details'))[0], ['modal', 7]); assert.deepEqual((await act('edit'))[0], ['editor', 7]);
  assert.equal((await act('manual'))[0][0], 'form'); assert.equal((await act('apply'))[0][0], 'apply');
  await act('choose'); assert.equal(events[0][2].selected, 22); pickerOptions.onDone(); assert.deepEqual(events.at(-1), ['changed', true]);
  await act('pick', { sid: '3' }); assert.deepEqual(events, [['pick', 7, 3], ['list']]);
  assert.deepEqual((await act('zoom', { sid: '3' }))[0], ['zoom', r, 3]);
  c.confirmed = false; assert.deepEqual(await act('undo'), []); c.confirmed = true;
  assert.deepEqual(await act('undo'), [['post', '/api/plugins/7/picture/undo'], ['changed', true]]);
  assert.equal((await act('use-fl'))[0][0], 'fl');
  assert.deepEqual((await act('confirm'))[0], ['post', '/api/review/inferred_vendor/confirm', { ids: [7] }]);
  let calls = await act('settype', { type: 'synth' }); assert.equal(JSON.parse(calls[0][2].body).plugin_type, 'synth'); assert.equal(calls.at(-1)[0], 'changed');
  const form = { querySelectorAll: s => s === '[data-field]' ? [{ dataset: { field: 'site' }, value: '  url  ' }] : [{ dataset: { flag: 'closed' }, checked: true }] };
  calls = await act('save-manual', {}, form); assert.deepEqual(JSON.parse(calls[0][2].body), { site: 'url', closed: true });
  k = 'vendors'; calls = await act('save-manual', { vendor: r.vendor }, form);
  assert.deepEqual(calls[0], ['post', '/api/reference/vendors', { site: 'url', closed: true, name: r.vendor }]);
  assert.equal(calls[1][1], '/api/vendor-suggestions/A%20%26%20B'); assert.equal(calls[1][2].method, 'DELETE');
  events.length = 0; await c.rowAction({}, { dataset: { vendor: 'missing', act: 'details' } }); assert.deepEqual(events, []);
}
(async () => { testRowHtml(); await testLoad(); await testRowAction(); console.log('PASS: metadata rows, request ordering and row action routing'); })().catch(e => { console.error(e); process.exitCode = 1; });
