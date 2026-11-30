// FL preset choice and the native drag tail, shared by the main window (fl-launch.js) and the quick
// launcher (fl-launcher.js). Page-agnostic: the caller passes its own api, escape and toast helpers.
//   const preset = globalThis.VextFlPreset.create({ api, esc, toast });
//   preset.preset(id, drag)     → the FL preset to use (a chooser when it is ambiguous), or null
//   preset.choosePreset(items)  → the chooser dialog's pick, or null
//   preset.startDrag(id, isHeld) → resolve the preset, then start the native drag only if isHeld() still is true
(() => {
  function bindPresetChoice(button, items, finish) {
    button.onclick = () => finish(items[Number(button.dataset.choice)]);
  }

  function choosePreset(items, esc) {
    return new Promise(resolve => {
      const dialog = document.createElement('dialog');
      dialog.className = 'fl-launch-dialog';
      dialog.setAttribute('aria-label', 'Choose FL preset');
      dialog.innerHTML = `<h3>Choose FL preset</h3><p class="hint">Select the format and preset to use.</p>
        <div class="fl-launch-choices">${items.map((p, i) => `<button type="button" data-choice="${i}">
          <strong>${esc(p.name)}</strong><span>${esc(p.key)}</span></button>`).join('')}</div>
        <button type="button" data-cancel>Cancel</button>`;
      const finish = value => { dialog.close(); dialog.remove(); resolve(value); };
      dialog.addEventListener('cancel', event => { event.preventDefault(); finish(null); });
      dialog.querySelector('[data-cancel]').onclick = () => finish(null);
      for (const button of dialog.querySelectorAll('[data-choice]')) {
        bindPresetChoice(button, items, finish);
      }
      document.body.appendChild(dialog);
      dialog.showModal();
    });
  }

  async function startDragKey(key, isHeld) {
    // The native command validates this exact .fst again. Avoid an extra
    // round trip while the user is holding the mouse button.
    if (!key || !isHeld()) return;
    return await globalThis.__TAURI__.core.invoke('fl_drag_preset', { pluginId: null, key });
  }

  function create({ api, esc, toast }) {
    // The last choice per plugin, so a second click or drag doesn't ask again.
    const chosen = new Map();

    async function preset(id, drag = false) {
      const { presets } = await api('/api/fl-launch/presets/' + id);
      if (!Array.isArray(presets) || !presets.length) throw new Error('No matching .fst preset. Scan the plugin in FL Studio’s Plugin Manager, then refresh the library.');
      let pick = presets.find(p => p.key === chosen.get(id));
      if (!pick && presets.length === 1) pick = presets[0];
      if (!pick && drag) {
        pick = await choosePreset(presets, esc);
        if (pick) { chosen.set(id, pick.key); toast('Preset selected. Drag the card again.'); }
        return null;
      }
      if (!pick) pick = await choosePreset(presets, esc);
      if (pick) chosen.set(id, pick.key);
      return pick;
    }

    async function startDrag(id, isHeld) {
      const pick = await preset(id, true);
      // OLE needs the button held; a late API response must not start a drag after release.
      if (!pick || !isHeld()) return;
      return await globalThis.__TAURI__.core.invoke('fl_drag_preset', { pluginId: id, key: pick.key });
    }

    return { preset, choosePreset: items => choosePreset(items, esc), startDrag, startDragKey };
  }

  globalThis.VextFlPreset = { create };
})();
