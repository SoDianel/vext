(() => {
  const V = globalThis.VEXT, esc = V.escHtml;
  let root, inventory, busy = false, dialog, organizer, timer, indexStatus, organizationMessage = '';
  const choices = { Effects: true, Generators: true, mode: 'vendor', pictures: false, size: 128 };
  const sections = () => ['Effects', 'Generators'].filter(s => choices[s]);
  const post = (path, body = {}) => V.api('/api/' + path, { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) });
  const el = id => root.querySelector('#fld-' + id);
  const icon = name => `<svg class="fld-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${{
    refresh: '<path d="M20 8a8 8 0 1 0 .1 8M20 3v5h-5"/>',
    arrow: '<path d="M5 12h14m-5-5 5 5-5 5"/>',
    external: '<path d="M8 5h11v11M19 5 5 19"/>',
    organize: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><path d="M14 15h7m-7 5h7"/>',
    index: '<path d="M5 4h14v16H5zM9 8h6M9 12h6M9 16h3"/>'
  }[name]}</svg>`;
  function result(text) { el('result').textContent = text; }
  function paintBusy() {
    root.querySelectorAll('[data-fld-action]').forEach(b => { b.disabled = busy || (!inventory && ['fld-details','fld-organize'].includes(b.id)) || (b.id === 'fld-reindex' && (indexStatus?.state === 'indexing')); });
    if (organizer?.open) paintOrganizer();
  }
  async function act(fn) {
    if (busy) return;
    busy = true; paintBusy();
    try { await fn(); } catch (e) { result(e.message); if (organizer?.open) organizationMessage = e.message; }
    finally { busy = false; paintBusy(); }
  }
  function mount() {
    root = document.getElementById('fl-database-root');
    root.innerHTML = `<header class="fld-head"><div><h2>FL Database</h2><p class="hint">Organize your plugins in FL Studio.</p></div>
      <div class="fld-controls"><button id="fld-refresh" data-fld-action>${icon('refresh')}Refresh</button><button id="fld-manager" data-fld-action>Plugin Manager${icon('external')}</button></div></header>
      <section class="fld-summary" aria-label="Plugin metrics"><div id="fld-metrics" class="fld-metrics"></div><button id="fld-details" data-fld-action>Details${icon('arrow')}</button></section>
      <div class="fld-sections"><section class="fld-card"><div class="fld-card-head"><span class="fld-tool-icon">${icon('organize')}</span><div><h3>FL Effects / Generators</h3><p class="hint">File your plugins by vendor or category.</p></div></div><div class="fld-card-content"><div class="fld-organization-map" aria-hidden="true"><span>Effects</span><i></i><span>Generators</span></div><p class="hint">Optional VEXT thumbnails. Existing presets preserved.</p></div><button id="fld-organize" class="primary fld-card-action" data-fld-action>Organize plugins${icon('arrow')}</button></section>
      <section class="fld-card"><div class="fld-card-head"><span class="fld-tool-icon">${icon('index')}</span><div><h3>Alphabetical index</h3><p class="hint">Find plugins by name in FL Studio.</p></div></div><div class="fld-card-content"><p id="fld-index" class="fld-index-status" role="status" aria-live="polite">Checking index…</p><p id="fld-index-meta" class="hint"></p>
        </div><button id="fld-reindex" class="fld-card-action" data-fld-action title="Re-index FL plugins">${icon('refresh')}Re-index now</button></section></div>
      <footer class="fld-footer"><span id="fld-root" class="fld-path"></span><button id="fld-script" class="fld-script"></button></footer><p id="fld-result" class="fld-result" role="status" aria-live="polite"></p>`;
    el('manager').onclick = () => act(() => post('fl-database/open-plugin-manager'));
    el('refresh').onclick = () => act(load);
    el('reindex').onclick = () => act(async () => { await post('fl-database/index'); await pollIndex(); });
    el('details').onclick = showDetails;
    el('organize').onclick = showOrganizer;
    el('script').onclick = () => V.navigate('config', {pane: 'daws'});
    paintBusy();
  }
  function makeDialog(className, title, content) {
    const node = document.createElement('dialog');
    node.className = `fld-dialog ${className}`; node.setAttribute('aria-label', title);
    node.innerHTML = `<header class="fld-dialog-head"><h3>${esc(title)}</h3><button data-close aria-label="Close ${esc(title)}">Close <span aria-hidden="true">×</span></button></header>${content}`;
    node.querySelector('[data-close]').onclick = () => node.close();
    node.onclose = () => { node.remove(); if (dialog === node) { dialog = null; } if (organizer === node) { organizer = null; } };
    document.body.appendChild(node);
    return node;
  }
  function showOrganizer() {
    if (!inventory || busy || organizer?.open) return;
    organizer = makeDialog('fld-organizer', 'Organize FL plugins', '<div data-organization></div>');
    organizer.onclick = e => {
      if (e.target.closest('[data-capture]')) { organizer.close(); V.navigate('actions', {group: 'metadata', section: 'pictures', filter: 'missing'}); }
      if (e.target.closest('[data-organize]')) organize();
    };
    organizer.onchange = e => {
      const c = e.target;
      if (c.dataset.section) choices[c.dataset.section] = c.checked;
      if (c.name === 'fld-mode') choices.mode = c.value;
      if (c.name === 'fld-size') choices.size = Number(c.value);
      if (c.id === 'fld-pictures') choices.pictures = c.checked;
      paintOrganizer();
    };
    paintOrganizer(); organizer.showModal();
  }
  function paintOrganizer() {
    if (!organizer) return;
    const disabled = busy ? ' disabled' : '';
    const picked = inventory.installed_entries.filter(r => sections().includes(r.section));
    const available = picked.filter(r => r.vext_picture).length;
    const sample = picked.find(r => r.vext_picture)?.plugin_id;
    const sectionOptionsHtml = ['Effects', 'Generators'].map(s => `<label><input type="checkbox" data-section="${s}"${choices[s] ? ' checked' : ''}${disabled}>${s}</label>`).join('');
    const folderOptionsHtml = [['vendor', 'Vendor'], ['category', 'Category']].map(([key,label]) => `<label><input type="radio" name="fld-mode" value="${key}"${choices.mode === key ? ' checked' : ''}${disabled}>${label}</label>`).join('');
    const captureMissingHtml = available < picked.length ? ` · <button class="fld-text-button" data-capture${disabled}>Capture missing images</button>` : '';

    const thumbnailOptionsHtml = [[64,'Compact'],[128,'Medium'],[256,'Large']].map(([size,label]) => {
      const thumbnailPreviewHtml = sample ? `<img src="${esc(V.API_BASE || '')}/api/plugins/${encodeURIComponent(sample)}/image" alt="${label} thumbnail preview">` : '<span>Thumbnail</span>';
      return `<label class="fld-size-option${choices.size === size ? ' selected' : ''}"><span><input type="radio" name="fld-size" value="${size}"${choices.size === size ? ' checked' : ''}${disabled}>${label}<small>${size} px</small></span><span class="fld-example" style="height:${size / 2 + 20}px">${thumbnailPreviewHtml}</span></label>`;
    }).join('');

    const thumbnailSizesHtml = choices.pictures ? `<fieldset class="fld-size-field"><legend>Thumbnail size</legend><div class="fld-examples">${thumbnailOptionsHtml}</div><p class="hint">Height in pixels. Previews shown at half size; proportions are preserved.</p></fieldset>` : '';
    organizer.querySelector('[data-organization]').innerHTML = `<div class="fld-option-grid"><fieldset><legend>Sections</legend>${sectionOptionsHtml}</fieldset>
      <fieldset><legend>Folder structure</legend>${folderOptionsHtml}</fieldset></div>
      ${choices.mode === 'category' ? '<p class="hint">Plugins with several categories appear in multiple folders.</p>' : ''}
      <section class="fld-thumbnails"><label class="fld-thumbnail-toggle"><input type="checkbox" id="fld-pictures"${choices.pictures ? ' checked' : ''}${disabled}>Include VEXT thumbnails</label><p class="hint">${available} / ${picked.length} thumbnails available${captureMissingHtml}</p>
      ${thumbnailSizesHtml}</section>
      <div class="fld-organizer-review"><div><strong>${picked.length} FL entries</strong><p class="hint">${esc(sections().join(' + ') || 'Choose a section')} · ${choices.mode === 'vendor' ? 'Vendor' : 'Category'} · ${choices.pictures ? choices.size + ' px thumbnails' : 'No thumbnails'}</p><p class="hint">Existing unrelated presets are kept. Replaced thumbnails are backed up.</p></div><button class="primary" data-organize${busy || !picked.length ? ' disabled' : ''}>${busy ? 'Organizing…' : 'Organize plugins'}</button></div><p class="fld-result" role="status" aria-live="polite">${esc(organizationMessage)}</p>`;
  }
  async function organize() {
    organizationMessage = '';
    await act(async () => {
      result('Preparing organization…');
      const plan = await V.api('/api/fl-database/preview?mode=' + choices.mode + '&scope=full');
      const output = await post('fl-database/apply', {mode: choices.mode, sections: sections(), scope: 'full', pictures: choices.pictures, thumb_size: choices.size, dangerous_wipe: false, preview_revision: plan._revision});
      result(Object.entries(output).map(([s,r]) => `${s}: ${r.applied} filed, ${r.moved} moved`).join(' · '));
      organizer?.close();
      await fetchInventory();
    });
  }
  async function fetchInventory() {
    inventory = await V.api('/api/fl-database/inventory');
    el('root').textContent = inventory.root; el('root').title = inventory.root;
    el('metrics').innerHTML = [['Installed in FL', inventory.installed_entries.length], ['Not in VEXT', inventory.not_in_vext.length], ['Not in FL', inventory.not_in_fl.length]].map(([label,count],i) => `<div class="fld-metric${i && count ? ' is-warn' : ''}"><strong>${count}</strong><span>${label}</span></div>`).join('');
    paintBusy();
  }
  function matchesInventoryQuery(row, query) {
    return [row.name, row.vendor, row.binary_path, row.host_path]
      .some(value => String(value || '').toLowerCase().includes(query));
  }
  function showDetails() {
    if (!inventory || dialog?.open) return;
    const rows = [...inventory.installed_entries.map(r => ({...r, in_fl: true})), ...inventory.not_in_fl.map(r => ({...r, in_fl: false, in_vext: true}))].sort((a,b) => a.name.localeCompare(b.name, undefined, {sensitivity: 'base'}));
    const compareLabels = (a, b) => a.localeCompare(b, undefined, {sensitivity: 'base'});
    const typeOptionsHtml = [...new Set(rows.map(r => r.section || r.format).filter(Boolean))].sort(compareLabels).map(s => `<option>${esc(s)}</option>`).join('');
    const vendorOptionsHtml = [...new Set(rows.map(r => r.vendor).filter(Boolean))].sort(compareLabels).map(v => `<option>${esc(v)}</option>`).join('');
    const current = dialog = makeDialog('fld-inventory', 'Plugin details', `<div class="fld-filters"><input type="search" placeholder="Search plugins, vendors or paths" aria-label="Search plugins"><select data-status aria-label="Filter by status"><option value="">All statuses</option><option value="both">In both</option><option value="notinvext">Not in VEXT</option><option value="notinfl">Not in FL</option></select><select data-type aria-label="Filter by type"><option value="">All types / formats</option>${typeOptionsHtml}</select><select data-vendor aria-label="Filter by vendor"><option value="">All vendors</option>${vendorOptionsHtml}</select></div><p class="hint" data-count role="status"></p><div class="fld-table-scroll" tabindex="0" aria-label="Plugin availability"><table class="fld-table"><thead><tr><th scope="col">Plugin</th><th scope="col">Vendor</th><th scope="col">Type / format</th><th scope="col">In FL</th><th scope="col">In VEXT</th></tr></thead><tbody></tbody></table></div><div class="fld-pagination"><button data-prev>Previous</button><span data-page></span><button data-next>Next</button></div>`);
    let page = 0;
    const mark = (yes, name) => `<span class="fld-check${yes ? ' is-present' : ''}" role="img" aria-label="${name}: ${yes ? 'available' : 'missing'}">${yes ? '✓' : '—'}</span>`;
    const paint = () => {
      const q = current.querySelector('input').value.toLowerCase().trim(), type = current.querySelector('[data-type]').value, vendor = current.querySelector('[data-vendor]').value, status = current.querySelector('[data-status]').value;
      const found = rows.filter(r => (!vendor || r.vendor === vendor) && (!type || (r.section || r.format) === type) && (!status || (status === 'both' && r.in_fl && r.in_vext) || (status === 'notinvext' && !r.in_vext) || (status === 'notinfl' && !r.in_fl)) && matchesInventoryQuery(r, q));
      const pages = Math.max(1, Math.ceil(found.length / 80)); page = Math.max(0, Math.min(page, pages - 1));
      current.querySelector('[data-count]').textContent = `${found.length} of ${rows.length} entries`;
      current.querySelector('tbody').innerHTML = found.slice(page * 80, page * 80 + 80).map(r => `<tr title="${esc(r.binary_path || r.host_path || '')}"><td>${esc(r.name)}</td><td>${esc(r.vendor || '—')}</td><td>${esc(r.section || r.format || '')}</td><td>${mark(r.in_fl,'In FL')}</td><td>${mark(r.in_vext,'In VEXT')}</td></tr>`).join('') || '<tr><td colspan="5" class="fld-empty">No plugins match.</td></tr>';
      current.querySelector('[data-page]').textContent = `${page + 1} / ${pages}`;
      current.querySelector('[data-prev]').disabled = page === 0; current.querySelector('[data-next]').disabled = page === pages - 1;
      current.querySelector('.fld-table-scroll').scrollTop = 0;
    };
    current.querySelector('input').oninput = () => { page = 0; paint(); };
    current.querySelectorAll('select').forEach(s => s.onchange = () => { page = 0; paint(); });
    current.querySelector('[data-prev]').onclick = () => { page--; paint(); };
    current.querySelector('[data-next]').onclick = () => { page++; paint(); };
    paint();current.showModal();
  }
  async function load() {
    if (!root) mount();
    result('');
    try {
      await fetchInventory();
      const setup = await V.api('/api/fl-launch/setup');
      const ready = setup.installed && !setup.update_available;
      el('script').textContent = ready ? 'Controller installed' : 'Set up controller →';
      el('script').classList.toggle('is-ready', !!ready);
      el('script').title = 'Configuration → DAWs';
      await pollIndex();
    } catch (e) { result(e.message); }
  }
  async function pollIndex() {
    clearTimeout(timer);
    try {
      indexStatus = await V.api('/api/fl-database/index');
      if (root) {
        el('index').textContent = indexStatus.message;
        el('index').classList.toggle('is-current', indexStatus.state === 'current');
        let indexSummary;

        if (indexStatus.plugins === undefined) {
          indexSummary = '';
        } else {
          indexSummary = `${indexStatus.plugins} plugins · ${indexStatus.groups} groups${indexStatus.updated_at ? ' · ' + new Date(indexStatus.updated_at).toLocaleString() : ''}`;
        }

        el('index-meta').textContent = indexSummary;
        paintBusy();
      }
      let feedback = document.getElementById('fl-index-feedback');
      if (!feedback) { feedback = document.createElement('div'); feedback.id = 'fl-index-feedback'; feedback.setAttribute('role','status'); document.body.appendChild(feedback); }
      const indexing = indexStatus.state === 'indexing';
      feedback.hidden = !indexing;
      feedback.textContent = indexing ? 'Indexing FL plugins…' : '';
      if (indexStatus.state === 'indexing' || indexStatus.state === 'pending') timer = setTimeout(pollIndex, 1000);
    } catch (_) { /* A backend restart is retried with a slower poll. */ timer = setTimeout(pollIndex, 5000); }
  }
  document.addEventListener('vext:ready', pollIndex);
  document.addEventListener('vext:pictures', () => { if (root) fetchInventory().catch(e => result(e.message)); });
  V.flDatabase = { load };
})();
