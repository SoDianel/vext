// Actions > Metadata. Scope previews and eligibility come from the same server definitions as lists.
function metadataPictureProvenance(p) {
  if (!p) return 'No picture';
  if (p.provenance === 'bundle') return 'Carried over from the bundle';
  if (p.provenance === 'layout') return `Same window as ${p.copied_from_name || 'a layout sibling'}`;
  if (p.owner_set) return 'Your choice';
  return { 'vst3-snapshot': 'VST3 snapshot', web: 'From the web', link: 'Your image link' }[p.source] || 'Captured';
}
function metadataMenuIndex(key, current, length) {
  if (key === 'Home') return 0;
  if (key === 'End') return length - 1;
  return (current + (key === 'ArrowUp' ? -1 : 1) + length) % length;
}
function metadataJobItems(job) { return (job.items || []).map(item => ({ ...item, job })); }
function metadataTabIndex(key, current, length) {
  if (key === 'Home') return 0;
  if (key === 'End') return length - 1;
  return (current + (key === 'ArrowRight' ? 1 : -1) + length) % length;
}
function metadataPrimaryRowButtons(k, r, btn) {
  const buttons = [];
  if (r.suggestion) buttons.push(...(k === 'pictures' ? [btn('choose', 'Choose picture…')] : []), btn('apply', 'Apply'), btn('discard', 'Discard'));
  if (k === 'type') buttons.push(btn('settype', 'Effect', 'data-type="effect"'), btn('settype', 'Synth', 'data-type="synth"'));
  else if (k === 'categories') buttons.push(btn('edit', 'Edit categories'));
  else if (k !== 'pictures') buttons.push(btn('manual', 'Enter manually'));
  return buttons;
}
function metadataHasFlValue(k, r) {
  return k === 'vendor' && (r.flags || []).includes('missing') && r.fl_vendor || k === 'type' && r.fl_type && (r.flags || []).some(f => ['missing', 'conflicting'].includes(f));
}

globalThis.createVextMetadata = function (V, H) {
  'use strict';
  const root = document.querySelector('[data-group="metadata"].actions-group');
  const $ = id => document.getElementById(id), esc = V.escHtml;
  const sections = ['vendor', 'type', 'categories', 'links', 'pictures'];
  const titles = { vendor: 'Vendor', vendors: 'Vendors', type: 'Type', categories: 'Categories', links: 'Links', pictures: 'Pictures' };
  const filters = {
    vendor: ['missing', 'ambiguous', 'inferred', 'waiting', 'fl_differs', 'nothing_found', 'manual', 'all'],
    vendors: ['incomplete', 'waiting', 'nothing_found', 'closed', 'all'],
    type: ['missing', 'inferred', 'conflicting', 'fl_knows', 'waiting', 'nothing_found', 'manual', 'all'],
    categories: ['missing', 'inferred', 'nonstandard', 'waiting', 'nothing_found', 'manual', 'all'],
    links: ['missing', 'none_marked', 'waiting', 'nothing_found', 'vendor_closed', 'complete', 'all'],
    pictures: ['missing', 'carried_over', 'duplicate', 'waiting', 'failed', 'cant_open', 'nothing_found', 'manual', 'all'],
  };
  const labels = { missing: 'Missing', ambiguous: 'Ambiguous', inferred: 'Inferred', waiting: 'Suggestion waiting', fl_differs: 'FL disagrees', nothing_found: 'Nothing found', manual: 'Your choices', all: 'All', incomplete: 'Incomplete', closed: 'Closed', conflicting: 'Conflicting', fl_knows: 'FL knows', nonstandard: 'Non-standard', none_marked: 'Marked none', vendor_closed: 'Vendor closed', complete: 'Complete', carried_over: 'Carried over', duplicate: 'Duplicate', failed: 'Capture failed', cant_open: "Can't open here" };
  const defaults = { vendor: ['missing', 'ambiguous', 'inferred', 'waiting', 'fl_differs'], vendors: ['waiting', 'incomplete'], type: ['missing', 'conflicting', 'waiting', 'inferred'], categories: ['missing', 'waiting', 'inferred'], links: ['missing', 'waiting'], pictures: ['carried_over', 'missing', 'waiting'] };
  const verbs = { vendor: ['rescan', 'reanalyze', 'reinvestigate'], vendors: ['reinvestigate'], type: ['rescan', 'reanalyze', 'reinvestigate'], categories: ['rescan', 'reanalyze', 'reinvestigate'], links: ['reinvestigate'], pictures: ['reanalyze', 'reinvestigate', 'recapture'] };
  const targets = { vendor: 'vendor', vendors: 'vendors', type: 'types', categories: 'categories', links: 'links', pictures: 'image' };
  const legacy = { vendor: ['vendor', 'missing'], inferred: ['vendor', 'inferred'], ambiguous: ['vendor', 'ambiguous'], type: ['type', 'missing'], categories: ['categories', 'missing'], links: ['links', 'missing'], picture: ['pictures', 'missing'] };
  const read = (k, d) => { try { return localStorage.getItem(k) || d; } catch { return d; } };
  const store = (k, v) => { try { localStorage.setItem(k, v); } catch { /* optional */ } };
  let section = read('pa-meta-section', ''), vendorView = read('pa-meta-vendor-view', 'plugins');
  const state = {}, hiddenJobs = new Set(), jobStates = new Map();
  let summary = null, activity = {}, timer = null, polling = null, request = 0, fetching = 0, busy = false, stale = [];
  if (!sections.includes(section)) {
    const old = legacy[read('pa-metadata-chip', 'vendor')];
    section = old[0]; store('pa-meta-filter-' + section, old[1]);
  }
  const key = () => section === 'vendor' && vendorView === 'vendors' ? 'vendors' : section;
  const data = (k = key()) => state[k] || (state[k] = { rows: [], counts: {}, picked: new Set(), filter: read('pa-meta-filter-' + k, ''), q: '', sub: {}, sort: 'name', page: 200, anchor: null, anchorOn: true });
  const idOf = r => key() === 'vendors' ? r.vendor : r.id;
  const rowId = r => key() === 'vendors' ? String(r.vendor) : String(r.id);
  const visible = () => data().rows.filter(r => `${r.name || r.vendor} ${r.vendor || ''} ${r.host_path || ''}`.toLowerCase().includes(data().q.trim().toLowerCase()));
  const post = (url, body = {}) => V.api(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const nameVerb = (verb, k = key()) => ({ rescan: 'Re-scan', reanalyze: k === 'pictures' ? 'Check pictures' : 'Re-analyze', picture_check: 'Check pictures', waves_repair: 'Remove carried-over pictures', capture: 'Capture pictures', investigate: k === 'pictures' ? 'Find new online' : 'Investigate new', reinvestigate: k === 'pictures' ? 'Find online again' : 'Re-investigate', recapture: 'Re-capture' })[verb];
  const scope = kind => {
    if (kind === 'ids') return { kind: 'ids', ids: [...data().picked].map(x => key() === 'vendors' ? x : +x) };
    if (kind === 'filter') return { kind, filter: data().filter, q: data().q, sub: data().sub };
    return { kind: 'section' };
  };
  const one = id => ({ kind: 'ids', ids: [key() === 'vendors' ? id : +id] });
  const isOpen = () => V.currentSection() === 'actions' && root.classList.contains('active');

  function setSummary(s) {
    summary = s;
    const focusedSection = document.activeElement?.dataset.section;
    const focusedView = document.activeElement?.dataset.view;
    $('metadata-sections').innerHTML = sections.map(k => `<button role="tab" data-section="${k}" aria-selected="${k === section}" class="${k === section ? 'active' : ''}">${titles[k]} <span class="seg-count" data-count="${k}">${s?.sections?.[k]?.attention ?? ''}</span>${s?.sections?.[k]?.waiting ? '<span aria-label="Suggestions waiting"> •</span>' : ''}</button>`).join('');
    $('metadata-vendor-view').hidden = section !== 'vendor';
    $('metadata-vendor-view').innerHTML = ['plugins', 'vendors'].map(v => {
      const title = v === 'plugins' ? 'Plugins' : `Vendors (${s?.sections?.vendors?.attention ?? 0})`;
      return `<button role="tab" data-view="${v}" aria-selected="${vendorView === v}" class="${vendorView === v ? 'active' : ''}">${title}</button>`;
    }).join('');
    const n = s?.waves_repair?.carried_over || 0;
    $('metadata-banner').innerHTML = section === 'pictures' && n ? `<div class="metadata-repair"><strong>${n} Waves plugins show a picture carried over from their bundle.</strong><p>Re-capture each plugin's window, review the pictures, or remove the copies. Replaced pictures are backed up for Undo.</p><div class="actions-row"><button data-meta="repair-capture">Re-capture them (${n})</button><button data-meta="repair-review">Review them</button><button data-meta="repair-remove">Remove these pictures…</button></div></div>` : '';
    if (focusedSection) $('metadata-sections').querySelector(`[data-section="${focusedSection}"]`)?.focus();
    if (focusedView) $('metadata-vendor-view').querySelector(`[data-view="${focusedView}"]`)?.focus();
  }
  function renderFilters() {
    const s = data();
    const focused = document.activeElement === $('metadata-filter-select');
    const options = filters[key()].map(f => `<option value="${f}" ${s.filter === f ? 'selected' : ''}>${labels[f]} (${s.counts[f] == null ? '…' : s.counts[f]})</option>`).join('');
    $('metadata-filters').innerHTML = `<select id="metadata-filter-select" data-filter-select aria-label="Status filter">${options}</select>`;
    const hints = { vendor: 'Read, verify or edit who makes each plugin. AI answers wait for your review.', vendors: 'Vendor websites and status are shared by all their plugins.', type: 'Review effect and synth types, their source and any disagreement with FL Studio or categories.', categories: 'Review categories from the file, the VEXT catalog, other formats or name guesses.', links: 'Review official store, KVR and Equipboard pages. “None” means a page was searched for and not found.', pictures: 'Capture each plugin’s own window or find pictures online. Replacements and removals keep backups for Undo.' };
    $('metadata-hint').textContent = hints[key()];
    if (focused) $('metadata-filter-select')?.focus();
  }
  function renderToolbar() {
    const s = data(), k = key(), rows = visible(), waiting = rows.filter(r => r.suggestion).length;
    let secondary = null;
    if (k === 'links') secondary = ['link', [['any', 'Any link'], ['store', 'Store'], ['kvr', 'KVR'], ['equipboard', 'Equipboard']]];
    else if (k === 'pictures') secondary = ['source', [['any', 'Any source'], ['captured', 'Captured'], ['snapshot', 'VST3 snapshot'], ['web', 'From the web'], ['owner', 'Your choice'], ['layout', 'Shared layout'], ['carried', 'Carried over']]];
    let select = '';
    if (secondary) {
      const label = secondary[0] === 'source' ? 'Picture source' : 'Link site';
      const options = secondary[1].map(([v, l]) => `<option value="${v}" ${s.sub[secondary[0]] === v ? 'selected' : ''}>${l}</option>`).join('');
      select = `<select data-sub="${secondary[0]}" aria-label="${label}">${options}</select>`;
    }
    const localBusy = (activity.local || []).some(j => j.running || j.state === 'running');
    const flCount = rows.filter(r => k === 'vendor' ? (r.flags || []).includes('missing') && r.fl_vendor : k === 'type' && r.fl_type && (r.flags || []).some(f => ['missing', 'conflicting'].includes(f))).length;
    const sortOptions = [['name', 'Name'], ['vendor', 'Vendor'], ['format', 'Format'], ['investigated', 'Last investigated'], ['waiting', 'Waiting first']].map(([v, l]) => `<option value="${v}" ${s.sort === v ? 'selected' : ''}>${l}</option>`).join('');
    const verbButtons = verbs[k].map(v => `<button data-verb="${v}" aria-haspopup="menu" aria-expanded="false" ${busy || (localBusy && ['rescan', 'reanalyze'].includes(v)) ? 'disabled' : ''}>${nameVerb(v)} ▾</button>`).join('');
    const flDisabled = flCount ? '' : 'disabled';
    const useFlButton = ['vendor', 'type'].includes(k) ? `<button data-meta="use-fl" ${flDisabled}>Use FL Studio’s ${titles[k].toLowerCase()} (${flCount})</button>` : '';
    $('metadata-toolbar').innerHTML = `<div class="metadata-search"><input type="search" data-meta-search placeholder="Search this list…" value="${esc(s.q)}" aria-label="Search this list">${select}<select data-meta-sort aria-label="Sort metadata">${sortOptions}</select><span class="badge muted" data-listed>${rows.length} listed</span></div>
      <div class="metadata-actions"><label class="metadata-master"><input type="checkbox" data-master aria-label="Select every plugin listed"> <span data-selected></span></label><button data-meta="clear">Clear</button>
      <div class="metadata-wide-verbs">${verbButtons}</div>
      <button class="metadata-narrow-verbs" data-redo aria-haspopup="menu" aria-expanded="false">Re-do ▾</button>
      ${useFlButton}
      ${k === 'vendor' && s.filter === 'inferred' ? '<button data-meta="confirm-inferred">Confirm all as they are</button>' : ''}
      ${k === 'pictures' ? '<button data-meta="capture-missing">Capture missing</button>' : ''}
      <select data-meta-chunk aria-label="How many new items to investigate">${H.chunkOptions(H.chunkPref(k))}</select><button data-meta="new">${k === 'pictures' ? 'Find new online' : 'Investigate new with AI'}</button>
      <button data-meta="apply" ${waiting ? '' : 'disabled'}>${k === 'pictures' ? 'Apply chosen pictures' : 'Apply waiting'} (${waiting})</button><button data-meta="discard" ${waiting ? '' : 'disabled'}>Discard waiting</button></div>`;
    selectionChanged();
  }
  function metadataVendorDetails(r) {
    const note = r.vendor_note ? ` · ${esc(r.vendor_note)}` : '';
    const flVendor = r.fl_vendor && r.fl_vendor !== r.vendor ? ` · FL Studio says: ${esc(r.fl_vendor)}` : '';
    return `<div>${esc(r.vendor || 'Unknown vendor')}${note}${flVendor}</div>`;
  }

  function metadataTypeDetails(r) {
    const flType = r.fl_type ? ` · FL Studio: ${esc(r.fl_type)}` : '';
    return `<div>${esc(r.plugin_type || 'unknown')}${flType}</div>`;
  }

  function metadataCategoriesDetails(r) {
    const categories = (r.categories || []).map(c => `<span class="tag ${['heuristic', 'propagated'].includes(c.source) ? 'heuristic' : ''}" title="${esc(c.source || '')}">${esc(c.name || c.slug || c)}</span>`).join(' ') || 'No categories';
    return `<div>${categories}</div>`;
  }

  function metadataPictureDetails(r) {
    const picture = r.has_picture ? `<img src="${esc(H.pluginPictureUrl(r.id, 'thumb', r.picture?.stamp))}" alt="Current picture of ${esc(r.name)}" loading="lazy">` : '<span>No picture</span>';
    const hostIssue = r.host_issue ? `<div class="path">Can't open here: ${esc(r.host_issue.reason)}</div>` : '';
    const captureIssue = r.picture_capture?.ok === false ? `<div class="path">Capture failed: ${esc(r.picture_capture.reason || '')}</div>` : '';
    return `<div class="metadata-picture">${picture}<span class="tag ${r.picture?.provenance === 'bundle' ? 'warn' : ''}">${esc(metadataPictureProvenance(r.picture))}</span></div>${hostIssue}${captureIssue}`;
  }

  function metadataRowDetails(k, r) {
    let source = '';
    if (k === 'vendor') source = { manual: 'Your edit', inferred: 'Inferred', moduleinfo: 'From the file', vst3_factory: 'From the file', binary: 'From the file', installer: 'From the installer', default: 'Set by format' }[r.vendor_source] || '';
    else if (k === 'type') source = { manual: 'Your choice', moduleinfo: 'From the file', vst3_factory: 'From the file', fl_folder: 'From FL’s folder', root_default: 'Folder default', categories: 'From its categories' }[r.plugin_type_basis] || '';
    let details = `<div class="path">${esc(r.host_path)}</div>`;
    if (source) details += `<span class="tag">${source}</span> `;
    if (k === 'vendor') details += metadataVendorDetails(r);
    if (k === 'type') details += metadataTypeDetails(r);
    if (k === 'categories') details += metadataCategoriesDetails(r);
    if (k === 'links') details += `<div>${H.linkChips(r)}</div>`;
    if (k === 'pictures') details += metadataPictureDetails(r);
    return details;
  }

  function metadataRowSuggestion(k, r) {
    let suggestion = '';
    if (r.suggestion) {
      if (k === 'pictures') suggestion = H.pictureCandidatesHtml(r);
      else {
        suggestion = H.reviewSuggestionHtml(k, r);
        if (k === 'links' && Object.keys(r.suggestion.changed || {}).length) {
          const changedLinks = Object.entries(r.suggestion.changed).map(([f, u]) => `${esc(f.replace('_url', ''))}: ${esc(u)}`).join(' · ');
          suggestion += `<div class="path">Changed links: ${changedLinks}</div>`;
        }
      }
    }
    return suggestion;
  }

  function metadataRowButtons(k, r) {
    const btn = (act, label, extra = '') => `<button data-act="${act}" data-id="${r.id}" ${extra}>${label}</button>`;
    const buttons = metadataPrimaryRowButtons(k, r, btn);
    if (k === 'vendor' && (r.flags || []).includes('inferred')) buttons.push(btn('confirm', `Confirm ${esc(r.vendor)}`));
    if (metadataHasFlValue(k, r)) buttons.push(btn('use-fl', 'Use FL Studio?s value'));
    if (k === 'pictures' && !r.host_issue) buttons.push(btn('recapture', r.has_picture ? 'Re-capture' : 'Capture'));
    if (k === 'pictures' && r.history) buttons.push(btn('undo', 'Undo picture change'));
    buttons.push(btn('reinvestigate', k === 'pictures' ? 'Find online again' : 'Investigate again'), btn('details', 'Details'), H.rowMenuBtn(r.id));
    return buttons.join('');
  }

  function rowHtml(r) {
    const k = key(), id = rowId(r), pick = `<input class="review-pick" type="checkbox" data-meta-pick="${esc(id)}" aria-label="Select ${esc(r.name || r.vendor)}" ${data().picked.has(id) ? 'checked' : ''}>`;
    if (k === 'vendors') {
      return H.vendorSiteRowHtml(r.suggestion ? { ...r.suggestion, vendor: r.vendor, current: r, plugins: r.plugins } : r, r.suggestion ? 'pending' : 'missing')
        .replace('class="candidate-card"', `class="candidate-card metadata-row" tabindex="0" data-meta-id="${esc(id)}"`).replace('<span class="review-row-mark">', pick + '<span class="review-row-mark">');
    }
    const cfg = H.reviewConfig(k === 'pictures' ? 'picture' : k);
    const badges = [r.quarantined ? 'In quarantine' : '', r.status === 'ok' ? '' : r.status].filter(Boolean).map(x => `<span class="badge warn">${esc(x)}</span>`).join(' ');
    const details = metadataRowDetails(k, r);
    const suggestion = metadataRowSuggestion(k, r);
    const buttons = metadataRowButtons(k, r);
    const investigated = r.investigated_at && !r.suggestion ? `<div class="path">Investigated ${esc(H.shortDate(r.investigated_at))}: nothing more found.</div>` : '';
    return `<div class="candidate-card metadata-row ${k === 'pictures' ? 'pic-row' : ''}" tabindex="0" data-meta-id="${id}" data-plugin-id="${r.id}" data-row-id="${r.id}" data-row-target="${targets[k]}"><div class="info">${pick}<span class="review-row-mark"></span>${H.storeIcon(r)}<strong>${esc(r.name)}</strong> <span class="badge">${esc(r.format)}</span> ${badges}${details}${investigated}${suggestion}${k === 'pictures' ? '' : H.manualFormHtml(cfg, r)}<div class="review-row-error" hidden></div></div><div class="actions-inline">${buttons}</div></div>`;
  }
  function selectionChanged() {
    const s = data(), rows = visible(), allowed = new Set(rows.map(rowId));
    for (const id of s.picked) if (!allowed.has(id)) s.picked.delete(id);
    root.querySelectorAll('[data-meta-pick]').forEach(b => { b.checked = s.picked.has(b.dataset.metaPick); });
    const master = root.querySelector('[data-master]');
    if (master) { master.checked = rows.length > 0 && s.picked.size === rows.length; master.indeterminate = !!s.picked.size && !master.checked; master.setAttribute('aria-checked', master.indeterminate ? 'mixed' : String(master.checked)); }
    const text = root.querySelector('[data-selected]'); if (text) text.textContent = `${s.picked.size} selected`;
    const listed = root.querySelector('[data-listed]'); if (listed) listed.textContent = `${rows.length} listed`;
    const waiting = rows.filter(r => r.suggestion).length;
    const apply = root.querySelector('[data-meta="apply"]'), discard = root.querySelector('[data-meta="discard"]');
    if (apply) { apply.disabled = !waiting; apply.textContent = `${key() === 'pictures' ? 'Apply chosen pictures' : 'Apply waiting'} (${waiting})`; }
    if (discard) discard.disabled = !waiting;
  }
  function renderList() {
    const rows = visible(), s = data();
    if (rows.length) {
      const more = rows.length > s.page ? '<button data-meta="more">Show 200 more</button>' : '';
      $('metadata-list').innerHTML = rows.slice(0, s.page).map(rowHtml).join('') + more;
    } else {
      let empty = 'Nothing here.';
      if (s.q) empty = 'No plugin matches that search.';
      else if (s.filter === 'waiting') empty = 'No answers waiting.';
      else if (s.filter === 'carried_over') empty = 'No Waves plugin shows its bundle’s picture any more.';
      $('metadata-list').innerHTML = `<div class="empty-state">${empty}</div>`;
    }
    selectionChanged(); paintActivity();
  }
  function applyMetadataLoadParams(params) {
    if (legacy[params.chip]) { [section, params.filter] = legacy[params.chip]; vendorView = 'plugins'; }
    if (sections.includes(params.section)) section = params.section;
    if (params.section === 'vendor' && params.filter && params.view !== 'vendors') vendorView = 'plugins';
    if (params.view === 'vendors' || params.view === 'plugins') vendorView = params.view;
    if (params.section === 'vendors') { section = 'vendor'; vendorView = 'vendors'; }
  }

  async function load(params = {}) {
    applyMetadataLoadParams(params);
    store('pa-meta-section', section); store('pa-meta-vendor-view', vendorView);
    const k = key(), s = data();
    if (params.filter && filters[k].includes(params.filter)) s.filter = params.filter;
    if (params.q !== undefined) s.q = params.q;
    const mine = ++request;
    fetching++;
    if (!s.loaded) $('metadata-list').innerHTML = '<div class="empty-state">Loading…</div>';
    try {
      const query = new URLSearchParams({ filter: s.filter || 'all', sort: s.sort, limit: '0', ...s.sub });
      const result = await V.api(`/api/metadata/${k}?${query}`);
      if (mine !== request) return;
      if (!s.loaded && !params.filter && (!s.filter || !result.counts[s.filter])) {
        s.filter = defaults[k].find(f => result.counts[f] > 0) || 'all';
        if (s.filter !== result.filter) return load({ filter: s.filter });
      }
      s.filter = result.filter; s.rows = result.rows; s.counts = result.counts; s.loaded = true;
      store('pa-meta-filter-' + k, s.filter);
      setSummary(summary); renderFilters(); renderToolbar(); renderList(); poll();
    } catch (e) { V.handleActionError(e); } finally { fetching--; }
  }
  function chooseRange(id, on, shift) {
    const s = data(), ids = visible().map(rowId), a = ids.indexOf(s.anchor), b = ids.indexOf(id);
    if (shift && a >= 0 && b >= 0) ids.slice(Math.min(a, b), Math.max(a, b) + 1).forEach(x => s.anchorOn ? s.picked.add(x) : s.picked.delete(x));
    else { on ? s.picked.add(id) : s.picked.delete(id); s.anchor = id; s.anchorOn = on; }
    selectionChanged();
  }
  function closeMenu() { const menu = $('metadata-menu'); if (menu) { const back = menu._trigger; menu.remove(); back?.setAttribute('aria-expanded', 'false'); back?.focus(); } }
  function menu(btn, entries) {
    closeMenu(); const el = document.createElement('div'); el.id = 'metadata-menu'; el.className = 'cm metadata-menu'; el.setAttribute('role', 'menu'); el._trigger = btn;
    el.innerHTML = entries.map((x, i) => `<button role="menuitem" class="cm-item" data-menu-i="${i}" ${x.disabled ? 'disabled' : ''}>${esc(x.label)}</button>`).join('');
    document.body.appendChild(el); btn.setAttribute('aria-expanded', 'true');
    const rect = btn.getBoundingClientRect(); el.style.left = `${Math.max(8, Math.min(rect.left, innerWidth - el.offsetWidth - 8))}px`; el.style.top = `${Math.min(rect.bottom + 4, innerHeight - el.offsetHeight - 8)}px`;
    el.addEventListener('click', e => { const item = e.target.closest('[data-menu-i]'); if (item) { const run = entries[+item.dataset.menuI].run; closeMenu(); run(); } });
    el.addEventListener('keydown', e => { const items = [...el.querySelectorAll('button:not(:disabled)')], n = items.indexOf(document.activeElement); if (e.key === 'Escape') closeMenu(); else if (['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(e.key)) { e.preventDefault(); items[metadataMenuIndex(e.key, n, items.length)]?.focus(); } });
    el.querySelector('button:not(:disabled)')?.focus();
  }
  function verbMenu(btn, verb) {
    menu(btn, [{ label: `Selected (${data().picked.size})`, disabled: !data().picked.size, run: () => run(verb, scope('ids')) }, { label: `Everything listed (${visible().length})`, run: () => run(verb, scope('filter')) }, { label: `Everything in ${titles[key()]} (${data().counts.all || 0})`, run: () => run(verb, scope('section')) }]);
  }
  function confirmPreview(body, preview, resolve) {
      const host = $('confirm-root'), back = document.activeElement;
      let pending = false, generation = 0;
      const text = () => {
        if (['reinvestigate', 'investigate'].includes(body.verb)) return `At most ${preview.ai_calls_max} AI calls. Each answer waits for your review.${key() === 'pictures' ? ' VEXT reads the store and KVR pages first.' : ''}`;
        if (body.verb === 'recapture') return 'VEXT opens each plugin and replaces its picture. Windows may flash. Replaced pictures are backed up for Undo. No AI.';
        if (body.verb === 'rescan') return 'Read the files again, then recompute derived metadata. Your own edits are kept. No AI.';
        return 'Recompute locally derived metadata. Your own edits are kept. No AI.';
      };
      const draw = () => {
        const skipped = (preview.skipped || []).map(x => `${x.count} skipped: ${esc(x.reason)}`).join(' · ');
        let manual = '';
        if (['reinvestigate', 'recapture'].includes(body.verb)) {
          const label = key() === 'pictures' ? 'pictures you chose' : 'my own edits';
          const more = preview.optional?.include_manual ? ` (${preview.optional.include_manual} more)` : '';
          manual = `<label class="check"><input type="checkbox" data-confirm-manual ${body.options.include_manual ? 'checked' : ''}>Include ${label}${more}</label>`;
        }
        const shareChecked = body.options.share_layouts === false ? '' : 'checked';
        const share = body.verb === 'recapture' ? `<label class="check"><input type="checkbox" data-confirm-share ${shareChecked}>Use one capture for Mono and Stereo versions of the same Waves plugin (${preview.waves?.layout_shared || 0} captures saved)</label><p class="hint">Waves plugins are captured one at a time.</p>` : '';
        host.innerHTML = `<div class="modal-backdrop" id="confirm-backdrop"><div class="modal metadata-confirm" role="dialog" aria-modal="true" aria-labelledby="metadata-confirm-title"><h2 id="metadata-confirm-title">${nameVerb(body.verb)} ${preview.eligible} ${key() === 'vendors' ? 'vendors' : 'plugins'}?</h2><p>${text()}</p><p>${skipped}</p><p class="hint">First: ${(preview.names || []).map(esc).join(', ')}</p>${manual}${share}<div class="actions-row"><button data-confirm-cancel>Cancel</button><button class="primary" data-confirm-ok ${!preview.eligible || pending ? 'disabled' : ''}>${nameVerb(body.verb)} ${preview.eligible}</button></div></div></div>`;
        host.querySelector('[data-confirm-cancel]').onclick = () => finish(false);
        host.querySelector('[data-confirm-ok]').onclick = () => finish(true);
        host.firstElementChild.onclick = e => { if (e.target === host.firstElementChild) finish(false); };
        host.querySelectorAll('input').forEach(input => input.onchange = updatePreview.bind(null, input));
        host.querySelector('[data-confirm-ok]').focus();
      };
      async function updatePreview(input) {
          if (input.dataset.confirmManual === undefined) body.options.share_layouts = input.checked; else body.options.include_manual = input.checked;
          const mine = ++generation; pending = true; host.querySelector('[data-confirm-ok]').disabled = true;
          try { const next = await post('/api/metadata/preview', body); if (mine !== generation) { return; } preview = next; pending = false; draw(); } catch (e) { V.handleActionError(e); finish(false); }
      }
      const onKey = e => { if (e.key === 'Escape') { e.preventDefault(); finish(false); } };
      const finish = result => { generation++; host.innerHTML = ''; document.removeEventListener('keydown', onKey); back?.focus(); resolve(result); };
      document.addEventListener('keydown', onKey); draw();
  }
  async function confirmScope(body) {
    const preview = await post('/api/metadata/preview', body);
    return new Promise(resolve => confirmPreview(body, preview, resolve));
  }
  async function run(verb, targetScope, options = {}) {
    if (busy) { return; } busy = true; renderToolbar();
    const body = { section: key(), verb, scope: targetScope, sub: { ...data().sub }, options: { share_layouts: true, ...options } };
    try {
      if (!await confirmScope(body)) return;
      if (['reinvestigate', 'investigate'].includes(verb)) { body.agent = await V.pickAgent({ noAi: key() === 'pictures' }); if (body.agent === null) return; }
      const result = await post('/api/metadata/run', body);
      for (const job of result.jobs || []) jobStates.set(job.id, true);
      const queued = result.jobs?.map(j => `${j.queued} queued`).join(', ') || nameVerb(verb);
      V.toast(`Started ${queued}.`); await poll();
    } catch (e) { V.handleActionError(e); } finally { busy = false; renderToolbar(); }
  }
  async function applyOrDiscard(act, rows) {
    const k = key(); rows = rows.filter(r => r.suggestion); if (!rows.length) return;
    const manual = rows.some(r => {
      if (k === 'vendor') return r.vendor_source === 'manual';
      if (k === 'type') return r.plugin_type_source === 'manual';
      if (k === 'categories') return (r.categories || []).some(c => c.source === 'manual');
      return k === 'pictures' ? r.picture?.owner_set : false;
    });
    if (!await V.confirmDialog(`${act === 'apply' ? 'Apply' : 'Discard'} ${rows.length} waiting ${k === 'pictures' ? 'pictures' : 'answers'}?${act === 'apply' && manual ? '\nThis replaces your own edits. Replaced pictures are kept as backups for Undo.' : ''}\nNo AI cost.`)) return;
    const replaceLinks = act === 'apply' && k === 'links' && rows.some(r => Object.keys(r.suggestion.changed || {}).length) ? await V.confirmDialog('Also replace the changed links? Cancel keeps existing links and only fills missing ones.') : false;
    const result = await post(`/api/metadata/${k}/${act}`, { scope: { kind: 'ids', ids: rows.map(idOf) }, overwrite_manual: manual, replace_links: replaceLinks, choices: k === 'pictures' ? H.pictureChoices(rows) : undefined, siblings: true });
    const skipped = result.skipped?.length ? ` ${result.skipped.length} skipped.` : '';
    V.toast(`${act === 'apply' ? 'Applied' : 'Discarded'} ${result.applied ?? result.discarded ?? rows.length}.${skipped}`);
    await changed(k === 'pictures');
  }
  async function changed(picture = false) { await load({ filter: data().filter }); H.loadStats(); if (picture) { H.loadPictureIndex(); await checkStale(); } }
  function metadataRowActionRoute(act, r, btn) {
    if (['reinvestigate', 'recapture', 'rescan', 'reanalyze'].includes(act) || act === 'investigate') return { handled: true, value: run(act === 'investigate' ? 'reinvestigate' : act, one(idOf(r))) };
    if (act === 'details') return { handled: true, value: V.showPluginModal(r.id) };
    if (act === 'edit') return { handled: true, value: H.openPluginEditor(r.id) };
    if (act === 'manual') return { handled: true, value: H.toggleManualForm(btn.closest('.candidate-card')) };
    if (act === 'apply' || act === 'discard') return { handled: true, value: applyOrDiscard(act, [r]) };
    if (act === 'choose') return { handled: true, value: V.openPicturePicker(r.id, { selected: H.chosenCandidate(r)?.id, onDone: () => changed(true) }) };
    if (act === 'pick') { H.setPictureChoice(r.id, +btn.dataset.sid); renderList(); return { handled: true, value: undefined }; }
    if (act === 'zoom') return { handled: true, value: H.zoomCandidate(r, +btn.dataset.sid) };
    return { handled: false };
  }

  async function saveMetadataManual(r, btn) {
    const form = btn.closest('.manual-edit'), body = {};
    form.querySelectorAll('[data-field]').forEach(i => { body[i.dataset.field] = i.value.trim(); });
    form.querySelectorAll('[data-flag]').forEach(i => { body[i.dataset.flag] = i.checked; });
    if (key() === 'vendors') { await post('/api/reference/vendors', { ...body, name: r.vendor }); await V.api(`/api/vendor-suggestions/${encodeURIComponent(r.vendor)}`, { method: 'DELETE' }); }
    else await V.api(`/api/plugins/${r.id}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  }

  async function rowAction(e, btn) {
    const r = data().rows.find(x => rowId(x) === (btn.dataset.vendor || String(btn.dataset.id))), act = btn.dataset.act || btn.dataset.siteAct;
    if (!r) return;
    const routed = metadataRowActionRoute(act, r, btn);
    if (routed.handled) return routed.value;
    if (act === 'undo') { if (await V.confirmDialog(`Undo the last picture change for ${r.name}? The current picture is also backed up.`)) { await post(`/api/plugins/${r.id}/picture/undo`); await changed(true); } return; }
    if (act === 'use-fl') { await useFl(one(r.id)); return; }
    if (act === 'confirm') await post('/api/review/inferred_vendor/confirm', { ids: [r.id] });
    if (act === 'settype') await V.api(`/api/plugins/${r.id}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ plugin_type: btn.dataset.type }) });
    if (act === 'save-manual') await saveMetadataManual(r, btn);
    await changed();
  }
  async function useFl(sc) { if (await V.confirmDialog(`Use FL Studio’s ${titles[key()].toLowerCase()} for these plugins? Your own edits are kept. No AI.`)) { const r = await post(`/api/metadata/${key()}/use-fl`, { scope: sc, sub: data().sub }); V.toast(`Applied ${r.applied}.`); await changed(); } }
  async function investigateNew() {
    const k = key(), pending = visible().filter(r => !r.suggestion && !r.investigated_at && (k === 'vendors' || (r.flags || []).some(f => ['missing', 'ambiguous', 'inferred'].includes(f))));
    const n = H.chunkPref(k), rows = n ? pending.slice(0, n) : pending;
    if (!rows.length) { V.toast('Nothing new to investigate here. Use Re-investigate to retry existing values or previous searches.'); return; }
    await run('investigate', { kind: 'ids', ids: rows.map(idOf) });
  }
  function jobs() {
    const ai = activity.ai?.batches || [], local = activity.local || [], capture = activity.capture;
    return [...ai.map(j => ({ ...j, kind: 'ai' })), ...local.map(j => ({ ...j, kind: 'local' })), ...(capture?.id ? [{ ...capture, kind: 'capture', section: 'pictures' }] : [])];
  }
  function concerns(j) { return j.section === key() || j.section === section || (j.kind === 'capture' && key() === 'pictures') || (j.kind === 'ai' && (j.target === targets[key()] || key() === 'vendor' && j.target === 'confirm_vendor')); }
  function paintActivity() {
    const openDetails = new Set([...$('metadata-activity').querySelectorAll('details[open]')].map(d => d.closest('[data-activity-id]')?.dataset.activityId));
    const relevant = jobs().filter(j => concerns(j) && !hiddenJobs.has(j.id));
    const interrupted = (activity.interrupted || []).filter(concerns).filter(j => !hiddenJobs.has(j.id));
    $('metadata-activity').innerHTML = relevant.map(j => {
      const c = j.counts || (j.items || []).reduce((n, i) => { n[i.state] = (n[i.state] || 0) + 1; return n; }, {}), total = j.total || 0, done = (c.done || 0) + (c.failed || 0) + (c.skipped || 0), running = j.running || j.state === 'running';
      const name = nameVerb(j.verb, j.section) || (j.kind === 'ai' ? 'Investigation' : 'Capture pictures');
      const finished = running ? '' : 'Finished · ';
      const status = j.waiting_for_scan ? 'Waiting for the scan in progress…' : `${finished}${done} of ${total} finished · ${c.failed || 0} failed`;
      const button = running ? `<button data-job-stop="${esc(j.id)}" data-kind="${j.kind}">Stop</button>` : `<button data-job-dismiss="${esc(j.id)}">Dismiss</button>`;
      const details = (j.items || []).filter(i => i.error || i.changed?.length || ['failed', 'skipped'].includes(i.state)).map(i => {
        const changes = i.changed?.length ? ` · ${esc(i.changed.join(', '))}` : '';
        return `<p>${esc(i.name || i.id)}: ${esc(i.error || i.reason || i.state)}${changes}</p>`;
      }).join('') || '<p>No errors.</p>';
      return `<div class="metadata-job"><strong>${esc(name)}</strong><span>${status}</span><progress max="${total || 1}" value="${done}"></progress>${button}<details><summary>Details</summary>${details}</details></div>`;
    }).join('') + interrupted.map(j => `<div class="metadata-job"><span>Interrupted by a restart: ${j.remaining} not done.</span><button data-job-resume="${esc(j.id)}">Resume</button><button data-job-dismiss="${esc(j.id)}">Dismiss</button></div>`).join('') + (key() === 'pictures' && stale.length ? `<div class="metadata-job">${stale.length} FL Studio thumbnails show an older picture.<button data-meta="refresh-fl">Update them</button></div>` : '');
    $('metadata-activity').querySelectorAll('.metadata-job').forEach((el, i) => { if (relevant[i]) { el.dataset.activityId = relevant[i].id; const details = el.querySelector('details'); if (details) details.open = openDetails.has(relevant[i].id); } });
    root.querySelectorAll('[data-meta-id]').forEach(el => {
      const id = el.dataset.metaId, inJob = relevant.flatMap(metadataJobItems).find(i => String(i.id) === id && ['queued', 'running'].includes(i.state));
      const mark = el.querySelector('.review-row-mark'); if (mark) { let text = ''; if (inJob) { text = inJob.state === 'running' ? 'Working… ' : 'Queued · '; } mark.textContent = text; }
    });
  }
  async function checkStale() { try { const r = await V.api('/api/fl-database/stale-thumbnails'); stale = r.stale || []; paintActivity(); } catch { /* FL is optional */ } }
  async function poll() {
    clearTimeout(timer); if (polling) return polling;
    polling = (async () => {
      try {
        activity = await V.api('/api/metadata/activity');
        let finished = false;
        for (const j of jobs()) { const running = j.running || j.state === 'running'; if (!running && jobStates.get(j.id) === true) { finished = true; } jobStates.set(j.id, !!running); }
        paintActivity();
        if (finished) { H.loadStats(); if (isOpen() && !fetching) { await load({ filter: data().filter }); if (key() === 'pictures') checkStale(); } }
      } catch { /* retry on the next poll */ }
      finally { polling = null; if (isOpen() || jobs().some(j => j.running || j.state === 'running')) timer = setTimeout(poll, 1200); }
    })(); return polling;
  }
  function openRedoMenu(btn) {
    const localBusy = (activity.local || []).some(j => j.running || j.state === 'running');
    return menu(btn, verbs[key()].map(v => ({
      label: nameVerb(v),
      disabled: busy || (localBusy && ['rescan', 'reanalyze'].includes(v)),
      run: () => verbMenu(btn, v),
    })));
  }

  async function resumeInterruptedJob(jobId) {
    const j = (activity.interrupted || []).find(x => x.id === jobId);
    let note = ' No AI.';
    if (j.kind === 'ai') note = ` At most ${j.remaining} AI calls. Answers wait for review.`;
    else if (j.kind === 'capture') note = ' Plugin windows may flash; pictures replaced are backed up.';
    if (!await V.confirmDialog(`Resume ${j.remaining} unfinished items?${note}`)) return;
    const agent = j.kind === 'ai' ? await V.pickAgent({ noAi: j.section === 'pictures' }) : undefined;
    if (agent === null) return;
    await post(`/api/metadata/jobs/${j.id}/resume`, { agent });
    await poll();
  }

  async function handleJobControlClick(btn) {
    if (btn.dataset.jobStop) {
      if (btn.dataset.kind === 'ai') await post('/api/ai/batch/stop', { id: btn.dataset.jobStop });
      else if (btn.dataset.kind === 'capture') await V.api('/api/pictures/capture', { method: 'DELETE' });
      else await post(`/api/metadata/jobs/${btn.dataset.jobStop}/stop`);
      await poll();
      return true;
    }
    if (btn.dataset.jobDismiss) {
      await V.api(`/api/metadata/jobs/${btn.dataset.jobDismiss}`, { method: 'DELETE' });
      hiddenJobs.add(btn.dataset.jobDismiss);
      paintActivity();
      return true;
    }
    if (btn.dataset.jobResume) {
      await resumeInterruptedJob(btn.dataset.jobResume);
      return true;
    }
    return false;
  }

  async function handleMetaButtonAction(act) {
    const actions = {
      clear: () => { data().picked.clear(); selectionChanged(); },
      more: () => { data().page += 200; renderList(); },
      new: () => investigateNew(),
      apply: () => applyOrDiscard('apply', visible()),
      discard: () => applyOrDiscard('discard', visible()),
      'use-fl': () => useFl(scope('filter')),
      'confirm-inferred': async () => {
        if (await V.confirmDialog(`Confirm ${visible().length} inferred vendors as they are? No AI.`)) {
          await post('/api/review/inferred_vendor/confirm', { ids: visible().map(r => r.id) });
          await changed();
        }
      },
      'capture-missing': () => run('recapture', { kind: 'filter', filter: 'missing', q: data().q, sub: data().sub }),
      'repair-review': () => load({ filter: 'carried_over' }),
      'repair-capture': () => run('recapture', { kind: 'filter', filter: 'carried_over' }),
      'repair-remove': async () => {
        if (await V.confirmDialog(`Remove the carried-over pictures of ${summary?.waves_repair?.carried_over || 0} Waves plugins? Each picture is backed up for Undo. The original bundle picture is kept.`)) {
          await post('/api/pictures/waves-repair', { action: 'remove' });
          await poll();
        }
      },
      'refresh-fl': async () => {
        const r = await post('/api/fl-database/refresh-thumbnails', { plugin_ids: [...new Set(stale.map(x => x.plugin_id))] });
        V.toast(`Updated ${r.updated}, removed ${r.removed}.`);
        await checkStale();
      },
    };
    if (Object.hasOwn(actions, act)) await actions[act]();
  }

  function moveMetadataRowFocus(ids, n, id, keyName, shiftKey) {
    const delta = keyName === 'ArrowDown' ? 1 : -1;
    const next = ids[Math.max(0, Math.min(ids.length - 1, n + delta))];
    if (shiftKey) {
      if (!data().anchor) { data().anchor = id; data().anchorOn = true; }
      chooseRange(next, true, true);
    }
    if (ids.indexOf(next) >= data().page) { data().page += 200; renderList(); }
    [...root.querySelectorAll('[data-meta-id]')].find(el => el.dataset.metaId === next)?.focus();
  }

  root.addEventListener('click', async e => {
    const btn = e.target.closest('button');
    if (e.target.matches('[data-meta-pick]')) { chooseRange(e.target.dataset.metaPick, e.target.checked, e.shiftKey); return; }
    if (!btn) return;
    try {
      if (btn.dataset.section) { vendorView = 'plugins'; return load({ section: btn.dataset.section }); }
      if (btn.dataset.view) return load({ view: btn.dataset.view });
      if (btn.dataset.filter) { data().page = 200; data().picked.clear(); return load({ filter: btn.dataset.filter }); }
      if (btn.dataset.verb) return verbMenu(btn, btn.dataset.verb);
      if (btn.dataset.redo !== undefined) return openRedoMenu(btn);
      if (btn.dataset.act || btn.dataset.siteAct) return await rowAction(e, btn);
      if (await handleJobControlClick(btn)) return;
      await handleMetaButtonAction(btn.dataset.meta);
    } catch (err) { V.handleActionError(err); }
  });
  root.addEventListener('input', e => { if (e.target.dataset.metaSearch !== undefined) { data().q = e.target.value; data().page = 200; renderList(); } });
  root.addEventListener('change', e => {
    if (e.target.dataset.master !== undefined) { if (e.target.checked) { visible().forEach(r => data().picked.add(rowId(r))); } else { data().picked.clear(); } selectionChanged(); }
    if (e.target.dataset.sub) { data().sub[e.target.dataset.sub] = e.target.value; data().loaded = false; load({ filter: data().filter }); }
    if (e.target.dataset.metaSort !== undefined) { data().sort = e.target.value; load({ filter: data().filter }); }
    if (e.target.dataset.metaChunk !== undefined) H.setChunkPref(key(), +e.target.value);
    if (e.target.dataset.filterSelect !== undefined) { data().page = 200; data().picked.clear(); load({ filter: e.target.value }); }
  });
  root.addEventListener('keydown', e => {
    const tab = e.target.closest('[role="tab"]');
    if (tab && ['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) { e.preventDefault(); const tabs = [...tab.parentElement.querySelectorAll('[role="tab"]')], n = tabs.indexOf(tab), to = tabs[metadataTabIndex(e.key, n, tabs.length)]; to.click(); to.focus(); return; }
    if (e.target.closest('input,textarea,select,button,a')) return;
    const row = e.target.closest('[data-meta-id]'); if (!row) return;
    const rows = visible(), ids = rows.map(rowId), id = row.dataset.metaId, n = ids.indexOf(id);
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a') { e.preventDefault(); ids.forEach(x => data().picked.add(x)); selectionChanged(); }
    if (e.key === 'Escape') { data().picked.clear(); selectionChanged(); }
    if (e.key === ' ') { e.preventDefault(); chooseRange(id, !data().picked.has(id), e.shiftKey); }
    if (['ArrowDown', 'ArrowUp'].includes(e.key)) { e.preventDefault(); moveMetadataRowFocus(ids, n, id, e.key, e.shiftKey); }
  });
  document.addEventListener('pointerdown', e => { const menu = $('metadata-menu'); if (menu && !menu.contains(e.target) && menu._trigger !== e.target) closeMenu(); });
  const extra = id => {
    if (!isOpen() || key() === 'vendors') return [];
    return verbs[key()].filter(v => v !== 'reinvestigate' && v !== 'recapture').map(v => ({ label: `${nameVerb(v)} this plugin`, run: () => run(v, one(id)) })).concat(key() === 'pictures' && data().rows.find(r => r.id === +id)?.history ? [{ label: 'Undo last picture change', run: async () => { await post(`/api/plugins/${id}/picture/undo`); await changed(true); } }] : []);
  };
  return { load, poll, setSummary, extra, provenance: metadataPictureProvenance };
};
