// The plugin chip (desktop app): the header's button next to Bubble mode for the plugin whose frame is open,
// shown or minimized (desktop/src-tauri/src/plugin_frame.rs). It shows the plugin's name and an equalizer that
// moves while the plugin runs; a click shows or minimizes the frame, as the frame's own minimize button does.
//  - events: 'plugin-frame://opened' {minimized, name, pluginId, instanceId, patcher} (a frame is open),
//    'plugin-frame://minimized' (the same payload on every minimize or restore), 'plugin-frame://closed'
//    {pluginId, instanceId, patcher} (closed, or hidden by the app: the chip goes until it is shown again)
//  - on load: plugin_frame_minimized (the open frame's state, or null)
//  - click: plugin_frame_toggle {mode: 'toggle'}; aria-pressed = the plugin is shown
// The chip reads no audio state: the plugin's buffer and CPU readout are in the frame's own info button.
(() => {
  const chip = document.getElementById('tb-plugin');
  if (!chip) return;
  const nameEl = chip.querySelector('.tb-plugin-name');
  const V = globalThis.VEXT || null;

  const tauri = () => globalThis.__TAURI__ || null;
  const hasShell = () => typeof tauri()?.core?.invoke === 'function';
  const invoke = (cmd, args) => tauri().core.invoke(cmd, args);

  let frame = null; // { name, pluginId, instanceId, patcher, minimized } while a frame is open
  let busy = false;

  // The same plugin (a frame's payload against the chip's or a closed event's): ids missing match any.
  const sameFrame = (a, b) => a.pluginId == null || b.pluginId == null
    || (Number(a.pluginId) === Number(b.pluginId) && !!a.patcher === !!b.patcher);

  function render() {
    chip.hidden = !frame;
    if (!frame) return;
    const name = frame.name || 'Plugin';
    const shown = !frame.minimized;
    nameEl.textContent = name;
    chip.setAttribute('aria-pressed', String(shown));
    chip.setAttribute('aria-label', `${name} plugin`);
    chip.title = shown ? 'Minimize plugin' : 'Show plugin';
    chip.classList.toggle('is-minimized', !shown);
  }

  function setFrame(p) {
    frame = p
      ? { name: p.name, pluginId: p.pluginId, instanceId: p.instanceId, patcher: !!p.patcher, minimized: !!p.minimized }
      : null;
    render();
  }

  function onOpened(p) {
    if (p) setFrame(p);
  }

  function onMinimized(p) {
    if (!p) return;
    if (frame && sameFrame(frame, p)) {
      frame.minimized = !!p.minimized;
      render();
    } else if (p.minimized) {
      setFrame(p); // a minimized frame the chip did not hear open
    }
  }

  function onClosed(p) {
    if (frame && sameFrame(frame, p || {})) setFrame(null);
  }

  // Asks the shell which frame is open (on load, and after a click that failed).
  async function syncState() {
    try {
      setFrame(await invoke('plugin_frame_minimized'));
    } catch { /* no frame, or an older shell: the chip stays hidden */ }
  }

  chip.addEventListener('click', async () => {
    if (!frame || busy || !hasShell()) return;
    busy = true;
    try {
      const res = await invoke('plugin_frame_toggle', { mode: 'toggle' });
      if (frame && res?.mode) {
        frame.minimized = res.mode === 'minimize';
        render();
      }
    } catch (err) {
      // Not shown or minimized: say so, and read the frame's state again (it may be gone).
      const text = `Could not show the plugin: ${err?.message || err}`;
      console.error(text, err);
      V?.toast?.(text, true);
      await syncState();
    } finally {
      busy = false;
    }
  });

  if (hasShell()) {
    const t = tauri();
    const listen = (name, fn) => {
      if (typeof t.event?.listen !== 'function') return;
      Promise.resolve()
        .then(() => t.event.listen(name, (e) => fn(e?.payload)))
        .catch(() => { /* no events: the chip stays as it is */ });
    };
    listen('plugin-frame://opened', onOpened);
    listen('plugin-frame://minimized', onMinimized);
    listen('plugin-frame://closed', onClosed);
    syncState();
  }
})();
