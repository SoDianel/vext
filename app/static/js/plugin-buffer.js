// The Plugin buffer readout: the text and the overload warning of a plugin's audio, shown by the plugin's own
// frame (plugin-frame.js, the info button). It reads host.audio: the worker's reports (GET /api/plugins/{id}/host):
// the buffer's target, the plugin's CPU load and its dropouts. Loaded by plugin-frame.html; it creates the VEXT
// namespace itself, since the frame page is not the main page.
(() => {
  const V = (globalThis.VEXT ||= {});
  V.pluginBuffer = {
    // "Buffer 40 ms · CPU 12 % · 2 dropouts", or '' while no audio is reported.
    text(a) {
      if (a?.target_ms == null) return '';
      const parts = [`Buffer ${Math.round(Number(a.target_ms))} ms`];
      if (a.load_pct != null) parts.push(`CPU ${Math.round(Number(a.load_pct))} %`);
      const drops = (Number(a.starves) || 0) + (Number(a.xruns) || 0);
      if (drops > 0) parts.push(`${drops} dropout${drops === 1 ? '' : 's'}`);
      return parts.join(' · ');
    },
    // Shown once the plugin is above 100 % CPU in two reports in a row: it can't keep up at any buffer size.
    overloadText(name) {
      return `${name} needs more CPU than real time at this buffer size: `
        + 'it will stutter whatever the Plugin buffer. Raise Buffer size in Configuration › Audio.';
    },
  };
})();
