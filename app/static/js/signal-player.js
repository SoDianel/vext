// Continuous Signal control. One request at a time; a drag replaces the pending
// patch instead of queueing old values. Stop always follows an in-flight Start.
(function () {
  const V = globalThis.VEXT;
  if (!V || V.SignalPlayer) return;
  V.SignalPlayer = {
    create(host, notify, preview, reportError) {
      let patch = null, wanted = false, state = { on: false }, pending = false;
      let sending = false, visible = false, dead = false, timer = null, poller = null;
      let revision = 0, polling = false;
      const waiters = [];
      const emit = () => { if (!dead) notify({ ...state, wanted, busy: sending || pending }); };
      const settled = () => { while (waiters.length) waiters.shift()(); };
      const idle = () => !sending && !pending ? Promise.resolve() : new Promise(resolve => waiters.push(resolve));
      async function flush() {
        clearTimeout(timer); timer = null;
        if (sending) return;
        sending = true; emit();
        try {
          while (pending) {
            pending = false;
            const version = revision;
            const next = await host.live(patch, wanted);
            state = { ...next };
            if (version !== revision) pending = true;
            emit();
          }
        } catch (error) {
          state = { on: false, error: error.message || String(error) };
          wanted = false;
          pending = false;
          // A lost response may hide a successfully opened device: always stop it.
          try { await host.live(null, false); } catch {}
          if (!dead) reportError(state.error);
        } finally {
          sending = false; emit();
          if (pending) flush(); else settled();
        }
      }
      function queue(immediate) {
        pending = true; revision++;
        clearTimeout(timer);
        if (immediate) flush();
        else timer = setTimeout(flush, 25);
      }
      async function poll() {
        if (polling || sending || pending || dead) return;
        polling = true;
        const version = revision;
        try {
          const next = await host.liveStatus();
          if (version === revision && !sending && !pending && !dead) {
            state = next;
            wanted = !!next.on;
            if (next.preview) preview(next.preview);
            emit();
          }
        } catch { /* a later status request retries a temporary disconnect */ }
        finally { polling = false; }
      }
      return {
        update(next) { patch = next; if (wanted && !dead) queue(false); },
        start(next) { if (next) { patch = next; } wanted = true; queue(true); return idle(); },
        stop() { wanted = false; queue(true); return idle(); },
        toggle(next) { return wanted ? this.stop() : this.start(next); },
        playing: () => !!state.on,
        snapshot: () => ({ ...state, wanted }),
        show(on) {
          visible = !!on;
          clearInterval(poller); poller = null;
          if (visible && !dead) { poll(); poller = setInterval(poll, 250); }
        },
        refresh: poll,
        async destroy() {
          dead = true;
          clearInterval(poller); clearTimeout(timer);
          wanted = false; queue(true);
          await idle();
        },
      };
    },
  };
})();
