(function () {
  const V = globalThis.VEXT;
  if (!V?.AnalyzerViews) return;
  const channel = (l, r, mode, ch) => {
    let channelValue;

    if (mode === "mid") {
      if (ch) {
        channelValue = (l - r) / 2;
      } else {
        channelValue = (l + r) / 2;
      }
    } else if (ch) {
      channelValue = r;
    } else {
      channelValue = l;
    }

    return channelValue;
  };
  const triggerStart = (r, cap, n, mode, level) => {
    let start = (r.head - n + cap) % cap;
    if (mode !== "free") {
      const search = Math.min(r.count - n, n);
      if (r.peaks) return r.peaks.crossing(start, search, mode, level) ?? start;
      for (let age = 0; age < search; age++) {
        const k = (start - age + cap) % cap,
          a = r.l[(k - 1 + cap) % cap],
          b = r.l[k];
        if (
          mode === "rising" ? a < level && b >= level : a > level && b <= level
        ) {
          start = k;
          break;
        }
      }
    }
    return start;
  };
  // Keep a completed page on screen until the first sample of the next page arrives.
  // Its end is deliberately independent of how much of it has been recorded so far.
  const pageWindow = (total, span) => {
    const start = Math.max(0, Math.ceil(total / span) - 1) * span;
    return { start, end: start + span, live: true };
  };
  function add(out, at, l, r) {
    const mid = (l + r) / 2, side = (l - r) / 2;
    out[at] = Math.min(out[at], l); out[at + 1] = Math.max(out[at + 1], l);
    out[at + 2] = Math.min(out[at + 2], r); out[at + 3] = Math.max(out[at + 3], r);
    out[at + 4] = Math.min(out[at + 4], mid); out[at + 5] = Math.max(out[at + 5], mid);
    out[at + 6] = Math.min(out[at + 6], side); out[at + 7] = Math.max(out[at + 7], side);
  }

  // Summarize physical ring blocks. A range query visits whole blocks through a
  // tree and scans only its two partial blocks, preserving even one-sample peaks.
  function rangePeaks(left, right, block = 64) {
    const size = left.length, leaves = size / block;
    const tree = new Float64Array(leaves * 2 * 8);
    function merge(node) {
      const at = node * 8, a = at * 2, b = a + 8;
      for (let ch = 0; ch < 8; ch += 2) {
        tree[at + ch] = Math.min(tree[a + ch], tree[b + ch]);
        tree[at + ch + 1] = Math.max(tree[a + ch + 1], tree[b + ch + 1]);
      }
    }
    function rebuild(a, b) {
      const first = Math.floor(a / block), end = Math.ceil(b / block);
      for (let leaf = first; leaf < end; leaf++) {
        const at = (leaves + leaf) * 8;
        for (let ch = 0; ch < 8; ch += 2) { tree[at + ch] = Infinity; tree[at + ch + 1] = -Infinity; }
        for (let i = leaf * block; i < (leaf + 1) * block; i++) {
          const l = left[i], r = right[i];
          add(tree, at, l, r);
        }
      }
      let lo = leaves + first, hi = leaves + end - 1;
      while (lo > 1) {
        lo = Math.floor(lo / 2); hi = Math.floor(hi / 2);
        for (let node = lo; node <= hi; node++) merge(node);
      }
    }
    function queryPart(a, b, out) {
      while (a < b && a % block) { add(out, 0, left[a], right[a]); a++; }
      while (a < b && b % block) { b--; add(out, 0, left[b], right[b]); }
      let lo = leaves + a / block, hi = leaves + b / block;
      const take = node => {
        const at = node * 8;
        for (let ch = 0; ch < 8; ch += 2) {
          out[ch] = Math.min(out[ch], tree[at + ch]);
          out[ch + 1] = Math.max(out[ch + 1], tree[at + ch + 1]);
        }
      };
      while (lo < hi) {
        if (lo % 2) take(lo++);
        if (hi % 2) take(--hi);
        lo = Math.floor(lo / 2); hi = Math.floor(hi / 2);
      }
    }
    return {
      clear() { tree.fill(0); },
      update(start, count) {
        if (count >= size) rebuild(0, size);
        else if (count) {
          rebuild(start, Math.min(size, start + count));
          if (start + count > size) rebuild(0, start + count - size);
        }
      },
      query(start, count) {
        const out = new Float64Array([Infinity, -Infinity, Infinity, -Infinity, Infinity, -Infinity, Infinity, -Infinity]);
        start = ((start % size) + size) % size;
        queryPart(start, Math.min(size, start + count), out);
        if (start + count > size) queryPart(0, start + count - size, out);
        return out;
      },
      crossing(start, count, mode, level) {
        const rising = mode === 'rising';
        function scanCrossing(a, b, lo, hi) {
          for (let k = Math.min(b, hi) - 1; k >= Math.max(a, lo); k--) {
            const prev = left[(k - 1 + size) % size], next = left[k];
            if (rising ? prev < level && next >= level : prev > level && next <= level) return k;
          }
          return null;
        }
        function visit(node, a, b, lo, hi) {
          if (b <= lo || a >= hi) return null;
          if (a >= lo && b <= hi) {
            const min = tree[node * 8], max = tree[node * 8 + 1], prev = left[(a - 1 + size) % size];
            if (rising ? max < level || (min >= level && prev >= level)
              : min > level || (max <= level && prev <= level)) return null;
          }
          if (b - a === block) {
            return scanCrossing(a, b, lo, hi);
          }
          const middle = (a + b) / 2;
          return visit(node * 2 + 1, middle, b, lo, hi) ?? visit(node * 2, a, middle, lo, hi);
        }
        if (count <= 0) return null;
        const first = start - count + 1;
        return visit(1, 0, size, Math.max(0, first), start + 1) ??
          (first < 0 ? visit(1, 0, size, size + first, size) : null);
      },
    };
  }
  // The "xy" mode trace: pure given its range/render-context, so it (and the other pure
  // per-signal drawing helpers below) live at module scope instead of being redefined on
  // every pane's create().
  function drawXY(g, r, range, rc) {
    const { v, w, h, sc, yMap } = rc;
    const { availableStart, availableEnd, sampleIndex } = range;
    g.beginPath();
    for (let i = availableStart; i < availableEnd; i += Math.max(1, Math.floor((availableEnd - availableStart) / 4000))) {
      const k = sampleIndex(i), l = r.l[k], rr = r.r[k],
        x = ((0.5 + l / (2 * sc)) - (rc.cont ? v.x0 : 0)) / (rc.cont ? v.x1 - v.x0 : 1) * w,
        y = yMap(h / 2 - (rr * h) / (2 * sc));
      if (i === availableStart) g.moveTo(x, y);
      else g.lineTo(x, y);
    }
    g.stroke();
  }

  function sampleCenterFor(mode, h, ch) {
    if (mode !== "stacked" && mode !== "mid") return h / 2;
    return ch ? h * 0.75 : h * 0.25;
  }

  // Rebuilds the cached min/max envelope for the on-screen columns [xMin, xMax) only when the
  // key (geometry + mode) actually changed; a no-op is the common case (an unrelated redraw).
  function ensureEnvelopeValues(cached, r, range, view) {
    const { xMin, xMax, mode, w, visibleStart, visibleEnd, visibleSpan } = view;
    const envelopeKey = [w, visibleStart, visibleEnd, visibleSpan, xMin, xMax, mode === 'mid'].join(',');
    if (cached.envelopeKey === envelopeKey) return;
    const { availableStart, availableEnd, sampleIndex } = range;
    const values = new Float64Array(Math.max(0, xMax - xMin) * 4);
    for (let x = xMin; x < xMax; x++) {
      const a = Math.max(availableStart, visibleStart + Math.floor(x * visibleSpan / w)),
        b = Math.min(availableEnd, Math.max(a + 1, visibleStart + Math.floor((x + 1) * visibleSpan / w)));
      const extrema = r.peaks.query(sampleIndex(a), b - a);
      const offset = mode === 'mid' ? 4 : 0;
      values.set(extrema.subarray(offset, offset + 4), (x - xMin) * 4);
    }
    cached.envelopeKey = envelopeKey;
    cached.values = values;
  }

  // Pure given its arguments (no create() closure state), so it lives at module scope too.
  function drawEnvelopeLines(g, cached, view) {
    const { xMin, xMax, mode, sc, h, yMap } = view;
    // The vertical scale is the same for every column and channel: derive it once, not per column.
    const amp = (mode === "stacked" || mode === "mid" ? h / 4 : h / 2) / sc;
    for (let ch = 0; ch < 2; ch++) {
      const center = sampleCenterFor(mode, h, ch);
      g.globalAlpha = ch ? 0.55 : 1;
      g.beginPath();
      for (let x = xMin; x < xMax; x++) {
        const at = (x - xMin) * 4 + ch * 2,
          lo = cached.values[at], hi = cached.values[at + 1];
        g.moveTo(x, yMap(center - hi * amp));
        g.lineTo(x, yMap(center - lo * amp));
      }
      g.stroke();
    }
    g.globalAlpha = 1;
  }

  function footerLabels(mode, cont, win, ago) {
    let layoutLabel;
    if (mode === "mid") layoutLabel = "Mid / Side";
    else if (mode === "xy") layoutLabel = "L / R X-Y";
    else layoutLabel = "L / R";
    let ageLabel;
    if (cont) ageLabel = "";
    else if (win.live) ageLabel = " · live";
    else ageLabel = ` · ${ago.toFixed(1)} s ago`;
    return { layoutLabel, ageLabel };
  }

  V.AnalyzerWaveformMath = { channel, triggerStart, pageWindow, rangePeaks };
  V.AnalyzerViews.register("waveform", {
    label: "Waveform",
    settings: [],
    create(pane, ctx) {
      const cap = 4194304, // room for 20 s at 192 kHz, the highest supported rate
        rings = {
          before: {
            l: new Float32Array(cap),
            r: new Float32Array(cap),
            head: 0,
            count: 0,
            total: 0, // monotonic frame count ever fed, for paging (unlike count, this never caps at `cap`)
          },
          after: {
            l: new Float32Array(cap),
            r: new Float32Array(cap),
            head: 0,
            count: 0,
            total: 0,
          },
        };
      for (const ring of Object.values(rings)) {
        ring.peaks = rangePeaks(ring.l, ring.r);
        ring.version = 0;
        ring.replayVersion = 0;
      }
      const envelopes = new Map();
      let lastDrawKey = null;
      let rate = 48000;
      const clockSamples = () => Math.max(0, Math.floor((ctx.clock?.().time || 0) * rate));
      const controls = document.createElement("div");
      controls.className = "an-wave-controls";
      controls.hidden = true;
      controls.innerHTML =
        '<label class="an-wave-field"><span>Layout</span><select aria-label="Waveform layout"><option value="overlay">L/R overlay</option><option value="stacked">L/R stacked</option><option value="mid">Mid/Side</option><option value="xy">X-Y</option></select></label>' +
        '<label class="an-wave-field"><span>Time span</span><select aria-label="Time span" title="A preset page size. The scrollbar below the picture zooms and scrolls further from there."><option value="1" selected>1 s</option><option value="2">2 s</option><option value="5">5 s</option><option value="10">10 s</option><option value="20">20 s</option></select></label>' +
        '<label class="an-wave-field"><span>Scale</span><select aria-label="Vertical scale"><option value="1">±1</option><option value="0.5">±0.5</option><option value="0.1">±0.1</option></select></label>' +
        '<label class="an-wave-field"><span>Trigger</span><select aria-label="Trigger" title="Only used with Continuous scroll. Stabilizes a repeating signal: each redraw starts where it crosses Level while rising or falling, instead of always jumping to the newest samples"><option value="rising" selected>Rising</option><option value="falling">Falling</option></select></label>' +
        '<label class="an-wave-field" title="The level the Trigger looks for a crossing at"><span>Level</span><input aria-label="Trigger level" type="number" min="-1" max="1" step="0.1" value="0"></label>' +
        '<label class="an-wave-scroll" title="Always show the newest audio, sliding continuously. Off by default: instead the window stays a still, static page that fills in as audio arrives, then moves on to the next page."><input type="checkbox" aria-label="Continuous scrolling"> Continuous scroll</label>';
      pane.el.append(controls);
      const live = document.createElement("button");
      live.type = "button";
      live.className = "an-wave-live an-wave-live-solo";
      live.textContent = "Live";
      live.title = "Jump back to the page being analyzed now";
      pane.el.append(live);
      const [layout, time, scale, trigger, level] =
        controls.querySelectorAll("select,input");
      const continuous = controls.querySelector('input[type="checkbox"]');
      const persisted = [layout, time, scale, trigger, level, continuous];
      try {
        const saved = JSON.parse(
          localStorage.getItem("pa-an-waveform") || "[]",
        );
        persisted.forEach((el, i) => {
          if (saved[i] == null) return;
          if (el.type === "checkbox") el.checked = !!saved[i];
          else if (el.tagName !== "SELECT" || [...el.options].some(opt => opt.value === String(saved[i]))) el.value = saved[i];
        });
      } catch {}
      function syncModeUI() {
        const cont = continuous.checked;
        trigger.disabled = !cont;
        level.disabled = !cont;
        live.hidden = cont;
      }
      syncModeUI();
      // The live page's own size in samples: cached so it only changes when the Time Span preset
      // or the scrollbar's own zoom sets it, never silently drifting as more audio piles up.
      let liveSpanSamples = null;
      controls.addEventListener("change", () => {
        try {
          localStorage.setItem(
            "pa-an-waveform",
            JSON.stringify(
              persisted.map((el) => (el.type === "checkbox" ? el.checked : el.value)),
            ),
          );
        } catch {}
        syncModeUI();
        document.dispatchEvent(new CustomEvent('vext:waveform-settings', {detail: {source: controls, values: persisted.map(el => el.type === 'checkbox' ? el.checked : el.value)}}));
        liveSpanSamples = null; // the Time Span select may have changed; re-derive from it
        ctx.setViewport({ x0: 0, x1: 1 });
      });
      const syncSettings = (event) => {
        if (event.detail.source === controls) return;
        persisted.forEach((el, i) => { if (el.type === 'checkbox') el.checked = event.detail.values[i]; else el.value = event.detail.values[i]; });
        syncModeUI();
        liveSpanSamples = null;
        ctx.setViewport({ x0: 0, x1: 1 });
      };
      document.addEventListener('vext:waveform-settings', syncSettings);
      live.addEventListener("click", () => {
        liveSpanSamples = null;
        ctx.setViewport({ x0: 0, x1: 1 });
      });

      // The window currently on screen: while live, a static page sized by the scrollbar's own
      // zoom (cached in liveSpanSamples so it doesn't drift as more audio arrives), filling in and
      // then moving on to the next one, the way a strip-chart recorder does. Once the scrollbar is
      // pulled back from the live edge, the exact sample range it pointed at is kept -- frozen, not
      // recomputed -- so a page being inspected does not itself drift as the live edge moves on.
      let frozenStart = null, frozenEnd = null, lastFx0 = null, lastFx1 = null;
      let lastLx0 = null, lastLx1 = null;
      function computeWindow(v, total) {
        const oldest = Math.max(0, total - cap);
        const domainSpan = Math.max(1, total - oldest);
        // A deep selection near the newest samples is still history. A broad
        // tolerance here would turn a sample-sized selection into a live page.
        const isLive = v.x1 >= 1 - 1e-12;
        if (isLive) {
          frozenStart = null; frozenEnd = null;
          if (liveSpanSamples === null) liveSpanSamples = Math.max(2, Math.floor(rate * Number(time.value)));
          else if (v.x0 !== lastLx0 || v.x1 !== lastLx1) liveSpanSamples = Math.max(2, Math.round((v.x1 - v.x0) * domainSpan));
          lastLx0 = v.x0; lastLx1 = v.x1;
          const n = liveSpanSamples;
          return pageWindow(total, n);
        }
        lastLx0 = null; lastLx1 = null;
        if (frozenStart === null || v.x0 !== lastFx0 || v.x1 !== lastFx1) {
          frozenStart = Math.floor(oldest + v.x0 * domainSpan);
          frozenEnd = Math.ceil(oldest + v.x1 * domainSpan);
          lastFx0 = v.x0; lastFx1 = v.x1;
        }
        return { start: frozenStart, end: frozenEnd, live: false };
      }

      function drawCenterCross(g, w, h) {
        g.clearRect(0, 0, w, h);
        g.strokeStyle = ctx.theme().grid;
        g.lineWidth = 1;
        g.beginPath();
        g.moveTo(0, h / 2);
        g.lineTo(w, h / 2);
        g.moveTo(w / 2, 0);
        g.lineTo(w / 2, h);
        g.stroke();
      }

      function resolveDrawWindow(cont, v, total, n) {
        if (cont) return { start: 0, end: n, live: true };
        const win = computeWindow(v, total);
        live.disabled = win.live;
        live.classList.toggle("is-current", win.live);
        return win;
      }

      // The slice of ring `r` visible this frame: how many samples, where they start, and the
      // sub-range actually backed by captured audio. A static page can include its still-empty
      // future, or history which has fallen out of the ring. Neither may be drawn using
      // unrelated wrapped samples, so a fully-empty range reports null.
      function signalRange(r, cont, win, n) {
        const count = cont ? Math.min(r.count, n) : win.end - win.start;
        const start = cont
          ? triggerStart(r, cap, count, trigger.value, Number(level.value))
          : win.start;
        const availableStart = cont ? 0 : Math.max(0, r.total - r.count - start);
        const availableEnd = cont ? count : Math.min(count, r.total - start);
        if (availableEnd <= availableStart) return null;
        const sampleIndex = (i) => {
          const index = cont ? start + i : r.head - (r.total - (start + i));
          return ((index % cap) + cap) % cap;
        };
        return { count, start, availableStart, availableEnd, sampleIndex };
      }

      // Captured history is immutable until it expires. Appends outside a frozen window need
      // not rebuild its envelope; replay can relocate it.
      function updatePeakCache(sig, r, cont, range) {
        const { start, availableStart, availableEnd, sampleIndex } = range;
        const peakKey = [cont ? r.version : r.replayVersion, start, availableStart,
          availableEnd, sampleIndex(availableStart)].join(',');
        let cached = envelopes.get(sig);
        if (cached?.peakKey !== peakKey) {
          const extrema = r.peaks.query(sampleIndex(availableStart), availableEnd - availableStart);
          cached = {peakKey, peak: Math.max(Math.abs(extrema[0]), Math.abs(extrema[1]), Math.abs(extrema[2]), Math.abs(extrema[3]))};
          envelopes.set(sig, cached);
        }
        return cached;
      }

      // Once samples are farther apart than canvas pixels, draw the actual sample positions.
      // A min/max column becomes a zero-length stroke for a single sample and cannot describe
      // the signal at this resolution.
      function drawSamplePoints(g, sig, r, range, view) {
        const { w, visibleStart, visibleSpan } = view;
        const { availableStart, availableEnd } = range;
        const first = Math.max(availableStart, Math.floor(visibleStart));
        const end = Math.min(availableEnd, Math.ceil(view.visibleEnd) + 1);
        const spacing = w / visibleSpan;
        const geom = { first, end, dots: spacing >= 4 * ctx.dpr(), radius: Math.min(3 * ctx.dpr(), spacing / 4) };
        for (let ch = 0; ch < 2; ch++) drawChannelTrace(g, sig, r, range, view, geom, ch);
        g.globalAlpha = 1;
      }

      // One channel's line (and, zoomed in further, its per-sample dots) within the range
      // drawSamplePoints already resolved. `geom` groups {first, end, dots, radius}.
      function drawChannelTrace(g, sig, r, range, view, geom, ch) {
        const { mode, sc, h, visibleStart, visibleSpan, w, yMap } = view;
        const { first, end, dots, radius } = geom;
        const { sampleIndex } = range;
        const center = sampleCenterFor(mode, h, ch);
        const amp = (mode === "stacked" || mode === "mid" ? h / 4 : h / 2) / sc;
        g.globalAlpha = ch ? 0.55 : 1;
        g.beginPath();
        for (let i = first; i < end; i++) {
          const k = sampleIndex(i), x = (i - visibleStart) / visibleSpan * w,
            y = yMap(center - channel(r.l[k], r.r[k], mode, ch) * amp);
          if (i === first) g.moveTo(x, y);
          else g.lineTo(x, y);
        }
        g.stroke();
        if (!dots) return;
        g.fillStyle = ctx.color(sig);
        g.beginPath();
        for (let i = first; i < end; i++) {
          const k = sampleIndex(i), x = (i - visibleStart) / visibleSpan * w;
          if (x < 0 || x > w) continue;
          const y = yMap(center - channel(r.l[k], r.r[k], mode, ch) * amp);
          g.moveTo(x + radius, y);
          g.arc(x, y, radius, 0, Math.PI * 2);
        }
        g.fill();
      }

      // Draws one signal's trace in whichever of xy / per-sample / envelope modes applies at
      // the current zoom, returning its peak so far (unchanged if nothing was in range).
      function paintSignal(g, sig, r, rc) {
        const range = signalRange(r, rc.cont, rc.win, rc.n);
        if (!range) return 0;
        const cached = updatePeakCache(sig, r, rc.cont, range);
        g.strokeStyle = ctx.color(sig);
        g.lineWidth = Math.max(1, ctx.dpr());
        if (rc.mode === "xy") {
          drawXY(g, r, range, rc);
          return cached.peak;
        }
        // Static pages retain their full time span while filling from left to right.
        // Continuous mode still crops the newest captured samples by the viewport.
        const { count } = range;
        const visibleStart = rc.cont ? rc.v.x0 * count : 0;
        const visibleEnd = rc.cont ? Math.min(count, rc.v.x1 * count) : count;
        if (visibleEnd <= visibleStart) return cached.peak;
        const visibleSpan = rc.cont ? (rc.v.x1 - rc.v.x0) * count : count;
        if (visibleSpan < rc.w * 4) {
          drawSamplePoints(g, sig, r, range, { mode: rc.mode, sc: rc.sc, w: rc.w, h: rc.h,
            visibleStart, visibleEnd, visibleSpan, yMap: rc.yMap });
          return cached.peak;
        }
        const xMin = Math.max(0, Math.floor((range.availableStart - visibleStart) / visibleSpan * rc.w));
        const xMax = Math.min(rc.w, Math.ceil((Math.min(visibleEnd, range.availableEnd) - visibleStart) / visibleSpan * rc.w));
        const view = { xMin, xMax, mode: rc.mode, sc: rc.sc, h: rc.h, w: rc.w,
          visibleStart, visibleEnd, visibleSpan, yMap: rc.yMap };
        ensureEnvelopeValues(cached, r, range, view);
        drawEnvelopeLines(g, cached, view);
        return cached.peak;
      }

      function drawPlayheadLine(g, w, h, total, win) {
        const x = Math.min(w - 0.5, (total - win.start) / (win.end - win.start) * w);
        g.strokeStyle = ctx.theme().text || "#999";
        g.lineWidth = Math.max(1, ctx.dpr());
        g.beginPath();
        g.moveTo(x, 0);
        g.lineTo(x, h);
        g.stroke();
      }

      function drawFooterText(g, w, h, peak, state) {
        const { mode, cont, win, total, scaleValue } = state;
        const ago = cont || win.live ? 0 : (total - win.end) / rate;
        g.fillStyle = ctx.theme().text || "#999";
        g.font = `${12 * ctx.dpr()}px sans-serif`;
        const { layoutLabel, ageLabel } = footerLabels(mode, cont, win, ago);
        g.fillText(
          "Peak " +
            (peak > 0
              ? (20 * Math.log10(peak)).toFixed(1) + " dBFS"
              : "?? dBFS") +
            " · " +
            layoutLabel +
            ageLabel +
            " · ±" +
            scaleValue,
          8 * ctx.dpr(),
          h - 8 * ctx.dpr(),
        );
      }

      function paint(g, w, h, sigs) {
        drawCenterCross(g, w, h);
        const n = Math.max(2, Math.floor(rate * Number(time.value)));
        const v = ctx.viewport();
        const yMap = y => (y / h - v.y0) / (v.y1 - v.y0) * h;
        const cont = continuous.checked;
        const total = Math.max(clockSamples(), rings.before.total, rings.after.total);
        const win = resolveDrawWindow(cont, v, total, n);
        const rc = { cont, win, n, v, w, h, mode: layout.value, sc: Number(scale.value), yMap };
        let peak = 0;
        for (const sig of sigs) {
          const r = rings[sig];
          if (!r?.count) continue;
          peak = Math.max(peak, paintSignal(g, sig, r, rc));
        }
        if (!cont && win.live && rc.mode !== "xy" && total > win.start) drawPlayheadLine(g, w, h, total, win);
        drawFooterText(g, w, h, peak, { mode: rc.mode, cont, win, total, scaleValue: scale.value });
      }
      function hardReset() {
        for (const s of Object.values(rings)) {
          s.head = 0;
          s.count = 0;
          s.total = clockSamples();
          s.peaks.clear();
          s.version++;
        }
        envelopes.clear();
        lastDrawKey = null;
        frozenStart = null; frozenEnd = null; lastFx0 = null; lastFx1 = null;
        lastLx0 = null; lastLx1 = null; liveSpanSamples = null;
        ctx.setViewport({ x0: 0, x1: 1 });
      }
      return {
        feed(sig, frames, n, r, meta) {
          if (r !== rate) { rate = r; hardReset(); }
          const s = rings[sig];
          if (!s) return;
          const replay = !!meta?.replay;
          const at = Number.isFinite(meta?.time) ? Math.max(0, Math.floor(meta.time * rate)) : clockSamples();
          let sampleEnd;

          if (replay) {
            sampleEnd = Math.max(at, s.count + n);
          } else {
            sampleEnd = Math.max(at, (s.count ? s.total : 0) + n);
          }

          const end = sampleEnd;
          const gap = replay || !s.count ? 0 : Math.max(0, end - s.total - n);
          const changedStart = s.head;
          if (gap >= cap) {
            s.l.fill(0); s.r.fill(0);
            s.head = (s.head + gap) % cap;
            s.count = cap;
          } else {
            for (let i = 0; i < gap; i++) {
              s.l[s.head] = 0; s.r[s.head] = 0;
              s.head = (s.head + 1) % cap;
            }
            s.count = Math.min(cap, s.count + gap);
          }
          for (let i = 0; i < n; i++) {
            s.l[s.head] = frames[i * 2];
            s.r[s.head] = frames[i * 2 + 1];
            s.head = (s.head + 1) % cap;
            s.count = Math.min(cap, s.count + 1);
          }
          s.total = end;
          s.peaks.update(changedStart, gap + n);
          s.version++;
          if (replay) s.replayVersion++;
        },
        draw() {
          const signals = ctx.signals(), viewport = ctx.viewport(), theme = ctx.theme();
          const key = JSON.stringify([pane.canvas.width, pane.canvas.height, ctx.dpr(),
            continuous.checked ? 0 : clockSamples(), ...signals.map(sig => [sig, rings[sig]?.version, ctx.color(sig)]),
            viewport.x0, viewport.x1, viewport.y0, viewport.y1, theme.grid, theme.text,
            ...persisted.map(el => el.type === 'checkbox' ? el.checked : el.value)]);
          if (key === lastDrawKey) return;
          paint(
            pane.canvas.getContext("2d"),
            pane.canvas.width,
            pane.canvas.height,
            signals,
          );
          lastDrawKey = key;
        },
        hover() {
          return null;
        },
        // hard=false (likely just a stream stutter, not a real source change): keep the ring (and
        // so the history already scrolled back into) instead of throwing it away on every brief gap.
        reset(hard = true) {
          if (hard) hardReset();
        },
        snapshot(signals, w, h) {
          const c = document.createElement("canvas");
          c.width = w;
          c.height = h;
          paint(c.getContext("2d"), w, h, signals);
          return c;
        },
        destroy() {
          document.removeEventListener('vext:waveform-settings', syncSettings);
          controls.remove();
          live.remove();
        },
      };
    },
  });
})();
