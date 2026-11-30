// Desktop launch handoff: data/assets first, then visible frames, then dismiss splash.
(() => {
  const V = globalThis.VEXT;
  if (!V) return;
  const decodeStartupImage = img => img.decode
    ? img.decode().catch(() => { /* Missing images must not hold the splash open. */ })
    : Promise.resolve();
  const waitForPresentedFrame = resolve => requestAnimationFrame(() => requestAnimationFrame(resolve));
  let pending = null, revealed = false;
  V.failStartup = () => {
    if (!revealed && V.isTauri()) return globalThis.__TAURI__.core.invoke('startup_failed').catch(console.error);
  };
  V.revealStartup = () => {
    if (revealed) return Promise.resolve();
    if (pending) return pending;
    pending = (async () => {
      if (V.isTauri()) {
        await V.startupData;
        const images = [...document.querySelectorAll('#dashboard-root img')];
        const assets = Promise.all([
          document.fonts?.ready,
          ...images.map(decodeStartupImage),
        ]);
        await Promise.race([assets, new Promise(resolve => setTimeout(resolve, 1200))]);
        // Force layout before asking the shell to expose the main surface.
        document.getElementById('dashboard-root').getBoundingClientRect();
        const showing = await globalThis.__TAURI__.core.invoke('startup_complete');
        if (showing) {
          await new Promise(waitForPresentedFrame);
          await globalThis.__TAURI__.core.invoke('startup_presented');
        }
      }
      revealed = true;
      document.dispatchEvent(new Event('vext:ready'));
    })().catch(error => { pending = null; V.failStartup(); throw error; });
    return pending;
  };
})();
