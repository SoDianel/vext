// Behavioral characterization tests for the Frontend B Sonar S3776 refactorings:
// app/static/app.js (showPluginModal, setupHostControls, renderScanInfo, rescan click helpers),
// app/static/js/contextmenu.js (onKey),
// app/static/js/metadata.js (root click & keydown handlers + helpers),
// app/static/js/plugin-frame.js (drawControls, poll + helpers),
// app/static/js/fx-scan3d.js (draw + helpers),
// app/static/js/fx.js (flip + helpers),
// app/static/js/scan-wall.js (render + helpers).
const assert = require('node:assert/strict');
const vm = require('node:vm');
const { load, plain } = require('./wave5_vm');
const { recorder, element, statement } = require('./test_wave6_jsmisc_support');

const esc = s => String(s ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');

// ---------------------------------------------------------------------------
// 1. app.js extracted helpers: edge cases & invariants
// ---------------------------------------------------------------------------
function testAppHelpers() {
  const ctx = load('app/static/app.js', {
    escHtml: esc,
    fmtSize: n => `${n}B`,
    statusBadge: s => `[st:${s}]`,
    actionStatusBadge: a => `[act:${a.reason}]`,
    vendorCell: p => `[v:${p.vendor}]`,
    bitBadge: p => (p.bitness ? `[${p.bitness}]` : ''),
    flCloudBadge: p => (p.fl_cloud ? '[flc]' : ''),
    linkHost: u => new URL(u).hostname,
    timeAgo: d => `ago(${d.getUTCFullYear()})`,
    VEXT: { metadata: { provenance: pic => `prov:${pic.source}` } },
    lastStats: { total: 5 },
  }, [
    'pluginModalLinkedHtml', 'pluginModalHeroFactsHtml', 'pluginModalGeneralFactsHtml',
    'pluginModalFlCloudAction', 'pluginModalSubHtml', 'pluginModalUnsetTypeHtml',
    'pluginModalTypeOptionsHtml', 'pluginModalActionsHtml',
    'hostControlButtonsHtml', 'hostPictureNote', 'hostPlayableHtml',
    'lastScanText', 'storedScanParts', 'catalogScanParts',
  ]);

  assert.equal(ctx.pluginModalLinkedHtml({}), '<p class="hint">Not linked to any other copy.</p>');
  assert.match(ctx.pluginModalLinkedHtml({ linked: [{ name: 'A', format: 'VST3', bitness: 32, host_path: 'C:\\a' }] }), /VST3 x86/);
  assert.equal(ctx.pluginModalHeroFactsHtml({}), '');
  assert.match(ctx.pluginModalHeroFactsHtml({ size_bytes: 100, size_shared_with: 2 }), /shared by 2 plugins/);
  assert.equal(ctx.pluginModalGeneralFactsHtml({ status: 'ok' }), '');
  assert.match(ctx.pluginModalGeneralFactsHtml({ status: 'missing', status_reason: 'gone' }), /\[st:missing\] gone/);
  assert.equal(ctx.pluginModalFlCloudAction({}, false, '', () => 'X'), '');
  assert.match(ctx.pluginModalActionsHtml({ fl_cloud: true, action_status: { reason: 'busy' } }, true), /id="modal-fl-cloud" >Unmark</);
  assert.match(ctx.pluginModalActionsHtml({ fl_cloud: false, action_status: { reason: 'busy' } }, true), /id="modal-fl-cloud" disabled>Mark</);
  assert.match(ctx.pluginModalSubHtml({ format: 'CLAP', status: 'ok' }), /No vendor/);
  assert.equal(ctx.pluginModalUnsetTypeHtml({ plugin_type: 'synth' }, [{ name: 'synth' }]), '');
  assert.match(ctx.pluginModalUnsetTypeHtml({ plugin_type: 'other' }, [{ name: 'synth' }]), /Not set/);
  assert.match(ctx.pluginModalTypeOptionsHtml({ plugin_type: 'effect' }, [{ name: 'effect', description: 'D' }]), /selected>Effect</);

  assert.match(ctx.hostControlButtonsHtml({ has_image: false, picture_candidates: 2 }), /Choose picture… \(2\)/);
  assert.match(ctx.hostControlButtonsHtml({ has_image: false }), /Find a picture online/);
  assert(!ctx.hostControlButtonsHtml({ has_image: true }).includes('id="pm-find-pic"'));
  assert.match(ctx.hostPictureNote({ picture: { source: 'web', url: 'https://example.com/a.png' } }), /example\.com/);
  assert.equal(ctx.hostPictureNote({ picture: { source: 'capture' } }), 'prov:capture');
  assert.equal(ctx.hostPictureNote({}), '');
  assert.match(ctx.hostPlayableHtml({ has_image: false }, '[B]', ''), /No picture yet/);
  assert.match(ctx.hostPlayableHtml({ host_issue: { reason: 'err' } }, '[B]', ''), /Last check: err\./);

  assert.match(ctx.lastScanText(new Date('2026-06-01T00:00:00Z')), /ago\(2026\)/);
  assert.equal(ctx.lastScanText(new Date('invalid')), "When the last scan ran isn't known.");
  ctx.lastStats = { total: 0 };
  assert.equal(ctx.lastScanText(null), 'No scan yet. Press Scan to catalog every plugin.');
  assert.deepEqual(plain(ctx.storedScanParts({ found: 4, flagged: 1, full: true })), ['4 plugins found', '1 flagged', 'full C: scan']);
  assert.deepEqual(plain(ctx.catalogScanParts(null)), []);
  assert.deepEqual(plain(ctx.catalogScanParts({ total: 3, flagged: 1, out_of_scope: 2 })), ['3 plugins in the catalog', '1 flagged', '2 out of scope']);
}

// ---------------------------------------------------------------------------
// 2. contextmenu.js onKey: navigation, wrapping, prototype-key safety
// ---------------------------------------------------------------------------
function testContextMenuOnKey() {
  const focused = [], activated = [], closed = [];
  const items = ['Alpha', 'Beta', 'Gamma'].map(textContent => ({ textContent, focus: () => focused.push(textContent) }));
  const ctx = load('app/static/js/contextmenu.js', {
    menu: { classList: { contains: () => false } },
    items,
    document: { activeElement: items[0] },
    focusItem: i => focused.push(i),
    activate: el => activated.push(el.textContent),
    close: x => closed.push(x),
  }, ['onKey'], ['focusByInitial']);

  const sendKey = (key, extra = {}) => {
    const e = { key, preventDefault() { this.prevented = true; }, stopPropagation() { this.stopped = true; }, ...extra };
    ctx.onKey(e);
    return e;
  };

  // ArrowDown / ArrowUp from index 0, -1, and middle
  ctx.document.activeElement = {};
  assert(sendKey('ArrowDown').prevented); assert.equal(focused.pop(), 0);
  assert(sendKey('ArrowUp').prevented); assert.equal(focused.pop(), -1);
  ctx.document.activeElement = items[0];
  assert(sendKey('ArrowUp').prevented); assert.equal(focused.pop(), -1);
  ctx.document.activeElement = items[2];
  assert(sendKey('ArrowUp').prevented); assert.equal(focused.pop(), 1);
  assert(sendKey('ArrowDown').prevented); assert.equal(focused.pop(), 3);
  assert(sendKey('PageUp').prevented); assert.equal(focused.pop(), 0);
  assert(sendKey('PageDown').prevented); assert.equal(focused.pop(), -1);

  // Space activates active item, does nothing when activeElement not in items
  ctx.document.activeElement = items[1];
  assert(sendKey(' ').prevented); assert.deepEqual(activated, ['Beta']);
  ctx.document.activeElement = {};
  assert(sendKey('Enter').prevented); assert.deepEqual(activated, ['Beta']);

  // Prototype property names must NOT trigger navigation or preventDefault
  for (const protoKey of ['toString', 'constructor', '__proto__', 'valueOf']) {
    const e = sendKey(protoKey);
    assert.equal(!!e.prevented, false, `proto key ${protoKey} must be ignored`);
    assert.equal(!!e.stopped, false);
  }
  // Modifiers disable type-ahead
  assert.equal(!!sendKey('g', { altKey: true }).prevented, false);
  assert.equal(!!sendKey('g', { metaKey: true }).prevented, false);
  // Plain type-ahead jumps to matching item
  ctx.document.activeElement = items[0];
  assert(sendKey('g').prevented); assert.equal(focused.pop(), 'Gamma');
}

// ---------------------------------------------------------------------------
// 3. metadata.js click & keydown listeners + extracted helpers
// ---------------------------------------------------------------------------
async function testMetadataListeners() {
  const calls = [];
  const state = { picked: new Set(['1']), page: 200, q: 'abc', sub: { link: 'store' }, filter: 'missing', anchor: null, anchorOn: true };
  const rows = Array.from({ length: 205 }, (_, i) => ({ id: i + 1, name: `P${i + 1}` }));
  const rowEls = rows.map(r => element({ dataset: { metaId: String(r.id) }, focus() { calls.push(['focus', r.id]); } }));
  const rootListeners = {};
  const root = element({
    addEventListener: (type, fn) => { rootListeners[type] = fn; },
    querySelectorAll: sel => (sel === '[data-meta-id]' ? rowEls : []),
  });
  const ctx = load('app/static/js/metadata.js', {
    root,
    vendorView: 'vendors',
    busy: false,
    summary: { waves_repair: { carried_over: 4 } },
    stale: [{ plugin_id: 10 }, { plugin_id: 10 }, { plugin_id: 11 }],
    activity: {
      local: [{ id: 'l1', running: true }],
      interrupted: [
        { id: 'j-ai', kind: 'ai', section: 'pictures', remaining: 3 },
        { id: 'j-cap', kind: 'capture', section: 'pictures', remaining: 2 },
        { id: 'j-loc', kind: 'local', section: 'vendor', remaining: 5 },
      ],
    },
    hiddenJobs: new Set(),
    verbs: { vendor: ['rescan', 'reanalyze', 'reinvestigate'] },
    key: () => 'vendor',
    data: () => state,
    rowId: r => String(r.id),
    visible: () => rows,
    scope: kind => ({ kind }),
    nameVerb: v => `V:${v}`,
    load: async p => calls.push(['load', plain(p)]),
    verbMenu: (b, v) => calls.push(['verbMenu', v]),
    menu: (b, items) => { calls.push(['menu', items.map(x => [x.label, x.disabled])]); ctx._lastMenu = items; },
    rowAction: async (e, b) => calls.push(['rowAction', b.dataset.act || b.dataset.siteAct]),
    post: async (u, body) => { calls.push(['post', u, body ? plain(body) : null]); return { updated: 2, removed: 1 }; },
    poll: async () => calls.push(['poll']),
    paintActivity: () => calls.push(['paintActivity']),
    selectionChanged: () => calls.push(['selectionChanged']),
    renderList: () => calls.push(['renderList']),
    investigateNew: async () => calls.push(['investigateNew']),
    applyOrDiscard: async (act, list) => calls.push(['applyOrDiscard', act, list.length]),
    useFl: async sc => calls.push(['useFl', sc]),
    changed: async () => calls.push(['changed']),
    run: async (v, sc) => calls.push(['run', v, plain(sc)]),
    checkStale: async () => calls.push(['checkStale']),
    chooseRange: (...a) => calls.push(['chooseRange', ...a]),
    metadataTabIndex: (k, n, len) => (k === 'Home' ? 0 : k === 'End' ? len - 1 : (n + (k === 'ArrowRight' ? 1 : -1) + len) % len),
    VEXT: {
      api: async (u, o) => calls.push(['api', u, o?.method || 'GET']),
      confirmDialog: async msg => { calls.push(['confirm', msg]); return ctx.confirmOk; },
      pickAgent: async opts => { calls.push(['pickAgent', plain(opts)]); return ctx.agent; },
      toast: msg => calls.push(['toast', msg]),
      handleActionError: err => calls.push(['err', err.message]),
    },
    confirmOk: true,
    agent: 'codex',
  }, ['openRedoMenu', 'resumeInterruptedJob', 'handleJobControlClick', 'handleMetaButtonAction', 'moveMetadataRowFocus']);

  vm.runInContext(statement('app/static/js/metadata.js', "root.addEventListener('click', async e => {"), ctx);
  vm.runInContext(statement('app/static/js/metadata.js', "root.addEventListener('keydown', e => {"), ctx);

  async function clickBtn(dataset) {
    calls.length = 0;
    const btn = { dataset };
    await rootListeners.click({ target: { matches: () => false, closest: s => (s === 'button' ? btn : null) } });
    return plain(calls);
  }

  // Section, view, filter, verb, redo, rowAction
  await clickBtn({ section: 'type' });
  assert.equal(ctx.vendorView, 'plugins');
  assert.deepEqual(plain(calls), [['load', { section: 'type' }]]);
  assert.deepEqual(await clickBtn({ view: 'vendors' }), [['load', { view: 'vendors' }]]);
  state.page = 400; state.picked.add('9');
  assert.deepEqual(await clickBtn({ filter: 'all' }), [['load', { filter: 'all' }]]);
  assert.equal(state.page, 200); assert.equal(state.picked.size, 0);
  assert.deepEqual(await clickBtn({ verb: 'rescan' }), [['verbMenu', 'rescan']]);
  assert.deepEqual(await clickBtn({ redo: '' }), [['menu', [['V:rescan', true], ['V:reanalyze', true], ['V:reinvestigate', false]]]]);
  assert.deepEqual(await clickBtn({ siteAct: 'save-manual' }), [['rowAction', 'save-manual']]);

  // Job stop (ai, capture, local), dismiss, resume (ai cancel/accept, capture, local, confirm cancel)
  assert.deepEqual(await clickBtn({ jobStop: 'a1', kind: 'ai' }), [['post', '/api/ai/batch/stop', { id: 'a1' }], ['poll']]);
  assert.deepEqual(await clickBtn({ jobStop: 'c1', kind: 'capture' }), [['api', '/api/pictures/capture', 'DELETE'], ['poll']]);
  assert.deepEqual(await clickBtn({ jobStop: 'l1', kind: 'local' }), [['post', '/api/metadata/jobs/l1/stop', null], ['poll']]);
  assert.deepEqual(await clickBtn({ jobDismiss: 'd1' }), [['api', '/api/metadata/jobs/d1', 'DELETE'], ['paintActivity']]);
  assert(ctx.hiddenJobs.has('d1'));

  ctx.confirmOk = false;
  assert.equal((await clickBtn({ jobResume: 'j-ai' })).length, 1);
  ctx.confirmOk = true; ctx.agent = null;
  assert.deepEqual((await clickBtn({ jobResume: 'j-ai' })).map(x => x[0]), ['confirm', 'pickAgent']);
  ctx.agent = 'codex';
  let res = await clickBtn({ jobResume: 'j-ai' });
  assert.match(res[0][1], /At most 3 AI calls/);
  assert.deepEqual(res[1], ['pickAgent', { noAi: true }]);
  assert.deepEqual(res[2], ['post', '/api/metadata/jobs/j-ai/resume', { agent: 'codex' }]);
  res = await clickBtn({ jobResume: 'j-cap' });
  assert.match(res[0][1], /Plugin windows may flash/);
  assert.deepEqual(res[1], ['post', '/api/metadata/jobs/j-cap/resume', {}]);
  res = await clickBtn({ jobResume: 'j-loc' });
  assert.match(res[0][1], /No AI\./);

  // Meta toolbar & banner actions + prototype safety
  state.picked.add('1');
  assert.deepEqual(await clickBtn({ meta: 'clear' }), [['selectionChanged']]); assert.equal(state.picked.size, 0);
  assert.deepEqual(await clickBtn({ meta: 'more' }), [['renderList']]); assert.equal(state.page, 400);
  assert.deepEqual(await clickBtn({ meta: 'new' }), [['investigateNew']]);
  assert.deepEqual(await clickBtn({ meta: 'apply' }), [['applyOrDiscard', 'apply', 205]]);
  assert.deepEqual(await clickBtn({ meta: 'discard' }), [['applyOrDiscard', 'discard', 205]]);
  assert.deepEqual(await clickBtn({ meta: 'use-fl' }), [['useFl', { kind: 'filter' }]]);
  assert.deepEqual((await clickBtn({ meta: 'confirm-inferred' })).map(x => x[0]), ['confirm', 'post', 'changed']);
  assert.deepEqual(await clickBtn({ meta: 'capture-missing' }), [['run', 'recapture', { kind: 'filter', filter: 'missing', q: 'abc', sub: { link: 'store' } }]]);
  assert.deepEqual(await clickBtn({ meta: 'repair-review' }), [['load', { filter: 'carried_over' }]]);
  assert.deepEqual(await clickBtn({ meta: 'repair-capture' }), [['run', 'recapture', { kind: 'filter', filter: 'carried_over' }]]);
  assert.deepEqual((await clickBtn({ meta: 'repair-remove' })).map(x => x[0]), ['confirm', 'post', 'poll']);
  res = await clickBtn({ meta: 'refresh-fl' });
  assert.deepEqual(res[0], ['post', '/api/fl-database/refresh-thumbnails', { plugin_ids: [10, 11] }]);
  assert.deepEqual(res[1], ['toast', 'Updated 2, removed 1.']);
  assert.deepEqual(await clickBtn({ meta: 'toString' }), []);

  // Keydown: tab navigation, Ctrl+A, Escape, Space, Shift+ArrowDown & auto-pagination
  calls.length = 0;
  const tabClicks = [];
  const tabs = [0, 1, 2].map(i => ({ click: () => tabClicks.push(`click:${i}`), focus: () => tabClicks.push(`focus:${i}`) }));
  tabs.forEach(t => { t.parentElement = { querySelectorAll: () => tabs }; });
  rootListeners.keydown({ key: 'ArrowRight', target: { closest: s => (s === '[role="tab"]' ? tabs[0] : null) }, preventDefault() {} });
  assert.deepEqual(tabClicks, ['click:1', 'focus:1']);

  state.page = 200; state.anchor = null;
  const rowTarget = id => ({ closest: s => (s === '[data-meta-id]' ? { dataset: { metaId: String(id) } } : null) });
  rootListeners.keydown({ key: 'a', ctrlKey: true, target: rowTarget(1), preventDefault() {} });
  assert.equal(state.picked.size, 205);
  rootListeners.keydown({ key: 'Escape', target: rowTarget(1), preventDefault() {} });
  assert.equal(state.picked.size, 0);
  calls.length = 0;
  rootListeners.keydown({ key: ' ', shiftKey: true, target: rowTarget(2), preventDefault() {} });
  assert.deepEqual(plain(calls), [['chooseRange', '2', true, true]]);
  calls.length = 0;
  rootListeners.keydown({ key: 'ArrowDown', shiftKey: true, target: rowTarget(200), preventDefault() {} });
  assert.equal(state.anchor, '200');
  assert.equal(state.page, 400);
  assert.deepEqual(plain(calls), [['chooseRange', '201', true, true], ['renderList'], ['focus', 201]]);
}

// ---------------------------------------------------------------------------
// 4. plugin-frame.js drawControls & poll + extracted helpers
// ---------------------------------------------------------------------------
async function testPluginFrame() {
  const els = {
    'pf-controls': element(),
    'pf-in': element({ dataset: { key: 'in_db' } }),
    'pf-out': element({ dataset: { key: 'out_db' } }),
    'pf-auto': element(),
    'pf-auto-db': element(),
    'pf-bypass': element(),
    'pf-note': element({ className: 'pf-note' }),
    'pf-info': element(),
    'pf-info-text': element(),
    'pf-info-warn': element(),
  };
  const drawnKnobs = [], bypassOverlays = [], notes = [], timers = [];
  let now = 1000;
  const ctx = load('app/static/js/plugin-frame.js', {
    $: id => els[id],
    AUTO_TITLE: 'AUTO',
    dbText: v => (v > 0 ? `+${v.toFixed(1)}` : v.toFixed(1)),
    drawKnob: (el, v) => drawnKnobs.push([el.dataset.key, v]),
    showBypass: on => { ctx.bypassShown = on; bypassOverlays.push(on); },
    note: txt => notes.push(txt),
    api: async url => { ctx._lastUrl = url; if (ctx.failApi) throw new Error('offline'); return ctx.apiResp; },
    hostPath: id => `/host/${id}`,
    setTimeout: (fn, ms) => timers.push(ms),
    performance: { now: () => now },
    document: { hidden: false },
    pluginId: 7,
    polledFor: null,
    closing: false,
    patcher: false,
    hostOpen: true,
    instrument: false,
    bypass: false,
    bypassShown: null,
    bypassHold: 0,
    standing: '',
    knobDrag: null,
    sending: { busy: false },
    gain: { in_db: -3, out_db: 1.5, auto_balance: true, balance_db: 2.0 },
    apiResp: null,
    failApi: false,
    infoKey: '',
    overloads: 0,
  }, ['drawAutoBalance', 'bypassButtonTitle', 'drawControls', 'syncPolledBypass', 'drawInfo', 'applyPollState', 'poll']);

  // drawControls normal effect with auto_balance >= 0.5
  ctx.drawControls();
  assert.equal(els['pf-controls'].classList.contains('is-idle'), false);
  assert.deepEqual(plain(drawnKnobs), [['in_db', -3], ['out_db', 1.5]]);
  assert.equal(els['pf-auto'].disabled, false);
  assert.equal(els['pf-auto-db'].textContent, '+2.0');
  assert.match(els['pf-auto'].title, /Applying \+2\.0 dB now/);
  assert.equal(els['pf-bypass'].disabled, false);
  assert.match(els['pf-bypass'].title, /Bypass: hear the sound/);

  // Small balance_db (< 0.5) hides applied label; instrument without patcher disables bypass
  ctx.gain.balance_db = 0.2;
  ctx.instrument = true;
  ctx.drawControls();
  assert.equal(els['pf-auto-db'].textContent, '');
  assert.equal(els['pf-auto'].title, 'AUTO');
  assert.equal(els['pf-bypass'].disabled, true);
  assert.match(els['pf-bypass'].title, /has no bypass/);

  // Patcher instrument allows mute/unmute bypass, disables auto-balance
  ctx.patcher = true; ctx.bypass = false;
  ctx.drawControls();
  assert.equal(els['pf-auto'].disabled, true);
  assert.match(els['pf-auto'].title, /not available in the patcher/);
  assert.equal(els['pf-bypass'].disabled, false);
  assert.equal(els['pf-bypass'].title, 'Mute instrument');
  ctx.bypass = true;
  ctx.drawControls();
  assert.equal(els['pf-bypass'].title, 'Unmute instrument');

  // poll + bypassHold + standing note + pluginId change
  ctx.patcher = false; ctx.instrument = false; ctx.bypass = true; ctx.bypassHold = 2500; ctx.bypassShown = true;
  ctx.apiResp = { state: 'open', is_instrument: false, bypass: false, gain: { in_db: 0, out_db: 0 }, no_output_note: 'Silent plugin' };
  await ctx.poll();
  assert.equal(ctx.polledFor, 7);
  // First poll for a new pluginId resets bypassHold to 0 so backend state wins
  assert.equal(ctx.bypass, false);
  assert.equal(ctx.standing, 'Silent plugin');
  assert.deepEqual(notes, ['']);
  assert.equal(timers.pop(), 1000);

  // Subsequent poll within bypassHold ignores disagreeing backend bypass
  ctx.bypass = true; ctx.bypassHold = 2500; now = 2000;
  ctx.apiResp = { state: 'open', bypass: false, gain: { in_db: 1, out_db: 2 } };
  await ctx.poll();
  assert.equal(ctx.bypass, true);

  // Once hold expires, backend bypass takes effect and notifies overlay
  now = 2600;
  await ctx.poll();
  assert.equal(ctx.bypass, false);
  assert.equal(bypassOverlays.at(-1), false);

  // While dragging a knob, poll does not clobber local gain
  ctx.knobDrag = { el: els['pf-in'] };
  ctx.gain = { in_db: -10, out_db: 0 };
  ctx.apiResp = { state: 'open', bypass: false, gain: { in_db: 5, out_db: 5 } };
  await ctx.poll();
  assert.equal(ctx.gain.in_db, -10);

  // Hidden document skips API call and reschedules
  ctx._lastUrl = null; ctx.document.hidden = true;
  await ctx.poll();
  assert.equal(ctx._lastUrl, null);
  assert.equal(timers.pop(), 1000);
}

// ---------------------------------------------------------------------------
// 5. fx-scan3d.js draw + helpers (canvas recorder characterization)
// ---------------------------------------------------------------------------
function testFxScan3dDraw() {
  const rec = recorder('s3d');
  const canvas = element({ width: 300, height: 300 });
  const wallMoves = [];
  const N = 4;
  const P = {
    n: N,
    group: new Uint8Array([0, 1, 2, 3]),
    hx: new Float32Array([1, 0, -1, 0.5]),
    hy: new Float32Array([0, 1, 0, 0.5]),
    hz: new Float32Array([0.5, 0, -0.5, 0.7]),
    len: new Float32Array([1.12, 1, 1.12, 1]),
    seed: new Float32Array([0.1, 0.3, 0.5, 0.8]),
    tone: new Uint8Array([0, 1, 0, 1]),
    dim: new Float32Array([1, 1, 1, 1]),
    size: new Float32Array([2.5, 2.2, 2.0, 1.8]),
    jx: new Float32Array([0.2, -0.2, 0.1, -0.1]),
    jy: new Float32Array([-0.1, 0.3, -0.2, 0.2]),
    jz: new Float32Array([0.1, -0.1, 0.2, -0.2]),
  };
  const eye = new Float64Array([1, 0, 0, 0, 1, 0, 0, 0, 1]);
  const ctx = load('app/static/js/fx-scan3d.js', {
    CAM_Z: 9,
    ctx: rec.ctx,
    canvas,
    colors: { dark: true },
    sprites: { a: { __name: 'sa' }, b: { __name: 'sb' }, hi: { __name: 'shi' }, err: { __name: 'serr' } },
    P,
    mAll: [eye, eye, eye, eye],
    groupScale: new Float32Array([1, 1, 1, 1]),
    groupIntro: new Float32Array([1, 1, 1, 1]),
    groupAlpha: new Float32Array([0.9, 0.85, 0.75, 0.65]),
    depthR: new Float32Array([1.6, 1.6, 1.6, 1.6]),
    st: { clock: 1.2, scan: 0.8, press: 0.2, sweepPhase: 0.25, pulse: -1, pulseKind: 1 },
    shellK: 0.9, focal: 400, dpr: 1, sizeK: 1, dotK: 1,
    frames: 0, drawMsTotal: 0,
    pt: new Float64Array(4),
    drawBox: { px: 0, py: 0, size: 0 },
    frameState: { cx: 0, cy: 0, sweepY: 0, shrink: 0, breatheAmt: 0 },
    clamp01: v => Math.max(0, Math.min(1, v)),
    outCubic: t => { t = Math.max(0, Math.min(1, t)); const u = 1 - t; return 1 - u * u * u; },
    performance: { now: () => 10 },
    moveWall: () => wallMoves.push(1),
  }, ['applyPointPulse', 'blitPointSprites', 'drawPoint', 'draw']);

  // Scanning dark mode
  ctx.draw();
  assert.equal(ctx.frames, 1);
  assert.equal(canvas.classList.contains('is-ready'), true);
  assert.equal(wallMoves.length, 1);
  assert(rec.log.some(l => l.includes('globalCompositeOperation="lighter"')));
  assert(rec.log.some(l => l.includes('drawImage(sa,')));
  assert(rec.log.some(l => l.includes('drawImage(sb,')));

  // Finish success pulse (ripple out + hi sprite)
  rec.log.length = 0;
  ctx.colors.dark = false;
  ctx.st.pulse = 0.3; ctx.st.pulseKind = 1;
  ctx.draw();
  assert(rec.log.some(l => l.includes('globalCompositeOperation="source-over"')));
  assert(rec.log.some(l => l.includes('drawImage(shi,')));

  // Finish error pulse (shiver in + err sprite)
  rec.log.length = 0;
  ctx.st.pulse = 0.2; ctx.st.pulseKind = -1;
  ctx.draw();
  assert(rec.log.some(l => l.includes('drawImage(serr,')));

  // Early entrance (k <= 0 skipped)
  rec.log.length = 0;
  ctx.groupIntro.fill(0);
  ctx.draw();
  assert(!rec.log.some(l => l.includes('drawImage(')));
}

// ---------------------------------------------------------------------------
// 6. fx.js flip + extracted helpers
// ---------------------------------------------------------------------------
function testFxFlip() {
  const mkItem = (key, rect) => {
    const anims = [];
    return element({
      dataset: key ? { fxKey: key } : {},
      getBoundingClientRect: () => rect,
      animate: (kf, opt) => { anims.push({ kf, opt }); },
      anims,
    });
  };
  let flashed = 0;
  let motionOn = true;
  const ctx = load('app/static/js/fx.js', {
    LONG_LIST: 150,
    T: { base: 200, slow: 300 },
    EASE: { out: 'ease-out' },
    motion: () => motionOn,
    keyOf: el => el.dataset.fxKey || '',
    clipOf: () => ({ top: 0, left: 0, bottom: 200, right: 400 }),
    inView: (r, c) => r.width > 0 && r.bottom > c.top && r.top < c.bottom && r.right > c.left && r.left < c.right,
    flashMarked: () => flashed++,
  }, ['captureFlipBoxes', 'canEnterFlip', 'animateFlipItem', 'flipDelta', 'animateFlipAfter', 'flip']);

  const aBefore = mkItem('a', { left: 10, top: 10, right: 100, bottom: 40, width: 90 });
  const bBefore = mkItem('b', { left: 10, top: 50, right: 100, bottom: 80, width: 90 });
  const container = element({
    children: [aBefore, bBefore],
    getClientRects: () => [{ width: 400, height: 200 }],
  });
  Object.defineProperty(container, 'childElementCount', { get() { return this.children.length; } });

  // Move 'a' by 40px, keep 'b' within <1px (not animated), add 'c' (enters), add duplicate 'c' (skipped), add offscreen 'd' (skipped)
  const aAfter = mkItem('a', { left: 10, top: 50, right: 100, bottom: 80, width: 90 });
  const bAfter = mkItem('b', { left: 10.4, top: 50.4, right: 100.4, bottom: 80.4, width: 90 });
  const cAfter = mkItem('c', { left: 10, top: 90, right: 100, bottom: 120, width: 90 });
  const cDup = mkItem('c', { left: 10, top: 130, right: 100, bottom: 160, width: 90 });
  const dOff = mkItem('d', { left: 10, top: 300, right: 100, bottom: 330, width: 90 });
  ctx.flip(container, () => { container.children = [aAfter, bAfter, cAfter, cDup, dOff]; });
  assert.equal(aAfter.anims.length, 1);
  assert.equal(aAfter.anims[0].kf[0].transform, 'translate(0px, -40px)');
  assert.equal(bAfter.anims.length, 0);
  assert.equal(cAfter.anims.length, 1);
  assert.equal(cAfter.anims[0].opt.delay, 0);
  assert.equal(cDup.anims.length, 0);
  assert.equal(dOff.anims.length, 0);
  assert.equal(flashed, 1);

  // opts.max counts only items that actually animate (so unmoved 'b' doesn't consume budget)
  const a2 = mkItem('a', { left: 10, top: 100, right: 100, bottom: 130, width: 90 });
  const b2 = mkItem('b', { left: 10, top: 50, right: 100, bottom: 80, width: 90 });
  const e2 = mkItem('e', { left: 10, top: 140, right: 100, bottom: 170, width: 90 });
  container.children = [b2, aBefore];
  ctx.flip(container, () => { container.children = [b2, a2, e2]; }, { max: 1 });
  assert.equal(b2.anims.length, 0);
  assert.equal(a2.anims.length, 1);
  assert.equal(e2.anims.length, 0);

  // Long list (> LONG_LIST) sets fx-fresh and skips per-item animation
  const many = Array.from({ length: 151 }, (_, i) => mkItem(`k${i}`, { left: 0, top: 0, right: 10, bottom: 10, width: 10 }));
  ctx.flip(container, () => { container.children = many; });
  assert.equal(container.classList.contains('fx-fresh'), true);
  assert.equal(many[0].anims.length, 0);

  // Motion off removes fx-fresh and still mutates + flashes
  motionOn = false;
  let mutated = false;
  ctx.flip(container, () => { mutated = true; });
  assert.equal(mutated, true);
  assert.equal(container.classList.contains('fx-fresh'), false);
}

// ---------------------------------------------------------------------------
// 7. scan-wall.js render + extracted helpers
// ---------------------------------------------------------------------------
function testScanWallRender() {
  const rec = recorder('wall');
  const canvas = element({ clientWidth: 400, clientHeight: 260, width: 0, height: 0, getContext: () => rec.ctx });
  const ctx = load('app/static/js/scan-wall.js', {
    canvas,
    ANGLE: (-8 * Math.PI) / 180,
    MIN_PICS: 5,
    shown: true,
    drawnKey: '',
    picsKey: 'k1',
    renderMs: 0,
    pics: [
      { img: { __name: 'wide' }, aspect: 5.0 },
      { img: { __name: 'tall' }, aspect: 0.2 },
      { img: { __name: 'sq' }, aspect: 1.0 },
      { img: { __name: 'std' }, aspect: 1.6 },
      { img: { __name: 'std2' }, aspect: 1.4 },
    ],
    readColors: () => ctx.colors,
    colors: { bg: [242, 244, 243], tone: [169, 146, 125], dark: false },
    rgba: ([r, g, b], a = 1) => `rgba(${r},${g},${b},${a})`,
    performance: { now: () => 5 },
  }, ['tileInBounds', 'drawWallTile', 'drawWallRows', 'render']);

  ctx.render();
  assert.equal(canvas.width, 400);
  assert.equal(canvas.height, 260);
  assert.equal(canvas.classList.contains('is-ready'), true);
  assert(rec.log.some(l => l.includes('drawImage(wide,')));
  assert(rec.log.some(l => l.includes('drawImage(tall,')));
  assert(rec.log.some(l => l.includes('globalCompositeOperation="color"')));
  assert(rec.log.some(l => l.includes('globalAlpha=0.7')));

  // Same key is memoized (no redraw)
  const countAfterFirst = rec.log.length;
  ctx.render();
  assert.equal(rec.log.length, countAfterFirst);

  // Dark theme invalidates key and uses dark alpha weights
  rec.log.length = 0;
  ctx.colors = { bg: [20, 22, 24], tone: [169, 146, 125], dark: true };
  ctx.render();
  assert(rec.log.some(l => l.includes('globalAlpha=0.82')));
  assert(rec.log.some(l => l.includes('globalAlpha=0.72')));

  // Below MIN_PICS clears canvas and removes is-ready
  ctx.pics = ctx.pics.slice(0, 2);
  ctx.picsKey = 'k2';
  ctx.render();
  assert.equal(canvas.width, 0);
  assert.equal(canvas.height, 0);
  assert.equal(canvas.classList.contains('is-ready'), false);
}

(async () => {
  testAppHelpers();
  testContextMenuOnKey();
  await testMetadataListeners();
  await testPluginFrame();
  testFxScan3dDraw();
  testFxFlip();
  testScanWallRender();
  console.log('PASS: Sonar goal frontend B behavioral characterization suite (7 files)');
})().catch(err => { console.error(err); process.exitCode = 1; });
