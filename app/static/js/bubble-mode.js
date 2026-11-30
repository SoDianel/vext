// Bubble mode belongs to the desktop shell, independent of DAW setup and backend settings.
(() => {
  'use strict';
  const button = document.getElementById('bubble-enter');
  const invoke = globalThis.__TAURI__?.core?.invoke;
  if (!button || !invoke) return;
  button.hidden = false;
  // Warm only after the first dashboard requests; this never changes focus or
  // shows a window. Entering bubble mode can then reuse an existing WebView.
  document.addEventListener('vext:ready', () => {
    setTimeout(() => { invoke('bubble_prepare').catch(() => {}); }, 1800);
  }, { once: true });
  button.addEventListener('click', async () => {
    if (button.disabled) return;
    button.disabled = true;
    try { await invoke('bubble_enter'); }
    catch (error) { globalThis.VEXT.toast('Could not enter bubble mode: ' + (error.message || error), true); }
    finally { button.disabled = false; }
  });
})();
