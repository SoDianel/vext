// Browser-only presentation. Keep the page's normal scrolling and responsive
// viewport, but hide both scrollbar rails inside the listening panel. Native
// Ctrl +/-/0 and Ctrl+wheel zoom are enabled by browser.rs.
(() => {
  const css = '* { scrollbar-width: none !important; } *::-webkit-scrollbar { display: none !important; width: 0 !important; height: 0 !important; }';
  function apply() {
    if (!document.documentElement) return false;
    // The outer viewport remains scrollbar-free even on pages whose CSP
    // refuses a <style> element. No overflow clipping: keyboard, wheel and
    // touchpad scrolling can still reach the whole document.
    document.documentElement.style.setProperty('scrollbar-width', 'none', 'important');
    try {
      const sheet = new CSSStyleSheet();
      sheet.replaceSync(css);
      document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
    } catch {
      const style = document.createElement('style');
      style.textContent = css;
      document.documentElement.appendChild(style);
    }
    return true;
  }
  if (!apply()) {
    const observer = new MutationObserver(() => { if (apply()) observer.disconnect(); });
    observer.observe(document, { childList: true });
  }
})();
