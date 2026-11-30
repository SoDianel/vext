// Compact dashboard: live catalog data with details available in modal views.
(function () {
  const V = globalThis.VEXT;
  if (!V || typeof V.registerSection !== 'function') return;
  const esc = value => V.escHtml(String(value == null ? '' : value));
  const num = value => Number(value || 0).toLocaleString('en-US');
  const bytes = value => {
    let n = Number(value) || 0, i = 0;
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return `${n.toFixed(i === 0 || n >= 100 ? 0 : 1)} ${units[i]}`;
  };
  const percent = (n, total) => {
    if (!total || !n) return '0%';
    const p = n / total * 100;
    if (p < 1) return '&lt;1%';
    if (p > 99 && n < total) return '&gt;99%';
    return `${Math.round(p)}%`;
  };
  const names = { 'FL-NATIVE': 'FL native', WAVES: 'Waves' };
  const types = { effect: 'Effects', synth: 'Instruments', instrument: 'Instruments', unknown: 'Unknown' };
  const nav = {
    scan: ['scan'], playground: ['playground'],
    missing_vendor: ['actions', { group: 'metadata', section: 'vendor', filter: 'missing' }],
    missing_type: ['actions', { group: 'metadata', section: 'type', filter: 'missing' }],
    without_categories: ['actions', { group: 'metadata', section: 'categories', filter: 'missing' }],
    missing_links: ['actions', { group: 'metadata', section: 'links', filter: 'missing' }],
    inferred_vendor: ['actions', { group: 'metadata', section: 'vendor', filter: 'inferred' }],
    ambiguous_vendor: ['actions', { group: 'metadata', section: 'vendor', filter: 'ambiguous' }],
    flsync: ['flsync'],
  };
  let root = null, data = null, active = false, requestSeq = 0, cleanupField = null, fieldGeneration = 0;
  let dialogOpener = null;
  const bound = new WeakSet();
  const effects = () => !!(V.fx?.enabled());
  const formatName = key => names[key] || key || 'Unknown';
  const formatColors = ['#e65a39', '#d5ad59', '#70aaa0', '#959bd0', '#c880a0', '#98a96c'];
  const chartFormats = d => (d.by_format || []).filter(item => item.count > 0).slice(0, 6).map((item, index) => ({ ...item, color: formatColors[index] }));
  const row = (label, value, detail = '') => {
    const detailHtml = detail ? `<small>${detail}</small>` : '';
    return `<div class="mx-detail-row"><span>${esc(label)}</span><strong>${value}</strong>${detailHtml}</div>`;
  };
  const review = (key, title, amount, total) => {
    const missingLabel = amount ? `${num(amount)} missing` : 'Complete';
    return `<button type="button" class="mx-review" data-nav="${key}"><span>${esc(title)}</span><strong>${percent(Math.max(0, total - amount), total)}</strong><small>${missingLabel}</small></button>`;
  };

  function fieldStop() {
    fieldGeneration++;
    if (cleanupField) cleanupField();
    cleanupField = null;
  }
  async function fieldStart() {
    if (!active || !effects() || !root || !data) return;
    const host = root.querySelector('.dash-field-canvas');
    if (!host) return;
    const generation = fieldGeneration;
    try {
      const module = await import('./dashboard-field.js');
      if (generation !== fieldGeneration || !host.isConnected || !effects()) return;
      cleanupField = module.mountField(host, chartFormats(data));
    } catch (error) { console.warn('[dashboard] field unavailable:', error); }
  }
  document.addEventListener('vext:fxchange', () => { fieldStop(); fieldStart(); });

  function logo(format) {
    const labels = { 'FL-NATIVE': 'FL STUDIO', WAVES: 'WAVES' };
    return `<span class="mx-logo">${esc(labels[format] || formatName(format))}</span>`;
  }
  let categoryObserver = null;
  function fitCategories() {
    const section = root?.querySelector('.mx-categories');
    if (!section) return;
    const list = section.querySelector('.mx-category-list');
    const columns = getComputedStyle(list).gridTemplateColumns.split(' ').length;
    const available = section.getBoundingClientRect().bottom - list.getBoundingClientRect().top - Number.parseFloat(getComputedStyle(section).paddingBottom);
    const limit = matchMedia('(max-width:760px)').matches ? Infinity : Math.max(1, Math.floor((available + 3) / 33)) * columns;
    list.querySelectorAll('.mx-category').forEach((item, index) => { item.hidden = index >= limit; });
  }
  function formatLegend(d) {
    const formats = chartFormats(d);
    if (!formats.length) return '<span class="mx-empty">No formats recorded</span>';
    return formats.map(item => `<button type="button" class="mx-legend-item" data-dialog="formats" style="--format-color:${item.color}" aria-label="${esc(formatName(item.format))}: ${num(item.count)} plugins. Show format details."><i aria-hidden="true"></i>${logo(item.format)}<strong>${num(item.count)}</strong></button>`).join('');
  }
  function staticChart(d) {
    const formats = chartFormats(d), total = formats.reduce((sum, item) => sum + Number(item.count), 0) || 1;

    const formatArcsHtml = formats.map((item, index) => {
      const radius = 54 + index * 9, circumference = 2 * Math.PI * radius;
      return `<circle cx="120" cy="120" r="${radius}" stroke="var(--mx-soft)" stroke-opacity=".25"/><circle cx="120" cy="120" r="${radius}" stroke="${item.color}" stroke-width="2.5" stroke-linecap="round" stroke-dasharray="${item.count / total * circumference} ${circumference}" transform="rotate(-90 120 120)"/>`;
    }).join('');

    return `<svg viewBox="0 0 240 240" fill="none" aria-hidden="true">${formatArcsHtml}<path d="m120 94 25 18-10 29h-30l-10-29 25-18v47m-25-29h50m-40 29 15-47 15 47" stroke="var(--mx-hot)"/></svg>`;
  }
  function usageTop(d) {
    const usage = d.usage || {}, top = (usage.top || [])[0];
    const weekly = (usage.top_week || [])[0];
    const topUsageLabel = top ? `${num(top.count)} loads &middot; ${esc(formatName(top.format))}` : 'No loads recorded yet';
    const weeklyUsageLabel = weekly ? `${esc(weekly.name)} &middot; ${num(weekly.week)} loads` : 'Playground loads';
    return `<section class="mx-usage" aria-label="Plugin usage">
      <div class="mx-usage-label"><span class="mx-kicker">01 / PLUGIN USAGE</span><button type="button" class="mx-link" data-dialog="usage">View all &rarr;</button></div>
      <button type="button" class="mx-usage-item mx-usage-lead" data-dialog="usage"><span>MOST LOADED</span><strong>${top ? esc(top.name) : '&mdash;'}</strong><small>${topUsageLabel}</small></button>
      <button type="button" class="mx-usage-item" data-dialog="usage"><span>LAST 7 DAYS</span><strong>${num(usage.week)}</strong><small>${weeklyUsageLabel}</small></button>
      <button type="button" class="mx-usage-item" data-dialog="usage"><span>ALL TIME</span><strong>${num(usage.total)}</strong><small>Playground loads</small></button>
    </section>`;
  }
  function dashboardHtml(d) {
    const categories = (d.by_category || []).filter(item => item.count > 0);
    const vendors = d.by_vendor || [], pg = d.playground || {};
    const scan = d.last_scan_at && !Number.isNaN(Date.parse(d.last_scan_at)) ? new Date(d.last_scan_at).toLocaleDateString(undefined, { dateStyle: 'medium' }) : 'Never';
    const vendorsHtml = vendors.length ? vendors.map(item => `<div class="mx-vendor"><span title="${esc(item.name)}">${esc(item.name)}</span><b>${num(item.count)}</b></div>`).join('') : '<p class="mx-empty">No vendors recorded</p>';
    const categoriesHtml = categories.length ? categories.map((item, i) => `<button type="button" class="mx-category" data-category="${esc(item.name)}"><span class="mx-cat-no">${String(i + 1).padStart(2, '0')}</span><span title="${esc(item.name)}">${esc(item.name)}</span><b>${num(item.count)}</b></button>`).join('') : '<p class="mx-empty">No categories assigned yet</p>';
    return `<div class="mx-dashboard">
      ${usageTop(d)}
      <div class="mx-main-grid">
        <section class="mx-hero" aria-label="Library overview"><div class="mx-hero-copy"><span class="mx-kicker">VEXT / LIBRARY</span><h2>YOUR<br>LIBRARY</h2><div class="mx-library-count">${num(d.total)} <span>PLUGINS</span></div><div class="mx-hero-sub">${bytes(d.total_size_bytes)} ON DISK <i></i> ${num(d.vendors_total)} VENDORS</div></div>
          <div class="dash-field-visual mx-sphere" aria-hidden="true"><div class="dash-field-fallback">${staticChart(d)}</div><div class="dash-field-canvas"></div></div>
          <div class="mx-format-legend" role="group" aria-label="Graph legend: plugin formats">${formatLegend(d)}</div>
          <button type="button" class="mx-health" data-dialog="health" aria-label="Plugin health and library details"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2 20 6v6c0 5-3.5 8-8 10-4.5-2-8-5-8-10V6z"/><path d="M6.5 12h3l1.4-3 2.2 6 1.3-3h3.1"/></svg><span>PLUGIN HEALTH</span><span aria-hidden="true">&nearr;</span></button>
        </section>
        <section class="mx-vendors" aria-labelledby="mx-vendors-h"><div class="mx-head"><h3 id="mx-vendors-h">TOP VENDORS</h3><button type="button" class="mx-link" data-dialog="vendors">Top ${num(vendors.length)} of ${num(d.vendors_total)} &rarr;</button></div><div class="mx-vendor-list">${vendorsHtml}</div></section>
      </div>
      <div class="mx-bottom-grid"><section class="mx-categories" aria-labelledby="mx-categories-h"><div class="mx-head"><h3 id="mx-categories-h">CATEGORIES</h3><button type="button" class="mx-link" data-dialog="categories">See all ${num(categories.length)} &rarr;</button></div><div class="mx-category-list">${categoriesHtml}</div></section>
        <section class="mx-playground" aria-labelledby="mx-play-h"><div class="mx-head"><h3 id="mx-play-h">PLAYGROUND</h3><button type="button" class="mx-link" data-nav="playground">Open &rarr;</button></div><div class="mx-play-content"><div><strong>${num(pg.hostable)}</strong><span>PLUGINS READY TO TEST</span></div><div class="mx-play-detail"><span>WITH A PICTURE</span><b>${num(pg.with_image)} <small>/ ${num(pg.catalog || d.total)}</small></b></div><div class="mx-play-cut" aria-hidden="true"></div></div></section></div>
      <div class="mx-footer"><span>LIBRARY / ${num(d.total)} PLUGINS</span><span>LAST SCAN &nbsp; ${esc(scan)}</span></div>
      <dialog class="mx-dialog" aria-labelledby="mx-dialog-title"><div class="mx-dialog-frame"><div class="mx-dialog-header"><div><span class="mx-kicker">VEXT / LIBRARY</span><h2 id="mx-dialog-title"></h2></div><button type="button" class="mx-close" data-dialog-close aria-label="Close details">&times;</button></div><div class="mx-dialog-body"></div></div></dialog>
    </div>`;
  }
  function detailContent(kind, d) {
    const h = d.health || {}, p = d.playground || {}, fl = d.fl || {}, total = d.total || 0, u = d.usage || {};
    if (kind === 'health') {
      const bits = d.by_bitness || {};
      const scan = d.last_scan_at && !Number.isNaN(Date.parse(d.last_scan_at)) ? new Date(d.last_scan_at).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' }) : 'Never';
      const typeRows = (d.by_type || []).map(item => row(types[item.type] || item.type || 'Unknown', num(item.count), percent(item.count, total))).join('');
      const bitRows = [['64-bit',bits['64']],['32-bit',bits['32']],['Unknown',bits.unknown]].map(([name, count]) => row(name, num(count), percent(count || 0, total))).join('');
      const pictureCoverageRow = row('With a picture',`${num(p.with_image)} / ${num(p.catalog || total)}`);
      return ['Plugin health', `<div class="mx-health-grid"><section><h3>METADATA COVERAGE</h3><div class="mx-review-grid">${review('missing_vendor','Vendor',h.missing_vendor || 0,total)}${review('missing_type','Type',h.missing_type || 0,total)}${review('without_categories','Categories',h.without_categories || 0,total)}${review('missing_links','Links',h.missing_links || 0,total)}</div><button type="button" class="mx-detail-action" data-nav="inferred_vendor">Inferred vendors to confirm <b>${num(h.inferred_vendor)}</b> &rarr;</button><button type="button" class="mx-detail-action" data-nav="ambiguous_vendor">Ambiguous vendors to decide <b>${num(h.ambiguous_vendor)}</b> &rarr;</button></section><section><h3>TYPE</h3>${typeRows || '<p>No plugin types recorded.</p>'}<h3>ARCHITECTURE</h3>${bitRows}</section><section><h3>LIBRARY</h3>${row('Plugins',num(total))}${row('On disk',bytes(d.total_size_bytes))}${row('Average size',bytes(total ? d.total_size_bytes / total : 0))}${row('Vendors',num(d.vendors_total))}${row('Last scan',esc(scan))}<button type="button" class="mx-detail-action" data-nav="scan">Open Scan &rarr;</button><h3>PLAYGROUND</h3>${row('Ready to test',num(p.hostable))}${pictureCoverageRow}<h3>FL STUDIO</h3>${row('Installation',fl.installed ? 'Detected' : 'Not detected')}${row('Detected plugins',num(fl.detected))}${row('FL Cloud',num(fl.fl_cloud))}</section></div>`];
    }
    if (kind === 'formats') {
      const formatDetailsHtml = (d.by_format || []).filter(x => x.count > 0).map(item => `<div>${logo(item.format)}<span><b>${esc(formatName(item.format))}</b><small>${percent(item.count,total)} of library &middot; ${bytes(item.size_bytes)} on disk</small></span><strong>${num(item.count)}</strong></div>`).join('');
      return ['Formats', `<div class="mx-format-details">${formatDetailsHtml}</div>`];
    }
    if (kind === 'categories') {
      const categoryDetailsHtml = (d.by_category || []).filter(x => x.count > 0).map(item => `<button type="button" class="mx-detail-action" data-category="${esc(item.name)}"><span>${esc(item.name)}</span><b>${num(item.count)}</b></button>`).join('');
      return ['Categories', `<p class="mx-dialog-note">A plugin can belong to more than one category.</p><div class="mx-detail-columns">${categoryDetailsHtml}</div>`];
    }
    if (kind === 'vendors') return ['Top vendors', `<div class="mx-detail-columns">${(d.by_vendor || []).map(item => row(item.name,num(item.count),bytes(item.size_bytes))).join('')}</div>`];
    if (kind === 'usage') {
      const list = (items, key, empty) => items?.length ? items.map(item => row(`${item.name} (${formatName(item.format)})`,num(item[key]),'loads')).join('') : `<p class="mx-dialog-note">${empty}</p>`;
      return ['Plugin usage', `<div class="mx-detail-columns"><section><h3>MOST LOADED / ALL TIME</h3>${list(u.top,'count','No Playground loads recorded yet.')}</section><section><h3>MOST LOADED / LAST 7 DAYS</h3>${list(u.top_week,'week','No loads in the last 7 days.')}</section></div><p class="mx-dialog-note">Successful Playground loads since tracking began. Background checks are excluded.</p>`];
    }
    return ['', ''];
  }
  function closeDialog() {
    if (!root) return;
    const dialog = root.querySelector('.mx-dialog');
    if (dialog?.open) dialog.close();
  }
  function openDialog(kind, opener) {
    const dialog = root?.querySelector('.mx-dialog');
    if (!dialog || !data) return;
    const [title, content] = detailContent(kind, data);
    if (!title) return;
    dialogOpener = opener || document.activeElement;
    dialog.querySelector('#mx-dialog-title').textContent = title;
    dialog.querySelector('.mx-dialog-body').innerHTML = content;
    if (!dialog.open) dialog.showModal();
    dialog.querySelector('.mx-close').focus();
  }
  function render() {
    if (!root || !data) return;
    fieldStop();
    categoryObserver?.disconnect();
    if (!data.total) {
      const scanned = data.last_scan_at && !Number.isNaN(Date.parse(data.last_scan_at));
      root.innerHTML = `<div class="mx-empty-state"><span class="mx-kicker">VEXT / LIBRARY</span><h2>${scanned ? 'The last scan found no plugins' : 'No plugins cataloged yet'}</h2><p>${scanned ? 'Check the scan locations in Configuration, then scan again.' : 'Scan this PC to catalog your plugins.'}</p><button type="button" data-nav="scan">Go to Scan &rarr;</button></div>`;
      return;
    }
    root.innerHTML = dashboardHtml(data);
    fitCategories();
    categoryObserver = new ResizeObserver(fitCategories);
    categoryObserver.observe(root.querySelector('.mx-categories'));
    const dialog = root.querySelector('.mx-dialog');
    dialog.addEventListener('click', e => { if (e.target === dialog) closeDialog(); });
    dialog.addEventListener('close', () => { if (dialogOpener?.isConnected) { dialogOpener.focus(); } dialogOpener = null; });
    return fieldStart();
  }
  function bind(el) {
    if (bound.has(el)) return;
    bound.add(el);
    el.addEventListener('click', e => {
      const category = e.target.closest('[data-category]');
      if (category && el.contains(category)) {
        closeDialog();
        V.navigate('scan', { tab: 'plugins', category: category.dataset.category });
        return;
      }
      const trigger = e.target.closest('[data-dialog]');
      if (trigger && el.contains(trigger)) { openDialog(trigger.dataset.dialog, trigger); return; }
      if (e.target.closest('[data-dialog-close]')) { closeDialog(); return; }
      const link = e.target.closest('[data-nav]');
      if (link && el.contains(link)) {
        const destination = nav[link.dataset.nav];
        if (destination) { closeDialog(); V.navigate(destination[0], destination[1] || {}); }
        return;
      }
      if (e.target.closest('[data-retry]')) load(el);
    });
  }
  async function load(el, params = {}) {
    root = el; active = true; bind(el);
    const seq = ++requestSeq;
    const keep = data && el.querySelector('.mx-dashboard, .mx-empty-state');
    if (keep) el.classList.add('mx-busy');
    else el.innerHTML = '<div class="mx-loading">Loading&hellip;</div>';
    try {
      const result = await V.api('/api/dashboard');
      if (seq !== requestSeq) return;
      const dialog = el.querySelector('.mx-dialog');
      const currentTitle = dialog?.open ? dialog.querySelector('#mx-dialog-title').textContent : null;
      data = result;
      await render();
      if (seq !== requestSeq) return;
      // Refreshing the dashboard keeps an open detail view open.
      const kind = ({ 'Plugin health':'health', 'Formats':'formats', 'Categories':'categories', 'Plugin usage':'usage', 'Top vendors':'vendors' })[currentTitle];
      if (kind) openDialog(kind, el.querySelector(`[data-dialog="${kind}"]`));
      await V.revealStartup?.();
    } catch (error) {
      if (seq !== requestSeq) return;
      const message = error && error.message || String(error);
      V.toast('Could not load the dashboard: ' + message, true);
      if (!el.querySelector('.mx-dashboard')) el.innerHTML = `<div class="mx-empty-state"><h2>Could not load the overview</h2><p>${esc(message)}</p><button type="button" data-retry>Try again</button></div>`;
      V.failStartup?.();
    } finally { if (seq === requestSeq) el.classList.remove('mx-busy'); }
  }
  V.registerSection('dashboard', {
    load(el, params) { return load(el, params); },
    unload() { categoryObserver?.disconnect(); active = false; requestSeq++; closeDialog(); fieldStop(); if (root) root.classList.remove('mx-busy'); },
  });
})();
