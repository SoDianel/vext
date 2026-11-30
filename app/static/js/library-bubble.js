// Browse FL's Installed .fst files, enriched with VEXT metadata where available.
(() => {
  const T = globalThis.__TAURI__, cfg = globalThis.__VEXT__ || {};
  const $ = id => document.getElementById('fln-' + id);
  const esc = v => String(v ?? '').replaceAll(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  let rows = [], type = 'all', category = '', maker = '', view = 'cards', loading = false, loaded = false;
  let lastRefresh = 0, rowSignature = '';
  let categoryOpen = true, makerOpen = true;
  const SKIP_KEY = 'fl-launcher-skip-confirm';
  const confirmBar = $('confirm'), confirmTitle = $('confirm-title'), confirmDestination = $('confirm-destination');
  let pending = null, connection = { connected: false, running: false, message: 'Checking FL Studio connection…' };
  let transaction = 0, sending = false, down = null, suppressClickUntil = 0, resolvingDrag = false;
  const busy = () => transaction > 0 || sending || !!pending || !!down || resolvingDrag || !$('setup').hidden;
  const api = async (path, options = {}) => {
    const method = String(options.method || 'GET').toUpperCase(), headers = { ...options.headers };
    if (method !== 'GET' && method !== 'HEAD') headers['X-VEXT-Token'] = cfg.token || '';
    const response = await fetch((cfg.apiBase || '') + path, { ...options, method, headers });
    let data = null; try { data = await response.json(); } catch (_) { /* Non-JSON responses use the HTTP-status fallback below. */ }
    if (!response.ok) throw new Error(data?.detail || data?.error || `Backend answered ${response.status}.`);
    return data;
  };
  const post = (path, body = {}) => api('/api/fl-launch/' + path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const put = (path, body = {}) => api('/api/fl-launch/' + path, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const say = (message, error = false) => { $('result').textContent = message || ''; $('result').classList.toggle('is-error', !!error); };
  const setupSay = (message, error = false) => { $('setup-result').textContent = message || ''; $('setup-result').classList.toggle('is-error', !!error); };
  const presets = globalThis.VextFlPreset.create({ api, esc, toast: message => say(message) });
  const categoryNames = r => [...new Set((r.categories || []).map(c => typeof c === 'string' ? c : c?.name).filter(Boolean))].sort((a,b) => a.localeCompare(b));
  const facetCategories = r => categoryNames(r).length ? categoryNames(r) : ['Uncategorized'];
  const makerName = r => String(r.vendor || '').trim() || 'No vendor';
  const typeMatches = r => type === 'all' || (type === 'effect' ? r.plugin_type === 'effect' : r.plugin_type === 'synth');
  function focusState() {
    const el = document.activeElement;
    return { id: el?.id, facet: el?.dataset?.facet, value: el?.dataset?.value, presetKey: el?.dataset?.key, start: el?.selectionStart, end: el?.selectionEnd,
      categoryScroll: $('category-list').scrollTop, makerScroll: $('maker-list').scrollTop, navScroll: document.querySelector('.fln-nav-scroll').scrollTop,
      bodyScroll: document.querySelector('.fln-body').scrollTop };
  }
  function restoreState(s) {
    $('category-list').scrollTop = s.categoryScroll; $('maker-list').scrollTop = s.makerScroll;
    document.querySelector('.fln-nav-scroll').scrollTop = s.navScroll; document.querySelector('.fln-body').scrollTop = s.bodyScroll;
    const el = (s.id && document.getElementById(s.id)) || (s.facet && [...document.querySelectorAll('[data-facet]')].find(b => b.dataset.facet === s.facet && b.dataset.value === s.value)) || (s.presetKey && [...document.querySelectorAll('.fln-card')].find(b => b.dataset.key === s.presetKey));
    if (el && document.activeElement !== el) { el.focus({ preventScroll: true }); if (s.start != null && el.setSelectionRange) el.setSelectionRange(s.start, s.end); }
  }
  let probing = false, probeAt = 0;
  async function refreshConnection() {
    try { connection = await api('/api/fl-launch/connection'); }
    catch (_) { /* Keep connection controls usable while the backend is unavailable. */ connection = { connected: false, running: false, message: 'FL connection unavailable. Open setup to check the controller.' }; }
    if (connection.needs_probe && !probing && Date.now() - probeAt > 4000) {
      probing = true; probeAt = Date.now();
      try {
        await post('ping');
        for (let i = 0; i < 20; i++) {
          const outcome = await api('/api/fl-launch/status');
          if (!['pending', 'accepted', 'activating'].includes(outcome.state)) break;
          await new Promise(resolve => setTimeout(resolve, 100));
        }
        connection = await api('/api/fl-launch/connection');
      } catch (_) { /* Setup retains the explicit connection test and failure message. */ }
      finally { probing = false; }
    }
    const connectionState = getConnectionState(connection);

    const state = connectionState;
    $('status').dataset.state = state;
    if (!$('setup').hidden) $('setup-message').textContent = connection.message || '';
    let statusLabel;

    if (state === 'connected') {
      statusLabel = 'Connected';
    } else if (state === 'running') {
      statusLabel = 'Waiting';
    } else {
      statusLabel = 'FL closed';
    }

    $('status-text').textContent = statusLabel;
    $('status').title = connection.message || '';
    $('status').setAttribute('aria-label', `${$('status-text').textContent}. ${connection.message || ''} Open FL Studio setup.`);
    $('grid').classList.toggle('is-offline', !connection.running);
    return connection;
  }
  function getConnectionState(connection) {
    let connectionState;

    if (connection.connected) {
      connectionState = 'connected';
    } else if (connection.running) {
      connectionState = 'running';
    } else {
      connectionState = 'closed';
    }

    return connectionState;
  }
  async function refreshSetup() {
    try {
      const info = await api('/api/fl-launch/setup'), select = $('port'), previous = info.port || 'VEXT';
      const outputs = [...new Set(info.outputs || [])].sort((a,b) => a.localeCompare(b));
      select.innerHTML = '';
      if (!outputs.includes(previous)) select.add(new Option(`${previous} (not currently available)`, previous, true, true));
      for (const name of outputs) select.add(new Option(name, name, false, name === previous));
      if (!select.options.length) select.add(new Option('No MIDI outputs found', '', true, true));
      $('controller-path').textContent = `Controller script: ${info.script_path || 'FL Studio data folder not found'}`;
      let installButtonLabel;

      if (info.update_available) {
        installButtonLabel = 'Update controller';
      } else if (info.installed) {
        installButtonLabel = 'Reinstall controller';
      } else {
        installButtonLabel = 'Install controller';
      }

      $('controller-install').textContent = installButtonLabel;
      $('midi-message').textContent = info.loopback?.message || 'MIDI output inspection is read only.';
      $('setup-message').textContent = connection.message || info.loopback?.message || 'Connection status checked.';
      $('midi-start').textContent = info.loopback?.managed?.owned ? 'VEXT MIDI is running' : 'Start VEXT MIDI';
      $('midi-start').disabled = !!info.loopback?.managed?.owned;
      let installationMessage;

      if (info.installed) {
        if (info.update_available) {
          installationMessage = 'Controller update available.';
        } else {
          installationMessage = 'Controller is installed.';
        }
      } else {
        installationMessage = 'Controller is not installed.';
      }

      setupSay(installationMessage);
      return info;
    } catch (error) { setupSay(error.message, true); throw error; }
  }
  async function waitForFL() {
    for (let i = 0; i < 60; i++) {
      const result = await api('/api/fl-launch/status');
      if (!['pending', 'accepted', 'activating'].includes(result.state)) {
        const accepted = ['ok', 'ready', 'sent'].includes(result.state);
        say(result.message || (accepted ? 'FL Studio received the request.' : 'FL Studio did not confirm the request.'), !accepted);
        return result;
      }
      await new Promise(resolve => setTimeout(resolve, 500));
    }
    say('FL has not confirmed the result. Check FL before trying again.', true);
  }
  const skipConfirm = () => { try { return !!cfg.token && localStorage.getItem(SKIP_KEY) === cfg.token; } catch (_) { /* Unavailable storage leaves confirmation enabled. */ return false; } };
  const destinationText = pick => pick.kind === 'Generators'
    ? 'FL may replace the instrument on the selected Channel Rack channel, depending on its preset-loading behavior.'
    : 'FL will open it on the selected mixer insert. An occupied effect slot may be replaced; select an empty slot first.';
  function cancelConfirm() { pending = null; confirmBar.hidden = true; }
  function askConfirm(id, pick) {
    pending = { id, pick };
    confirmTitle.textContent = `Load “${pick.name}” in FL Studio?`;
    confirmDestination.textContent = destinationText(pick);
    $('dont-ask').checked = false;
    confirmBar.hidden = false;
  }
  async function sendLoad() {
    const current = pending; if (!current || sending) return;
    sending = true;
    if ($('dont-ask').checked) { try { localStorage.setItem(SKIP_KEY, cfg.token || ''); } catch (_) { /* Loading still works when preference storage is unavailable. */ } }
    cancelConfirm(); transaction++;
    try {
      if (!T?.core?.invoke) throw new Error('Use the VEXT desktop bubble to hand focus to FL Studio.');
      await T.core.invoke('fl_focus');
      const result = await post('load', { plugin_id: current.pick.plugin_id ?? current.id, key: current.pick.key });
      say(result.message || 'Waiting for FL Studio to confirm the load…');
      await waitForFL();
    } catch (error) { say(error.message || String(error), true); }
    finally { transaction--; sending = false; }
  }
  async function loadPlugin(key) {
    if (transaction || sending || pending) return;
    if (!T?.core?.invoke) { say('Use the VEXT desktop bubble to load plugins into FL Studio.', true); return; }
    transaction++;
    try {
      say('Finding the FL preset…');
      const current = await refreshConnection();
      if (!current.connected) throw new Error(current.message || 'Connect the VEXT controller in FL Studio setup.');
      const pick = await api('/api/fl-launch/preset?key=' + encodeURIComponent(key));
      if (!pick) { say(''); return; }
      if (skipConfirm()) { askConfirm(null, pick); await sendLoad(); }
      else askConfirm(null, pick);
      if (pending) say('Confirm the FL Studio destination to continue.');
    } catch (error) { say(error.message || String(error), true); }
    finally { transaction--; }
  }
  function renderRows(container, items, facet, selected) {
    container.innerHTML = items.map(([name, count]) => {
      const isSelected = selected === name;
      const mark = facet === 'maker' ? esc(name.split(/\s+/).map(w => w[0] || '').join('').slice(0,2).toUpperCase()) : '#';
      return `<button type="button" class="fln-group${isSelected ? ' is-selected' : ''}" data-facet="${facet}" data-value="${esc(name)}" aria-pressed="${isSelected}" title="${esc(name)}"><span class="fln-group-mark${facet === 'maker' ? ' is-maker' : ''}" aria-hidden="true">${mark}</span><span class="fln-group-name">${esc(name)}</span><span class="fln-group-count">${count}</span></button>`;
    }).join('');
  }
  function countLibraryFacets(categoryBase, makerBase, facetCategories, makerName) {
    const catCounts = new Map(), makerCounts = new Map();
    for (const r of categoryBase) for (const c of facetCategories(r)) catCounts.set(c, (catCounts.get(c) || 0) + 1);
    for (const r of makerBase) { const m = makerName(r); makerCounts.set(m, (makerCounts.get(m) || 0) + 1); }
    return { catCounts, makerCounts };
  }
  function paint() {
    const saved = focusState(), query = $('filter').value.toLowerCase().trim();
    const candidates = rows.filter(r => typeMatches(r) && [r.name, r.vendor, r.format, r.browser_key || r.key, r.index_group, ...categoryNames(r)].some(v => String(v || '').toLowerCase().includes(query)));
    const categoryBase = candidates.filter(r => !maker || makerName(r) === maker);
    const makerBase = candidates.filter(r => !category || facetCategories(r).includes(category));
    const { catCounts, makerCounts } = countLibraryFacets(categoryBase, makerBase, facetCategories, makerName);
    renderRows($('category-list'), [...catCounts].sort((a,b) => a[0].localeCompare(b[0])), 'category', category);
    const makerQuery = $('maker-search').value.toLowerCase().trim();
    const makers = [...makerCounts].filter(([name]) => name.toLowerCase().includes(makerQuery)).sort((a,b) => a[0].localeCompare(b[0]));
    renderRows($('maker-list'), makers, 'maker', maker);
    $('maker-list').innerHTML = makers.length ? $('maker-list').innerHTML : '<p class="fln-nav-empty">No makers match. Try another search.</p>';
    $('all-count').textContent = candidates.length;
    $('category-list').hidden = !categoryOpen;$('maker-content').hidden = !makerOpen;
    $('category-toggle').setAttribute('aria-expanded', String(categoryOpen));$('maker-toggle').setAttribute('aria-expanded', String(makerOpen));
    $('category-chevron').textContent = categoryOpen ? 'v' : '>';$('maker-chevron').textContent = makerOpen ? 'v' : '>';
    $('all').classList.toggle('is-selected', !category && !maker);$('all').setAttribute('aria-pressed', String(!category && !maker));
    const visible = candidates.filter(r => (!category || facetCategories(r).includes(category)) && (!maker || makerName(r) === maker));
    const heading = [category, maker].filter(Boolean).join(' / ') || 'All presets';
    $('heading').textContent = heading;$('count').textContent = visible.length;$('grid').dataset.view = view;
    $('grid').innerHTML = visible.map(r => {
      let imageUrl;

      if (r.has_preset_image) {
        imageUrl = `${cfg.apiBase || ''}/api/fl-launch/preset-image?key=${encodeURIComponent(r.key)}`;
      } else if (r.has_image && r.id) {
        imageUrl = `${cfg.apiBase || ''}/api/plugins/${Number(r.id)}/image?t=${encodeURIComponent(r.image_stamp || '')}`;
      } else {
        imageUrl = '';
      }

      const image = imageUrl;
      let pictureHtml;

      if (view === 'compact') {
        pictureHtml = '';
      } else {
        pictureHtml = `<div class="fln-pic"><img class="${image ? '' : 'is-failed'}" loading="lazy" draggable="false" alt="" src="${esc(image)}"><svg class="logo-mark" aria-hidden="true"><use href="/static/logo-mark.svg#mark"/></svg></div>`;
      }

      return `<button type="button" class="fln-card" data-key="${esc(r.key)}" aria-label="${esc(r.name)}, ${esc(r.vendor || 'No vendor')}, ${esc(r.plugin_type)}, ${esc(r.format)}. Click to load in FL Studio after confirmation, or drag into FL Studio." title="${esc(r.name)} — ${esc(r.browser_key || r.key)}">
      ${pictureHtml}
      <div class="fln-name" title="${esc(r.name)}">${esc(r.name)}</div><div class="fln-vendor" title="${esc(r.vendor || 'No vendor')}">${esc(r.vendor || 'No vendor')}</div>
      <div class="fln-badges"><span>${esc(r.plugin_type)}</span><span>${esc(r.format)}</span></div></button>`;
    }).join('');
    $('empty').hidden = !!visible.length;
    let emptyMessage = '';
    if (visible.length === 0) {
      if (loaded) {
        emptyMessage = rows.length
          ? `No matching presets. <button type="button" class="fln-empty-clear">Clear filters</button>`
          : 'No .fst presets found in FL Studio’s Installed plugin database.';
      } else {
        emptyMessage = 'Loading FL Studio presets…';
      }
    }
    $('empty').innerHTML = emptyMessage;
    $('views').querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.view === view)));
    $('types').querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.type === type)));
    restoreState(saved);
  }
  async function refresh() {
    if (loading || busy()) { return; } loading = true;
    try {
      if (loaded && Date.now() - lastRefresh < 4500) return;
      const response = await fetch((cfg.apiBase || '') + '/api/fl-launch/library', { cache: 'no-store' });
      if (!response.ok) throw new Error('Could not read the FL plugin library.');
      const incoming = await response.json();
      if (busy()) return;
      if (!Array.isArray(incoming.plugins)) throw new Error('Invalid FL Studio preset list.');
      lastRefresh = Date.now();
      const signature = JSON.stringify(incoming.plugins);
      if (loaded && signature === rowSignature) return;
      rowSignature = signature;
      rows = incoming.plugins; loaded = true; paint();
    }
    catch (e) { $('result').textContent = e.message; if (!loaded) { $('empty').hidden = false; $('empty').textContent = 'Could not read FL Studio presets. Reopen the bubble to retry.'; } } finally { loading = false; }
  }
  $('filter').oninput = paint; $('maker-search').oninput = paint;
  for (const [id, attr] of [['views','view'], ['types','type']]) $(id).onclick = e => { const b=e.target.closest(`button[data-${attr}]`); if (!b) { return; } if (attr === 'view') { view=b.dataset.view; } else { type=b.dataset.type; } paint(); };
  $('category-list').onclick = $('maker-list').onclick = e => { const b=e.target.closest('button[data-facet]'); if (!b) { return; } if (b.dataset.facet === 'category') { category = category === b.dataset.value ? '' : b.dataset.value; } else { maker = maker === b.dataset.value ? '' : b.dataset.value; } paint(); };
  $('all').onclick = () => { category=''; maker=''; paint(); };
  $('category-toggle').onclick = () => { categoryOpen=!categoryOpen; paint(); };
  $('maker-toggle').onclick = () => { makerOpen=!makerOpen; paint(); };
  $('reset').onclick = () => { category=''; maker=''; type='all'; $('filter').value=''; $('maker-search').value=''; paint(); };
  $('empty').onclick = e => { if (e.target.closest('.fln-empty-clear')) $('reset').click(); };
  $('close').onclick = () => { cancelConfirm(); $('setup').hidden = true; document.dispatchEvent(new Event('library:close')); };
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && pending) { e.preventDefault(); e.stopPropagation(); cancelConfirm(); return; }
    if (e.key === 'Escape' && !$('setup').hidden) { e.preventDefault(); e.stopPropagation(); $('setup').hidden = true; $('status').focus({ preventScroll: true }); return; }
    if (e.key === 'Escape') document.dispatchEvent(new Event('library:close'));
  });
  $('grid').onclick = e => {
    if (Date.now() < suppressClickUntil) return;
    const b=e.target.closest('.fln-card[data-key]'); if (b) loadPlugin(b.dataset.key);
  };
  $('grid').addEventListener('error', e => { if (e.target.matches('.fln-pic img')) e.target.classList.add('is-failed'); }, true);
  $('send').onclick = sendLoad; $('cancel').onclick = cancelConfirm;
  $('status').onclick = async () => { $('setup').hidden = false; setupSay(''); try { await refreshConnection(); await refreshSetup(); } catch (_) { /* refreshSetup already displays the failure in the setup panel. */ } };
  $('setup-close').onclick = () => { $('setup').hidden = true; $('status').focus({ preventScroll: true }); };
  $('setup-refresh').onclick = async () => { try { await refreshSetup(); } catch (_) { /* refreshSetup already displays the failure in the setup panel. */ } };
  $('port-save').onclick = async () => {
    try { const saved = await put('port', { port: $('port').value }); setupSay(`Saved MIDI output: ${saved.port}.`); await refreshSetup(); }
    catch (error) { setupSay(error.message, true); }
  };
  $('midi-start').onclick = async () => {
    $('midi-start').disabled = true;
    try { const state = await post('virtual-midi/start'); setupSay(state.message || 'VEXT MIDI started.'); await refreshSetup(); }
    catch (error) { setupSay(error.message, true); $('midi-start').disabled = false; }
  };
  $('controller-install').onclick = async () => {
    try {
      const info = await api('/api/fl-launch/setup');
      let installAction;

      if (info.update_available) {
        installAction = 'Update';
      } else if (info.installed) {
        installAction = 'Reinstall';
      } else {
        installAction = 'Install';
      }

      const prompt = `${installAction} the VEXT controller at:\n${info.script_path}\n\nFL Studio must reload the controller script after this action. Continue?`;
      if (!window.confirm(prompt)) return;
      setupSay('Installing controller…');
      await post('install', { path: info.script_path, confirmed: true });
      setupSay('Controller installed. Reload device_VEXT.py in FL Studio MIDI settings, then test the connection.');
      await refreshConnection();await refreshSetup();
    } catch (error) { setupSay(error.message, true); }
  };
  $('connection-test').onclick = async () => {
    $('connection-test').disabled = true;
    try { const result = await post('ping'); say(result.message || 'Sent a connection test to FL Studio.'); await waitForFL(); await refreshConnection(); await refreshSetup(); }
    catch (error) { setupSay(error.message, true); }
    finally { $('connection-test').disabled = false; }
  };
  $('grid').addEventListener('dragstart', e => { if (e.target.closest('.fln-card')) e.preventDefault(); });
  document.addEventListener('pointerdown', e => {
    if (e.button !== 0 || transaction || sending || pending || resolvingDrag || e.target.closest('input, textarea, select, [contenteditable="true"]')) return;
    const card=e.target.closest('.fln-card[data-key]');
    if (card) {
      down={ key:card.dataset.key, x:e.clientX, y:e.clientY, pointerId:e.pointerId, held:true, started:false };
      // Keep receiving the release if the pointer leaves this window during lookup.
      try { card.setPointerCapture(e.pointerId); } catch (_) { /* browser preview */ }
    }
  });
  const finishPointer = () => { if (down?.started) { suppressClickUntil=Date.now()+900; } down=null; };
  document.addEventListener('pointerup', finishPointer, true);
  document.addEventListener('pointercancel', finishPointer, true);
  window.addEventListener('blur', finishPointer);
  document.addEventListener('pointermove', e => {
    const state=down; if (!state || state.started) return;
    state.held=!!(e.buttons & 1);
    if (!state.held) { finishPointer(); return; }
    if (Math.hypot(e.clientX-state.x,e.clientY-state.y)<8) return;
    if (!connection.running) { finishPointer(); say('Open FL Studio and focus it before dragging an .fst preset.', true); return; }
    state.started=true; resolvingDrag=true; suppressClickUntil=Date.now()+1600;
    presets.startDragKey(state.key, () => down===state && state.held)
      .then(result => { if (result === false) say('FL Studio did not accept the preset drop.'); })
      .catch(error => say(error.message || String(error), true))
      .finally(() => { resolvingDrag=false; if (down===state) { down=null; } suppressClickUntil=Math.max(suppressClickUntil,Date.now()+400); });
  });
  globalThis.VextLibraryBubble = { refresh, cancelConfirm, isDragging: busy };
  $('empty').hidden = false; $('empty').textContent = 'Loading FL Studio presets…';
  refreshConnection(); setInterval(() => { if (!document.hidden && !document.getElementById('fb-panel').hidden) refreshConnection(); }, 2000);
  setInterval(() => { if (!document.hidden && !document.getElementById('fb-panel').hidden) refresh(); }, 5000); refresh();
})();
