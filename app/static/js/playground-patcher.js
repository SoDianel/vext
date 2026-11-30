/* Patcher edits are optimistically applied and reconciled with the authoritative graph snapshot. */
(function () {
  const V = window.VEXT;
  if (!V) return;
  const BASE = "/api/playground/patcher";
  const TRANSIENT_MS = 4000;
  const esc = (x) => V.escHtml(String(x == null ? "" : x));

  const sendApi = (path, method, body) =>
    V.api(BASE + path, {
      method,
      headers: { "Content-Type": "application/json" },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });

  const svgIcon = (body, size = 14) =>
    `<svg viewBox="0 0 16 16" width="${size}" height="${size}" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">${body}</svg>`;

  const ICON = {
    add: svgIcon('<path d="M8 3v10M3 8h10"/>'),
    save: svgIcon('<path d="M3 3h8l2 2v8H3z"/><path d="M5 3v4h5V3"/><path d="M5 10h6"/>'),
    fit: svgIcon('<circle cx="6.7" cy="6.7" r="4"/><path d="M9.6 9.6L14 14"/><rect x="4.9" y="4.9" width="3.6" height="3.6" rx="0.5"/>'),
    grid: svgIcon('<path d="M2 2h5v5H2zM9 2h5v5H9zM2 9h5v5H2zM9 9h5v5H9z"/>'),
    clear: svgIcon('<path d="M3 4h10M6.5 4V2.5h3V4M4.5 4l.6 9a1 1 0 0 0 1 .9h3.8a1 1 0 0 0 1-.9l.6-9"/>'),
    fullscreen: svgIcon('<path d="M3 6.5V3h3.5M9.5 3H13v3.5M13 9.5V13H9.5M6.5 13H3V9.5"/>'),
    exitFullscreen: svgIcon('<path d="M6.5 3v3.5H3M13 6.5H9.5V3M9.5 13V9.5H13M3 9.5h3.5V13"/>'),
    chevron: svgIcon('<path d="M6 4l4 4-4 4"/>', 10),
    bypass: svgIcon('<path d="M8 2.5v5M4.5 4.2a5 5 0 1 0 7 0"/>', 10),
    remove: svgIcon('<path d="M3 4h10M6.5 4V2.5h3V4M4.5 4l.6 9a1 1 0 0 0 1 .9h3.8a1 1 0 0 0 1-.9l.6-9"/>', 10),
  };

  const BUILTIN_NAMES = {
    input: "General Input",
    output: "General Output",
    analyzer_a: "Analyzer A",
    analyzer_b: "Analyzer B",
    midi: "MIDI",
    router: "Router",
  };

  const BUILTIN_ICONS = {
    input: "&#8599;",
    output: "&#9835;",
    analyzer_a: "A",
    analyzer_b: "B",
    midi: "&#9834;",
    router:
      '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.3"><circle cx="8" cy="8" r="1.6" fill="currentColor" stroke="none"/><path d="M8 6.4V2M8 9.6V14M6.4 8H2M9.6 8H14" stroke-linecap="round"/></svg>',
  };

  function makeId() {
    if (typeof crypto !== "undefined" && crypto.randomUUID) return crypto.randomUUID();
    return String(Date.now()) + Math.random().toString(16).slice(2);
  }

  function cloneJson(v) {
    return JSON.parse(JSON.stringify(v));
  }

  function isInstrumentPlugin(p) {
    return /instrument|synth/i.test(String(p.plugin_type || p.type || p.category || ""));
  }

  function portsOf(n) {
    if (!n) return ["", ""];
    if (n.kind === "input") return ["", "audio"];
    if (n.kind === "output" || n.kind === "analyzer_a" || n.kind === "analyzer_b") {
      return ["audio", ""];
    }
    if (n.kind === "midi") return ["", "midi"];
    if (n.kind === "router") return ["audio", "audio"];
    return [n.instrument ? "midi" : "audio", "audio"];
  }

  function nodeName(n, catalog) {
    if (!n) return "Node";
    const found = catalog.find((p) => String(p.id) === String(n.plugin_id));
    return n.name || found?.name || BUILTIN_NAMES[n.kind] || "Plugin";
  }

  function nodeErrorText(n, statusObj) {
    return n?.error || statusObj?.node_errors?.[n?.id] || "";
  }

  function nodeStatusKind(n, errText) {
    const raw = n?.status || "";
    if (raw === "loading" || raw === "missing" || raw === "unavailable" || raw === "error") {
      return raw;
    }
    return errText ? "error" : "open";
  }

  function midiDeviceLabel(n, devices) {
    if (!n || !n.device) return "";
    const d = devices.find((x) => String(typeof x === "string" ? x : x.id) === String(n.device));
    return d ? (typeof d === "string" ? d : d.name || d.id) : n.device;
  }

  function midiChannelLabel(n) {
    if (!n) return "";
    return n.channel && n.channel !== "all" ? `Ch ${n.channel}` : "All";
  }

  function snapPoint(pos, viewport) {
    if (!viewport.grid) return { x: pos.x, y: pos.y };
    const g = viewport.grid_size || 20;
    return { x: Math.round(pos.x / g) * g, y: Math.round(pos.y / g) * g };
  }

  function isRemovableNode(n) {
    return !!n && ["plugin", "midi", "router"].includes(n.kind);
  }

  function isBypassableNode(n) {
    return !!n && ["plugin", "router"].includes(n.kind);
  }

  function canReachNode(edges, startId, targetId, ignoreEdgeId) {
    const seen = new Set([startId]);
    const queue = [startId];
    while (queue.length) {
      const cur = queue.shift();
      if (cur === targetId) return true;
      for (const e of edges) {
        if (e.id === ignoreEdgeId || e.from !== cur || seen.has(e.to)) continue;
        seen.add(e.to);
        queue.push(e.to);
      }
    }
    return false;
  }

  function validateConnection(graph, fromId, toId, type, ignoreEdgeId) {
    const fromNode = graph.nodes.find((n) => n.id === fromId);
    const toNode = graph.nodes.find((n) => n.id === toId);
    if (!fromNode || !toNode) return "Choose a valid source and target node.";
    if (fromId === toId) return "Cannot connect a node to itself.";
    const [, outType] = portsOf(fromNode);
    const [inType] = portsOf(toNode);
    if (!outType || !inType || outType !== type || inType !== type) {
      if (toNode.kind === "plugin" && toNode.instrument && type === "audio") {
        return "Instruments cannot receive audio input.";
      }
      return `Incompatible port type (${type || outType || "unknown"}).`;
    }
    const dup = graph.edges.some(
      (e) => e.id !== ignoreEdgeId && e.from === fromId && e.to === toId && e.type === type,
    );
    if (dup) return "These ports are already connected.";
    if (canReachNode(graph.edges, toId, fromId, ignoreEdgeId)) {
      return "Feedback loops are not supported.";
    }
    return null;
  }

  function bridgeEdgesLocal(graph, nodeId, presetIds = []) {
    const byId = new Map(graph.nodes.map((n) => [n.id, n]));
    const keep = graph.edges.filter((e) => e.from !== nodeId && e.to !== nodeId);
    const seen = new Set(keep.map((e) => `${e.from}|${e.to}|${e.type}`));
    const ins = graph.edges.filter((e) => e.to === nodeId && e.type === "audio");
    const outs = graph.edges.filter((e) => e.from === nodeId && e.type === "audio");
    const added = [];
    for (const i of ins) {
      for (const o of outs) {
        if (i.from === o.to || seen.has(`${i.from}|${o.to}|audio`)) continue;
        const src = byId.get(i.from);
        const dst = byId.get(o.to);
        if (portsOf(src)[1] !== "audio" || portsOf(dst)[0] !== "audio") continue;
        seen.add(`${i.from}|${o.to}|audio`);
        const edgeId = presetIds[added.length] || makeId();
        added.push({ id: edgeId, from: i.from, to: o.to, type: "audio" });
      }
    }
    return {
      graph: {
        ...graph,
        nodes: graph.nodes.filter((n) => n.id !== nodeId),
        edges: keep.concat(added),
      },
      bridgedEdges: added,
    };
  }

  function computeStatusSummary(s) {
    const st = s?.status || {};
    const nodeErrs = Object.values(st.node_errors || {}).filter(Boolean);
    const snapErrNode = (s?.graph?.nodes || []).find((n) =>
      ["error", "missing", "unavailable"].includes(n.status) || !!n.error,
    );
    const midiFailed = st.midi?.failed || [];
    const midiMissing = st.midi?.missing || [];
    const hasError =
      !st.processing_available ||
      !!st.error ||
      nodeErrs.length > 0 ||
      !!snapErrNode ||
      midiFailed.length > 0 ||
      midiMissing.length > 0;
    let text = "Patcher ready";
    if (st.error) text = st.error;
    else if (nodeErrs.length || snapErrNode) {
      text = "A node reported an error. Select it for details.";
    } else if (midiFailed.length || midiMissing.length) {
      text = "A MIDI device is unavailable or disconnected. Check its assignment.";
    } else if (!st.processing_available) {
      text = "Graph processing is not available. This patch is not processing audio.";
    }
    return { text, isError: hasError };
  }

  function computeFitViewport(nodesList, viewport, width, height, minZ, maxZ) {
    if (!nodesList.length || !width || !height) return viewport;
    const xs = nodesList.map((n) => Number(n.position?.x) || 0);
    const ys = nodesList.map((n) => Number(n.position?.y) || 0);
    const minx = Math.min(...xs);
    const miny = Math.min(...ys);
    const spanX = Math.max(100, Math.max(...xs) - minx + 110);
    const spanY = Math.max(100, Math.max(...ys) - miny + 110);
    const z = Math.max(minZ, Math.min(maxZ, (width - 40) / spanX, (height - 40) / spanY));
    return { ...viewport, x: 20 - minx * z, y: 20 - miny * z, zoom: z };
  }

  function portGlyph(type) {
    return type === "midi" ? "&#9670;" : "&#9679;";
  }

  function buildNodeInnerHtml(n, opts) {
    const { name, catalog, devices, statusKind, errText } = opts;
    const [inType, outType] = portsOf(n);
    const plugin = catalog.find((p) => String(p.id) === String(n.plugin_id));
    const image =
      n.kind === "plugin"
        ? plugin?.has_image
          ? `${V.API_BASE || ""}/api/plugins/${encodeURIComponent(n.plugin_id)}/image`
          : "/static/logo.png"
        : "";
    const devLabel = n.kind === "midi" ? midiDeviceLabel(n, devices) : "";
    const stateBadge =
      statusKind === "loading"
        ? '<span class="patch-node-badge is-loading" aria-hidden="true"><span class="patch-spinner"></span>Loading</span>'
        : ["error", "missing", "unavailable"].includes(statusKind)
          ? `<span class="patch-node-badge is-${statusKind}" title="${esc(errText || statusKind)}">${esc(statusKind.toUpperCase())}</span>`
          : n.bypass
            ? '<span class="patch-node-badge is-bypassed">BYPASSED</span>'
            : "";
    const artBody = image
      ? `<img src="${esc(image)}" alt="" draggable="false" onerror="this.onerror=null;this.src='/static/logo.png'">`
      : `<span>${BUILTIN_ICONS[n.kind] || "&#9673;"}</span>`;
    const devHtml = devLabel
      ? `<span class="patch-midi-device" title="${esc(devLabel)}">${esc(devLabel)}</span>`
      : "";
    const bypassBtn = isBypassableNode(n)
      ? `<button type="button" class="patch-node-bypass ${n.bypass ? "is-bypassed" : ""}" data-node-action="bypass" aria-label="Bypass ${esc(name)}" aria-pressed="${!!n.bypass}" title="${n.bypass ? "Un-bypass" : "Bypass"}">${ICON.bypass}</button>`
      : "";
    const removeBtn = isRemovableNode(n)
      ? `<button type="button" class="patch-node-remove" data-node-action="remove" aria-label="Remove ${esc(name)}" title="Remove">${ICON.remove}</button>`
      : "";
    const inPort = inType
      ? `<button type="button" class="patch-port ${inType}" data-port="in" data-type="${inType}" aria-label="${esc(name)} ${inType} input" title="${inType} input">${portGlyph(inType)}</button>`
      : "<span></span>";
    const outPort = outType
      ? `<button type="button" class="patch-port ${outType}" data-port="out" data-type="${outType}" aria-label="${esc(name)} ${outType} output" title="${outType} output">${portGlyph(outType)}</button>`
      : "";
    const reasonHtml = errText
      ? `<span class="patch-node-reason is-${statusKind}" title="${esc(errText)}">${esc(errText)}</span>`
      : "";
    return `<div class="patch-node-title" data-drag><div class="patch-node-art">${artBody}${devHtml}${bypassBtn}${removeBtn}${stateBadge}</div><span class="patch-node-caption">${esc(name)}</span>${reasonHtml}</div><div class="patch-ports">${inPort}${outPort}</div>`;
  }

  function renderInspectorHtml(node, devices, catalog, errText) {
    const name = nodeName(node, catalog);
    const errBlock = errText
      ? `<p class="patch-inspector-error" role="status">${esc(errText)}</p>`
      : "";
    let controls = "";
    if (node.kind === "midi") {
      const missingOpt =
        node.device &&
        !devices.some((d) => String(typeof d === "string" ? d : d.id) === String(node.device))
          ? `<option value="${esc(node.device)}" selected disabled>${esc(node.device)} (disconnected)</option>`
          : "";
      const devOpts = devices
        .map((d) => {
          const val = typeof d === "string" ? d : d.id;
          const lbl = typeof d === "string" ? d : d.name || d.id;
          return `<option value="${esc(val)}" ${String(val) === String(node.device) ? "selected" : ""}>${esc(lbl)}</option>`;
        })
        .join("");
      const chOpts = Array.from(
        { length: 16 },
        (_, i) =>
          `<option value="${i + 1}" ${Number(node.channel) === i + 1 ? "selected" : ""}>Channel ${i + 1}</option>`,
      ).join("");
      controls = `<div class="patch-controls"><select data-control="device" aria-label="MIDI device"><option value="">Choose device</option>${missingOpt}${devOpts}</select><select data-control="channel" aria-label="MIDI channel"><option value="">All channels</option>${chOpts}</select></div>`;
    }
    return `<div data-node="${esc(node.id)}"><div class="patch-inspector-head"><strong>${esc(name)}</strong><button type="button" data-action="close-inspector" aria-label="Close node details">&#215;</button></div>${errBlock}${controls}</div>`;
  }

  function setStatusDisplay(ctx, text, isError) {
    ctx.statusEl.textContent = text;
    ctx.statusEl.classList.toggle("is-error", !!isError);
  }

  function clearTransientStatus(ctx) {
    if (ctx.transientTimer) {
      clearTimeout(ctx.transientTimer);
      ctx.transientTimer = null;
    }
    ctx.transientStatus = null;
    hideTargetError(ctx);
  }

  function showTransientStatus(ctx, text, isError, durationMs = TRANSIENT_MS) {
    if (ctx.transientTimer) clearTimeout(ctx.transientTimer);
    ctx.transientStatus = { text, isError: !!isError, expiresAt: Date.now() + durationMs };
    setStatusDisplay(ctx, text, isError);
    ctx.transientTimer = setTimeout(() => {
      ctx.transientTimer = null;
      ctx.transientStatus = null;
      hideTargetError(ctx);
      refreshStatusLine(ctx);
    }, durationMs);
  }

  function refreshStatusLine(ctx) {
    if (ctx.transientStatus && Date.now() < ctx.transientStatus.expiresAt) {
      setStatusDisplay(ctx, ctx.transientStatus.text, ctx.transientStatus.isError);
      return;
    }
    if (ctx.activeHint) {
      setStatusDisplay(ctx, ctx.activeHint, false);
      return;
    }
    if (!ctx.state) return;
    const summary = computeStatusSummary(ctx.state);
    setStatusDisplay(ctx, summary.text, summary.isError);
  }

  function showTargetError(ctx, message, clientX, clientY) {
    const el = ctx.connectErrEl;
    if (!el || !message) return;
    el.textContent = message;
    el.hidden = false;
    const r = ctx.canvas.getBoundingClientRect();
    const x = clientX != null ? clientX - r.left + 12 : r.width / 2 - 80;
    const y = clientY != null ? clientY - r.top - 16 : 16;
    const maxX = Math.max(8, ctx.canvas.clientWidth - (el.offsetWidth || 180) - 8);
    const maxY = Math.max(8, ctx.canvas.clientHeight - (el.offsetHeight || 28) - 8);
    el.style.left = Math.max(8, Math.min(maxX, x)) + "px";
    el.style.top = Math.max(8, Math.min(maxY, y)) + "px";
  }

  function hideTargetError(ctx) {
    if (ctx.connectErrEl) ctx.connectErrEl.hidden = true;
  }

  function reportError(ctx, err, targetCoords) {
    const msg = err && err.message ? err.message : String(err);
    showTransientStatus(ctx, msg, true, TRANSIENT_MS);
    if (targetCoords) showTargetError(ctx, msg, targetCoords.x, targetCoords.y);
  }

  function rebuildWorkingState(ctx) {
    if (!ctx.confirmedState) return;
    const workingGraph = cloneJson(ctx.confirmedState.graph);
    for (const op of ctx.pendingOps) op.apply(workingGraph);
    ctx.state = { ...ctx.confirmedState, graph: workingGraph };
  }

  function dismissEmptyHint(ctx) {
    if (ctx.hintTimer) {
      clearTimeout(ctx.hintTimer);
      ctx.hintTimer = null;
    }
    ctx.hintDismissed = true;
    if (ctx.emptyHintEl) ctx.emptyHintEl.hidden = true;
  }

  // Opens the VEXT container of every plugin node the user just added or spliced,
  // as soon as the server reports its instance (container first: hwnd null, then
  // the plugin's own editor window once it is ready).
  function syncAutoOpenNodes(ctx) {
    if (!ctx.autoOpenNodes.size || !ctx.state?.graph?.nodes) return;
    for (const nodeId of [...ctx.autoOpenNodes]) {
      const n = ctx.state.graph.nodes.find((x) => x.id === nodeId);
      if (!n || n.kind !== "plugin" || ["error", "missing", "unavailable"].includes(n.status)) {
        ctx.autoOpenNodes.delete(nodeId);
        if (ctx.pendingFrames.delete(nodeId) && n?.instance_id && window.__TAURI__?.core) {
          window.__TAURI__.core
            .invoke("plugin_frame_close", { pluginId: n.instance_id, mode: "patcher" })
            .catch(() => {});
        }
        continue;
      }
      const title = nodeName(n, ctx.catalog);
      if (n.instance_id && n.editor_hwnd && window.__TAURI__?.core) {
        ctx.autoOpenNodes.delete(nodeId);
        ctx.pendingFrames.delete(nodeId);
        window.__TAURI__.core
          .invoke("plugin_frame_open", {
            pluginId: n.instance_id,
            mode: "patcher",
            name: title,
            hwnd: n.editor_hwnd,
            width: n.editor_width || 0,
            height: n.editor_height || 0,
          })
          .catch((err) => reportError(ctx, err));
      } else if (n.instance_id && !n.editor_hwnd && window.__TAURI__?.core) {
        if (!ctx.pendingFrames.has(nodeId)) {
          ctx.pendingFrames.add(nodeId);
          window.__TAURI__.core
            .invoke("plugin_frame_open", {
              pluginId: n.instance_id,
              mode: "patcher",
              name: title,
              hwnd: null,
              width: 0,
              height: 0,
            })
            .catch(() => {});
        }
      } else if (!n.instance_id && n.status === "open") {
        // Nothing to open (mock server without an instance): stop fast-polling.
        ctx.autoOpenNodes.delete(nodeId);
      }
    }
    if (ctx.autoOpenNodes.size > 0 && !ctx.fastPollTimer && !ctx.destroyed) {
      ctx.fastPollTimer = setTimeout(() => {
        ctx.fastPollTimer = null;
        pollState(ctx);
      }, 250);
    }
  }

  function resetAutoOpen(ctx) {
    ctx.autoOpenNodes.clear();
    ctx.pendingFrames.clear();
    if (ctx.fastPollTimer) {
      clearTimeout(ctx.fastPollTimer);
      ctx.fastPollTimer = null;
    }
  }

  function applyServerSnapshot(ctx, s, { fitFirst = false } = {}) {
    if (ctx.destroyed || !s || !s.graph) return;
    const prevRev = ctx.confirmedState?.revision;
    if (
      ctx.confirmedState &&
      s.mode === ctx.confirmedState.mode &&
      s.revision != null &&
      prevRev != null &&
      s.revision < prevRev
    ) {
      return;
    }
    ctx.confirmedState = cloneJson(s);
    rebuildWorkingState(ctx);
    if (!ctx.pendingOps.some((op) => op.isViewport)) {
      ctx.viewport = { x: 20, y: 20, zoom: 1, ...s.graph.viewport };
    }
    if (fitFirst && ctx.firstGraph) {
      ctx.firstGraph = false;
      requestAnimationFrame(() => {
        if (!ctx.canvas.clientWidth || !ctx.state) return;
        const xs = ctx.state.graph.nodes.map((n) => Number(n.position?.x) || 0);
        const ys = ctx.state.graph.nodes.map((n) => Number(n.position?.y) || 0);
        const overflow =
          Math.max(...xs) * ctx.viewport.zoom + ctx.viewport.x + 100 > ctx.canvas.clientWidth ||
          Math.max(...ys) * ctx.viewport.zoom + ctx.viewport.y + 100 > ctx.canvas.clientHeight;
        if (overflow) {
          ctx.viewport = computeFitViewport(
            ctx.state.graph.nodes,
            ctx.viewport,
            ctx.canvas.clientWidth,
            ctx.canvas.clientHeight,
            0.25,
            1,
          );
          renderAll(ctx);
        }
      });
    }
    if (ctx.hooks.onState) ctx.hooks.onState(s);
    syncAutoOpenNodes(ctx);
    if (ctx.activeCancel) {
      ctx.deferredRender = true;
      return;
    }
    renderAll(ctx);
  }

  async function handleMutationError(ctx, op, e, opts) {
    const { path, isViewport = false, targetCoords } = opts;
    ctx.pendingOps = ctx.pendingOps.filter((x) => x !== op);
    if (e.status === 409) {
      try {
        const latest = await V.api(BASE);
        applyServerSnapshot(ctx, latest);
      } catch (_) {
        rebuildWorkingState(ctx);
        if (!ctx.activeCancel) renderAll(ctx);
      }
      if (isViewport) return;
      const conflictMsg =
        path === "/graph"
          ? "The patch changed elsewhere. The latest graph was loaded; please repeat the layout change."
          : e.message || "Conflict with latest graph. Reloaded.";
      reportError(ctx, conflictMsg, targetCoords);
      return;
    }
    rebuildWorkingState(ctx);
    if (!ctx.activeCancel) renderAll(ctx);
    if (!isViewport) reportError(ctx, e, targetCoords);
  }

  async function mutateOptimistic(ctx, opts) {
    const { path, method, body, applyLocal, isViewport = false, onSuccess, targetCoords } = opts;
    const op = { seq: ++ctx.opSeq, apply: applyLocal || (() => {}), isViewport };
    if (applyLocal) {
      ctx.pendingOps.push(op);
      rebuildWorkingState(ctx);
      if (!ctx.activeCancel) renderAll(ctx);
    }
    ctx.saving++;
    try {
      const payload =
        path === "/graph" && method === "PUT"
          ? { graph: body, revision: ctx.confirmedState?.revision ?? ctx.state.revision }
          : body;
      const res = await sendApi(path, method, payload);
      ctx.pendingOps = ctx.pendingOps.filter((x) => x !== op);
      if (onSuccess) onSuccess(res);
      applyServerSnapshot(ctx, res);
      return res;
    } catch (e) {
      await handleMutationError(ctx, op, e, { path, isViewport, targetCoords });
      return null;
    } finally {
      ctx.saving--;
    }
  }

  function updateOutputMeter(ctx, s) {
    const level = ctx.box.querySelector(".patch-output-level");
    const peak = Math.max(0, Number(s.status?.output_peak) || 0);
    level.querySelector("meter").value = Math.min(1, peak);
    level.querySelector("span").textContent =
      peak > 0 ? `${(20 * Math.log10(peak)).toFixed(1)} dB` : "-inf dB";
    level.classList.toggle("is-clipping", !!s.status?.output_clipping);
  }

  function updateNodeElement(ctx, article, n) {
    const name = nodeName(n, ctx.catalog);
    const errText = nodeErrorText(n, ctx.state.status);
    const statusKind = nodeStatusKind(n, errText);
    const isSel = ctx.selected.has(n.id);
    const classes = ["patch-node"];
    if (isSel) classes.push("is-selected", "selected");
    if (n.bypass) classes.push("is-bypassed");
    if (statusKind !== "open") classes.push("is-" + statusKind);
    article.className = classes.join(" ");
    article.dataset.node = n.id;
    article.tabIndex = 0;
    article.setAttribute("role", "group");

    if (ctx.draggingNodeId !== n.id) {
      article.style.left = (Number(n.position?.x) || 0) + "px";
      article.style.top = (Number(n.position?.y) || 0) + "px";
    }

    let label = name;
    let title = name;
    if (errText) {
      label = `${name}, ${statusKind}: ${errText}`;
      title = `${name}: ${errText}`;
    } else if (n.bypass) {
      label = `${name}, bypassed`;
      title = `${name} (Bypassed)`;
    } else if (statusKind === "loading") {
      label = `${name}, loading`;
      title = `${name} (Loading…)`;
    }
    article.title = title;
    article.setAttribute("aria-label", label);
    if (statusKind === "loading") article.setAttribute("aria-busy", "true");
    else article.removeAttribute("aria-busy");

    const devLabel = n.kind === "midi" ? midiDeviceLabel(n, ctx.devices) : "";
    const plugin = ctx.catalog.find((p) => String(p.id) === String(n.plugin_id));
    const renderKey = [
      name,
      n.kind,
      n.plugin_id || "",
      n.instrument ? 1 : 0,
      devLabel,
      plugin?.has_image ? 1 : 0,
    ].join("|");
    if (article.dataset.renderKey !== renderKey) {
      article.dataset.renderKey = renderKey;
      article.innerHTML = buildNodeInnerHtml(n, {
        name,
        catalog: ctx.catalog,
        devices: ctx.devices,
        statusKind,
        errText,
      });
    } else {
      syncNodeStateElements(article, n, statusKind, errText);
    }
  }

  function syncNodeStateElements(article, n, statusKind, errText) {
    const bypassBtn = article.querySelector('[data-node-action="bypass"]');
    if (bypassBtn) {
      bypassBtn.classList.toggle("is-bypassed", !!n.bypass);
      bypassBtn.setAttribute("aria-pressed", String(!!n.bypass));
      bypassBtn.title = n.bypass ? "Un-bypass" : "Bypass";
    }
    const art = article.querySelector(".patch-node-art");
    if (art) {
      let badge = art.querySelector(".patch-node-badge");
      let badgeHtml = "";
      if (statusKind === "loading") {
        badgeHtml = '<span class="patch-node-badge is-loading" aria-hidden="true"><span class="patch-spinner"></span>Loading</span>';
      } else if (["error", "missing", "unavailable"].includes(statusKind)) {
        badgeHtml = `<span class="patch-node-badge is-${statusKind}" title="${esc(errText || statusKind)}">${esc(statusKind.toUpperCase())}</span>`;
      } else if (n.bypass) {
        badgeHtml = '<span class="patch-node-badge is-bypassed">BYPASSED</span>';
      }
      if (badgeHtml) {
        if (!badge) {
          art.insertAdjacentHTML("beforeend", badgeHtml);
        } else {
          badge.outerHTML = badgeHtml;
        }
      } else if (badge) {
        badge.remove();
      }
    }
    const titleWrap = article.querySelector(".patch-node-title");
    if (titleWrap) {
      let reasonEl = titleWrap.querySelector(".patch-node-reason");
      if (errText) {
        if (!reasonEl) {
          reasonEl = document.createElement("span");
          titleWrap.appendChild(reasonEl);
        }
        reasonEl.className = `patch-node-reason is-${statusKind}`;
        reasonEl.title = errText;
        reasonEl.textContent = errText;
      } else if (reasonEl) {
        reasonEl.remove();
      }
    }
  }

  function renderNodesInPlace(ctx) {
    const existing = new Map();
    for (const el of ctx.nodesEl.children) {
      if (el.dataset?.node) existing.set(el.dataset.node, el);
    }
    const desiredIds = new Set();
    for (const n of ctx.state.graph.nodes) {
      desiredIds.add(n.id);
      let article = existing.get(n.id);
      if (!article) {
        article = document.createElement("article");
        ctx.nodesEl.appendChild(article);
      }
      updateNodeElement(ctx, article, n);
    }
    for (const [id, el] of existing) {
      if (!desiredIds.has(id)) el.remove();
    }
  }

  function renderInspector(ctx) {
    const inspector = ctx.q(".patch-inspector");
    const selNodes = ctx.state.graph.nodes.filter((n) => ctx.selected.has(n.id));
    const selEdges = ctx.state.graph.edges.filter((e) => ctx.selected.has(e.id));
    const single = selNodes.length === 1 && selEdges.length === 0 ? selNodes[0] : null;
    const errText = single ? nodeErrorText(single, ctx.state.status) : "";
    const showMidi = single && single.kind === "midi" && ctx.inspectorOpenFor === single.id;
    const showError = single && !!errText;
    inspector.hidden = !showMidi && !showError;
    if (inspector.hidden) return;
    const key = `${single.id}|${single.device || ""}|${single.channel || ""}|${errText}|${ctx.devices.length}`;
    if (inspector.dataset.renderKey === key) return;
    inspector.dataset.renderKey = key;
    inspector.innerHTML = renderInspectorHtml(single, ctx.devices, ctx.catalog, errText);
  }

  function measurePortCache(ctx, edges) {
    const wr = ctx.world.getBoundingClientRect();
    const z = ctx.viewport.zoom || 1;
    const outCache = new Map();
    const inCache = new Map();
    for (const e of edges) {
      if (!outCache.has(e.from)) {
        const el = ctx.nodesEl.querySelector(
          `[data-node="${CSS.escape(String(e.from))}"] [data-port="out"]`,
        );
        if (el) {
          const r = el.getBoundingClientRect();
          outCache.set(e.from, {
            x: (r.right - wr.left) / z,
            y: (r.top + r.height / 2 - wr.top) / z,
          });
        }
      }
      if (!inCache.has(e.to)) {
        const el = ctx.nodesEl.querySelector(
          `[data-node="${CSS.escape(String(e.to))}"] [data-port="in"]`,
        );
        if (el) {
          const r = el.getBoundingClientRect();
          inCache.set(e.to, {
            x: (r.left - wr.left) / z,
            y: (r.top + r.height / 2 - wr.top) / z,
          });
        }
      }
    }
    return { outCache, inCache };
  }

  function createWireGroup(e) {
    const ns = "http://www.w3.org/2000/svg";
    const g = document.createElementNS(ns, "g");
    g.dataset.edgeGroup = e.id;
    const vis = document.createElementNS(ns, "path");
    vis.dataset.edge = e.id;
    vis.setAttribute("aria-hidden", "true");
    const hit = document.createElementNS(ns, "path");
    hit.dataset.edge = e.id;
    hit.setAttribute("tabindex", "0");
    hit.setAttribute("role", "button");
    g.append(vis, hit);
    return g;
  }

  function updateWireGroup(ctx, g, e, p1, p2, nodesById) {
    const dx = Math.max(35, Math.abs(p2.x - p1.x) * 0.5);
    const d = `M ${p1.x} ${p1.y} C ${p1.x + dx} ${p1.y}, ${p2.x - dx} ${p2.y}, ${p2.x} ${p2.y}`;
    const fromNode = nodesById.get(e.from);
    const toNode = nodesById.get(e.to);
    const isSel = ctx.selected.has(e.id);
    const isBypassed = !!fromNode?.bypass;
    const isBridged = ctx.bridgedEdgeIds.has(e.id);
    const isRerouting = ctx.wireDrag?.rerouteEdge?.id === e.id;

    const vis = g.children[0];
    const hit = g.children[1];
    const visCls = ["patch-wire", e.type];
    if (isSel) visCls.push("is-selected", "selected");
    if (isBypassed) visCls.push("is-bypassed");
    if (isBridged) visCls.push("is-bridged");
    if (isRerouting) visCls.push("is-rerouting");

    vis.setAttribute("d", d);
    vis.setAttribute("class", visCls.join(" "));

    const hitCls = ["patch-wire", "patch-wire-hit", e.type];
    if (isSel) hitCls.push("is-selected", "selected");
    if (isRerouting) hitCls.push("is-rerouting");
    hit.setAttribute("d", d);
    hit.setAttribute("class", hitCls.join(" "));

    const typeName = e.type === "midi" ? "MIDI" : "Audio";
    const fromName = nodeName(fromNode, ctx.catalog);
    const toName = nodeName(toNode, ctx.catalog);
    hit.setAttribute("aria-label", `${typeName} cable from ${fromName} to ${toName}`);

    const labelText = e.type === "midi" ? midiChannelLabel(fromNode) : "";
    let textEl = g.children[2];
    if (labelText) {
      if (!textEl) {
        textEl = document.createElementNS("http://www.w3.org/2000/svg", "text");
        textEl.setAttribute("class", "patch-wire-label");
        g.appendChild(textEl);
      }
      textEl.setAttribute("x", String(p1.x + 6));
      textEl.setAttribute("y", String(p1.y - 8));
      textEl.textContent = labelText;
    } else if (textEl) {
      textEl.remove();
    }
  }

  function drawWires(ctx) {
    if (!ctx.state) return;
    const edges = ctx.state.graph.edges;
    const nodesById = new Map(ctx.state.graph.nodes.map((n) => [n.id, n]));
    const { outCache, inCache } = measurePortCache(ctx, edges);
    const existing = new Map();
    for (const g of ctx.wires.children) {
      if (g.dataset?.edgeGroup) existing.set(g.dataset.edgeGroup, g);
    }
    const desired = new Set();
    for (const e of edges) {
      const p1 = outCache.get(e.from);
      const p2 = inCache.get(e.to);
      if (!p1 || !p2) continue;
      desired.add(e.id);
      let g = existing.get(e.id);
      if (!g) {
        g = createWireGroup(e);
        ctx.wires.appendChild(g);
      }
      updateWireGroup(ctx, g, e, p1, p2, nodesById);
    }
    for (const [id, g] of existing) {
      if (!desired.has(id)) g.remove();
    }
  }

  function renderAll(ctx) {
    if (!ctx.state) return;
    ctx.host.querySelectorAll("[data-mode]").forEach((b) => {
      const on = b.dataset.mode === ctx.state.mode;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", String(on));
    });
    const patch = ctx.state.mode === "patcher";
    ctx.single.hidden = patch;
    ctx.box.hidden = !patch;
    ctx.hooks.onLayout();

    refreshStatusLine(ctx);
    updateOutputMeter(ctx, ctx.state);

    const gridSize = (ctx.viewport.grid_size || 20) * ctx.viewport.zoom;
    ctx.canvas.classList.toggle("has-grid", !!ctx.viewport.grid);
    ctx.canvas.style.backgroundSize = `${gridSize}px ${gridSize}px`;
    ctx.canvas.style.backgroundPosition = `${ctx.viewport.x}px ${ctx.viewport.y}px`;
    ctx.q("[data-action=grid]").setAttribute("aria-pressed", String(!!ctx.viewport.grid));
    ctx.world.style.transform = `translate(${ctx.viewport.x}px,${ctx.viewport.y}px) scale(${ctx.viewport.zoom})`;

    renderNodesInPlace(ctx);
    renderInspector(ctx);
    if (ctx.emptyHintEl) {
      const hasAdded = ctx.state.graph.nodes.some((n) => isRemovableNode(n));
      if (hasAdded) ctx.hintDismissed = true;
      ctx.emptyHintEl.hidden = ctx.hintDismissed || hasAdded;
      if (!ctx.emptyHintEl.hidden && !ctx.hintTimer) {
        ctx.hintTimer = setTimeout(() => dismissEmptyHint(ctx), 4500);
      }
    }
    ctx.renderedGraph = JSON.stringify({
      graph: ctx.state.graph,
      errors: ctx.state.status?.node_errors,
    });
    drawWires(ctx);
  }

  function localPoint(ctx, clientX, clientY) {
    const wr = ctx.world.getBoundingClientRect();
    return {
      x: (clientX - wr.left) / ctx.viewport.zoom,
      y: (clientY - wr.top) / ctx.viewport.zoom,
    };
  }

  function worldPoint(ctx, clientX, clientY) {
    const r = ctx.canvas.getBoundingClientRect();
    return {
      x: (clientX - r.left - ctx.viewport.x) / ctx.viewport.zoom,
      y: (clientY - r.top - ctx.viewport.y) / ctx.viewport.zoom,
    };
  }

  function markBridgedAnimation(ctx, ids) {
    if (!ids.length) return;
    for (const id of ids) ctx.bridgedEdgeIds.add(id);
    setTimeout(() => {
      for (const id of ids) ctx.bridgedEdgeIds.delete(id);
      if (!ctx.destroyed && ctx.state) drawWires(ctx);
    }, 800);
  }

  function formatBridgeStatus(ctx, removedName, bridgedEdges) {
    if (!bridgedEdges.length) return `Removed ${removedName}`;
    const byId = new Map(ctx.state.graph.nodes.map((n) => [n.id, n]));
    if (bridgedEdges.length === 1) {
      const e = bridgedEdges[0];
      const a = nodeName(byId.get(e.from), ctx.catalog);
      const b = nodeName(byId.get(e.to), ctx.catalog);
      return `Removed ${removedName} — ${a} is now connected to ${b}`;
    }
    return `Removed ${removedName} — bridged ${bridgedEdges.length} connections`;
  }

  async function removeNode(ctx, id) {
    const n = ctx.state?.graph?.nodes.find((x) => x.id === id);
    if (!n || !isRemovableNode(n)) return null;
    const removedName = nodeName(n, ctx.catalog);
    const localBridge = bridgeEdgesLocal(ctx.state.graph, id);
    const tempBridgedIds = localBridge.bridgedEdges.map((e) => e.id);
    markBridgedAnimation(ctx, tempBridgedIds);
    ctx.selected.delete(id);
    ctx.autoOpenNodes.delete(id);
    ctx.pendingFrames.delete(id);
    if (ctx.inspectorOpenFor === id) ctx.inspectorOpenFor = null;
    showTransientStatus(ctx, formatBridgeStatus(ctx, removedName, localBridge.bridgedEdges), false);

    const result = await mutateOptimistic(ctx, {
      path: "/nodes/" + encodeURIComponent(id),
      method: "DELETE",
      applyLocal(g) {
        const res = bridgeEdgesLocal(g, id, tempBridgedIds);
        g.nodes = res.graph.nodes;
        g.edges = res.graph.edges;
      },
      onSuccess(res) {
        if (Array.isArray(res?.bridged) && res.bridged.length) {
          markBridgedAnimation(ctx, res.bridged);
        }
      },
    });
    if (result && n.instance_id && window.__TAURI__?.core) {
      window.__TAURI__.core
        .invoke("plugin_frame_close", {
          pluginId: n.instance_id,
          mode: "patcher",
          dispose: true,
        })
        .catch((err) => reportError(ctx, err));
    }
    return result;
  }

  async function removeEdge(ctx, edgeId) {
    const edge = ctx.state?.graph?.edges.find((x) => x.id === edgeId);
    if (!edge) return null;
    ctx.selected.delete(edgeId);
    return mutateOptimistic(ctx, {
      path: "/edges/" + encodeURIComponent(edgeId),
      method: "DELETE",
      applyLocal(g) {
        g.edges = g.edges.filter((x) => x.id !== edgeId);
      },
    });
  }

  async function deleteSelection(ctx) {
    const ids = [...ctx.selected];
    ctx.selected = new Set();
    const nodeIds = ids.filter((id) =>
      isRemovableNode(ctx.state?.graph?.nodes.find((n) => n.id === id)),
    );
    const edgeIds = ids.filter((id) => ctx.state?.graph?.edges.some((e) => e.id === id));
    for (const nid of nodeIds) {
      await removeNode(ctx, nid);
    }
    for (const eid of edgeIds) {
      if (!ctx.state?.graph?.edges.some((e) => e.id === eid)) continue;
      await removeEdge(ctx, eid);
    }
    if (ctx.canvas.isConnected && !ctx.box.contains(document.activeElement)) {
      ctx.canvas.focus();
    }
  }

  async function openNodeThing(ctx, id) {
    const n0 = ctx.state?.graph?.nodes.find((x) => x.id === id);
    if (!n0) return;
    if (n0.kind !== "plugin") {
      if (n0.kind === "midi") ctx.inspectorOpenFor = id;
      selectOnly(ctx, id, n0.kind === "midi");
      return;
    }
    if (n0.instance_id && !n0.editor_hwnd && n0.status === "loading") {
      // Still loading: POST /nodes/{id}/editor would 409. Let the poll open it.
      ctx.autoOpenNodes.add(id);
      syncAutoOpenNodes(ctx);
      return;
    }
    const pendingName = n0.name || ctx.catalog.find((p) => p.id === n0.plugin_id)?.name || "Plugin";
    const openedPending = !!(n0.instance_id && !n0.editor_hwnd && window.__TAURI__?.core);
    if (openedPending) {
      window.__TAURI__.core
        .invoke("plugin_frame_open", {
          pluginId: n0.instance_id,
          mode: "patcher",
          name: pendingName,
          hwnd: null,
          width: 0,
          height: 0,
        })
        .catch(() => {});
    }
    const result = await mutateOptimistic(ctx, {
      path: "/nodes/" + encodeURIComponent(id) + "/editor",
      method: "POST",
    });
    const n = result?.graph?.nodes.find((x) => x.id === id);
    if (n?.instance_id && n.editor_hwnd && window.__TAURI__?.core) {
      window.__TAURI__.core
        .invoke("plugin_frame_open", {
          pluginId: n.instance_id,
          mode: "patcher",
          name: n.name || ctx.catalog.find((p) => p.id === n.plugin_id)?.name || "Plugin",
          hwnd: n.editor_hwnd,
          width: n.editor_width || 0,
          height: n.editor_height || 0,
        })
        .catch((err) => reportError(ctx, err));
    } else if (openedPending && n0.instance_id && window.__TAURI__?.core) {
      window.__TAURI__.core
        .invoke("plugin_frame_close", { pluginId: n0.instance_id, mode: "patcher" })
        .catch(() => {});
    }
  }

  function toggleBypass(ctx, n) {
    const next = !n.bypass;
    return mutateOptimistic(ctx, {
      path: "/nodes/" + encodeURIComponent(n.id) + "/controls",
      method: "PATCH",
      body: { bypass: next },
      applyLocal(g) {
        const target = g.nodes.find((x) => x.id === n.id);
        if (target) target.bypass = next;
      },
    });
  }

  function selectOnly(ctx, id, keepInspector = false) {
    if (!keepInspector) ctx.inspectorOpenFor = null;
    ctx.selected = new Set([id]);
    renderAll(ctx);
  }

  function selectToggle(ctx, id) {
    ctx.inspectorOpenFor = null;
    const next = new Set(ctx.selected);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    ctx.selected = next;
    renderAll(ctx);
  }

  function clearSelection(ctx) {
    ctx.inspectorOpenFor = null;
    if (!ctx.selected.size) return;
    ctx.selected = new Set();
    renderAll(ctx);
  }

  function findSnapPort(ctx, clientX, clientY, portKind, portType) {
    const direct = document.elementFromPoint(clientX, clientY)?.closest?.(`[data-port="${portKind}"]`);
    if (direct && direct.dataset.type === portType) return direct;
    let best = null;
    let bestDist = 20;
    const candidates = ctx.nodesEl.querySelectorAll(
      `[data-port="${portKind}"][data-type="${portType}"]`,
    );
    for (const el of candidates) {
      const r = el.getBoundingClientRect();
      const cx = r.left + r.width / 2;
      const cy = r.top + r.height / 2;
      const dist = Math.hypot(clientX - cx, clientY - cy);
      if (dist < bestDist) {
        bestDist = dist;
        best = el;
      }
    }
    return best;
  }

  function updateGhost(ctx, clientX, clientY) {
    ctx.nodesEl.querySelectorAll(".is-drop-target").forEach((x) => x.classList.remove("is-drop-target"));
    if (!ctx.wireDrag) {
      ctx.ghost.setAttribute("d", "");
      return;
    }
    const targetPort = ctx.wireDrag.targetPort || "in";
    const fixedPortKind = targetPort === "in" ? "out" : "in";
    const el = ctx.nodesEl.querySelector(
      `[data-node="${CSS.escape(ctx.wireDrag.id)}"] [data-port="${fixedPortKind}"]`,
    );
    if (!el) {
      ctx.ghost.setAttribute("d", "");
      return;
    }
    const a = el.getBoundingClientRect();
    const pFixed = localPoint(ctx, a.left + a.width / 2, a.top + a.height / 2);
    const pCursor = localPoint(ctx, clientX, clientY);
    const p1 = targetPort === "in" ? pFixed : pCursor;
    const p2 = targetPort === "in" ? pCursor : pFixed;
    const dx = Math.max(35, Math.abs(p2.x - p1.x) * 0.5);
    ctx.ghost.setAttribute("d", `M ${p1.x} ${p1.y} C ${p1.x + dx} ${p1.y}, ${p2.x - dx} ${p2.y}, ${p2.x} ${p2.y}`);

    const candidate = findSnapPort(ctx, clientX, clientY, targetPort, ctx.wireDrag.type);
    if (candidate && candidate.closest("[data-node]").dataset.node !== ctx.wireDrag.id) {
      candidate.classList.add("is-drop-target");
    }
  }

  function cancelWireDrag(ctx) {
    const hadReroute = !!ctx.wireDrag?.rerouteEdge;
    ctx.wireDrag = null;
    ctx.activeHint = null;
    if (ctx.activeCancel) {
      const fn = ctx.activeCancel;
      ctx.activeCancel = null;
      fn();
    }
    ctx.ghost.setAttribute("d", "");
    ctx.nodesEl.querySelectorAll(".is-drop-target").forEach((x) => x.classList.remove("is-drop-target"));
    if (hadReroute) drawWires(ctx);
    refreshStatusLine(ctx);
  }

  async function commitConnection(ctx, fromId, toId, type, opts = {}) {
    const { rerouteEdge = null, targetCoords = null } = opts;
    const err = validateConnection(ctx.state.graph, fromId, toId, type, rerouteEdge?.id);
    if (err) {
      reportError(ctx, { message: err }, targetCoords);
      return false;
    }
    if (rerouteEdge) {
      return commitReroute(ctx, rerouteEdge, fromId, toId, targetCoords);
    }
    const tempEdge = { id: makeId(), from: fromId, to: toId, type };
    cancelWireDrag(ctx);
    clearTransientStatus(ctx);
    const res = await mutateOptimistic(ctx, {
      path: "/edges",
      method: "POST",
      body: { from: fromId, to: toId, type },
      targetCoords,
      applyLocal(g) {
        if (!g.edges.some((e) => e.from === fromId && e.to === toId && e.type === type)) {
          g.edges.push({ ...tempEdge });
        }
      },
    });
    return !!res;
  }

  async function commitReroute(ctx, oldEdge, fromId, toId, targetCoords) {
    if (oldEdge.from === fromId && oldEdge.to === toId) {
      cancelWireDrag(ctx);
      return true;
    }
    const tempEdge = { id: makeId(), from: fromId, to: toId, type: oldEdge.type };
    cancelWireDrag(ctx);
    clearTransientStatus(ctx);
    const op = {
      seq: ++ctx.opSeq,
      apply(g) {
        g.edges = g.edges.filter((e) => e.id !== oldEdge.id);
        g.edges.push({ ...tempEdge });
      },
    };
    ctx.pendingOps.push(op);
    rebuildWorkingState(ctx);
    renderAll(ctx);
    ctx.saving++;
    try {
      const added = await sendApi("/edges", "POST", { from: fromId, to: toId, type: oldEdge.type });
      const res = await sendApi("/edges/" + encodeURIComponent(oldEdge.id), "DELETE").catch(() => added);
      ctx.pendingOps = ctx.pendingOps.filter((x) => x !== op);
      applyServerSnapshot(ctx, res);
      return true;
    } catch (e) {
      await handleMutationError(ctx, op, e, { path: "/edges", targetCoords });
      return false;
    } finally {
      ctx.saving--;
    }
  }

  async function tryConnectPort(ctx, portEl, fallbackCoords) {
    if (!ctx.wireDrag) return;
    const nodeId = portEl.closest("[data-node]").dataset.node;
    const targetPort = ctx.wireDrag.targetPort || "in";
    const r = portEl.getBoundingClientRect();
    const coords = fallbackCoords || { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    if (portEl.dataset.port !== targetPort || portEl.dataset.type !== ctx.wireDrag.type) {
      reportError(ctx, { message: `Choose a compatible ${ctx.wireDrag.type} ${targetPort === "in" ? "input" : "output"}.` }, coords);
      if (ctx.wireDrag.rerouteEdge) cancelWireDrag(ctx);
      return;
    }
    const fromId = targetPort === "in" ? ctx.wireDrag.id : nodeId;
    const toId = targetPort === "in" ? nodeId : ctx.wireDrag.id;
    const rerouteEdge = ctx.wireDrag.rerouteEdge || null;
    const ok = await commitConnection(ctx, fromId, toId, ctx.wireDrag.type, {
      rerouteEdge,
      targetCoords: coords,
    });
    if (!ok && rerouteEdge) cancelWireDrag(ctx);
  }

  function startRerouteDrag(ctx, edge, targetPort, startEvent) {
    const fixedId = targetPort === "in" ? edge.from : edge.to;
    ctx.wireDrag = { id: fixedId, type: edge.type, targetPort, rerouteEdge: edge };
    ctx.activeHint = `Drop on a compatible ${edge.type} ${targetPort === "in" ? "input" : "output"}. Escape cancels.`;
    refreshStatusLine(ctx);
    drawWires(ctx);
    updateGhost(ctx, startEvent.clientX, startEvent.clientY);
    bindWirePointerFinish(ctx, startEvent.pointerId, true);
  }

  function capturePointer(ctx, pointerId) {
    if (pointerId == null) return;
    try {
      ctx.canvas.setPointerCapture(pointerId);
    } catch (_) {
      /* Synthetic pointer events or inactive pointers cannot be captured. */
    }
  }

  function bindWirePointerFinish(ctx, pointerId, isDrag) {
    capturePointer(ctx, pointerId);
    let moved = isDrag;
    const start = { x: 0, y: 0 };
    const move = (ev) => {
      if (!moved) {
        if (!start.x && !start.y) {
          start.x = ev.clientX;
          start.y = ev.clientY;
        }
        if (Math.hypot(ev.clientX - start.x, ev.clientY - start.y) > 4) moved = true;
      }
      if (ctx.wireDrag) updateGhost(ctx, ev.clientX, ev.clientY);
    };
    const cleanup = () => {
      ctx.canvas.removeEventListener("pointermove", move);
      ctx.canvas.removeEventListener("pointerup", up);
      ctx.canvas.removeEventListener("pointercancel", cancel);
      ctx.activeCancel = null;
      flushDeferredRender(ctx);
    };
    const up = (ev) => {
      cleanup();
      if (!ctx.wireDrag) return;
      const targetPort = ctx.wireDrag.targetPort || "in";
      const portEl = findSnapPort(ctx, ev.clientX, ev.clientY, targetPort, ctx.wireDrag.type);
      if (portEl) {
        tryConnectPort(ctx, portEl, { x: ev.clientX, y: ev.clientY });
      } else if (moved) {
        cancelWireDrag(ctx);
      }
    };
    const cancel = () => {
      cleanup();
      if (ctx.wireDrag) cancelWireDrag(ctx);
    };
    ctx.activeCancel = cancel;
    ctx.on(ctx.canvas, "pointermove", move);
    ctx.on(ctx.canvas, "pointerup", up);
    ctx.on(ctx.canvas, "pointercancel", cancel);
  }

  function startWireDrag(ctx, e, portEl) {
    const article = portEl.closest("[data-node]");
    ctx.wireDrag = { id: article.dataset.node, type: portEl.dataset.type, targetPort: "in" };
    ctx.activeHint = `Drag to a ${ctx.wireDrag.type} input, or click one. Press Escape to cancel.`;
    refreshStatusLine(ctx);
    updateGhost(ctx, e.clientX, e.clientY);
    bindWirePointerFinish(ctx, e.pointerId, false);
  }

  function startPendingWireOrCableGesture(ctx, e, onClick, onDrag) {
    const start = { x: e.clientX, y: e.clientY };
    let moved = false;
    capturePointer(ctx, e.pointerId);
    const cleanup = () => {
      ctx.canvas.removeEventListener("pointermove", move);
      ctx.canvas.removeEventListener("pointerup", up);
      ctx.canvas.removeEventListener("pointercancel", cancel);
      ctx.activeCancel = null;
    };
    const move = (ev) => {
      if (!moved && Math.hypot(ev.clientX - start.x, ev.clientY - start.y) > 4) {
        moved = true;
        cleanup();
        onDrag(ev);
      }
    };
    const up = (ev) => {
      cleanup();
      if (!moved && onClick) onClick(ev);
    };
    const cancel = () => {
      cleanup();
    };
    ctx.activeCancel = cancel;
    ctx.on(ctx.canvas, "pointermove", move);
    ctx.on(ctx.canvas, "pointerup", up);
    ctx.on(ctx.canvas, "pointercancel", cancel);
  }

  function flushDeferredRender(ctx) {
    if (ctx.deferredRender) {
      ctx.deferredRender = false;
      renderAll(ctx);
    }
  }

  function startNodeDrag(ctx, e, article) {
    const id = article.dataset.node;
    const node = ctx.state.graph.nodes.find((x) => x.id === id);
    if (!node) return;
    const original = { x: Number(node.position?.x) || 0, y: Number(node.position?.y) || 0 };
    const start = { x: e.clientX, y: e.clientY };
    let moved = false;
    let rafId = 0;
    let pendingPos = null;
    ctx.draggingNodeId = id;
    capturePointer(ctx, e.pointerId);

    const applyFrame = () => {
      rafId = 0;
      if (!pendingPos || !article.isConnected) return;
      article.style.left = pendingPos.x + "px";
      article.style.top = pendingPos.y + "px";
      const cur = ctx.state?.graph?.nodes.find((x) => x.id === id);
      if (cur) cur.position = { ...pendingPos };
      drawWires(ctx);
    };

    const move = (ev) => {
      const dx = ev.clientX - start.x;
      const dy = ev.clientY - start.y;
      if (!moved && Math.hypot(dx, dy) > 3) moved = true;
      if (!moved) return;
      pendingPos = {
        x: original.x + dx / ctx.viewport.zoom,
        y: original.y + dy / ctx.viewport.zoom,
      };
      if (!rafId) rafId = requestAnimationFrame(applyFrame);
    };

    const cleanup = () => {
      if (rafId) {
        cancelAnimationFrame(rafId);
        rafId = 0;
      }
      ctx.canvas.removeEventListener("pointermove", move);
      ctx.canvas.removeEventListener("pointerup", finish);
      ctx.canvas.removeEventListener("pointercancel", cancel);
      ctx.activeCancel = null;
      ctx.draggingNodeId = null;
    };

    const finish = async (ev) => {
      cleanup();
      if (!moved) {
        handleNodeClick(ctx, ev, id);
        flushDeferredRender(ctx);
        return;
      }
      ctx.lastClick = null;
      const raw = {
        x: original.x + (ev.clientX - start.x) / ctx.viewport.zoom,
        y: original.y + (ev.clientY - start.y) / ctx.viewport.zoom,
      };
      const pos = snapPoint(raw, ctx.viewport);
      article.style.left = pos.x + "px";
      article.style.top = pos.y + "px";
      ctx.deferredRender = false;
      await mutateOptimistic(ctx, {
        path: "/nodes/" + encodeURIComponent(id) + "/controls",
        method: "PATCH",
        body: { position: pos },
        applyLocal(g) {
          const target = g.nodes.find((x) => x.id === id);
          if (target) target.position = { ...pos };
        },
      });
    };

    const cancel = () => {
      cleanup();
      const cur = ctx.state?.graph?.nodes.find((x) => x.id === id);
      if (cur) cur.position = { ...original };
      renderAll(ctx);
    };

    ctx.activeCancel = cancel;
    ctx.on(ctx.canvas, "pointermove", move);
    ctx.on(ctx.canvas, "pointerup", finish);
    ctx.on(ctx.canvas, "pointercancel", cancel);
  }

  function handleNodeClick(ctx, ev, id) {
    if (ev.shiftKey || ev.ctrlKey || ev.metaKey) {
      selectToggle(ctx, id);
      ctx.lastClick = null;
      return;
    }
    const now = Date.now();
    if (ctx.lastClick && ctx.lastClick.id === id && now - ctx.lastClick.time < 450) {
      ctx.lastClick = null;
      openNodeThing(ctx, id);
      return;
    }
    selectOnly(ctx, id);
    ctx.lastClick = { id, time: now };
  }

  function startMarquee(ctx, e) {
    const additive = e.shiftKey || e.ctrlKey || e.metaKey;
    const baseline = additive ? new Set(ctx.selected) : new Set();
    const r = ctx.canvas.getBoundingClientRect();
    const start = { x: e.clientX - r.left, y: e.clientY - r.top };
    let moved = false;
    capturePointer(ctx, e.pointerId);

    const updateMarqueeSelection = (x, y, w, h) => {
      const sel = new Set(baseline);
      for (const n of ctx.state.graph.nodes) {
        const el = ctx.nodesEl.querySelector(`[data-node="${CSS.escape(n.id)}"]`);
        if (!el) continue;
        const er = el.getBoundingClientRect();
        const ex = er.left - r.left;
        const ey = er.top - r.top;
        if (ex < x + w && ex + er.width > x && ey < y + h && ey + er.height > y) sel.add(n.id);
      }
      ctx.selected = sel;
      for (const el of ctx.nodesEl.children) {
        const on = sel.has(el.dataset.node);
        el.classList.toggle("is-selected", on);
        el.classList.toggle("selected", on);
      }
    };

    const move = (ev) => {
      const cx = ev.clientX - r.left;
      const cy = ev.clientY - r.top;
      if (!moved && Math.hypot(cx - start.x, cy - start.y) > 3) {
        moved = true;
        ctx.marqueeEl.hidden = false;
      }
      if (!moved) return;
      const x = Math.min(start.x, cx);
      const y = Math.min(start.y, cy);
      const w = Math.abs(cx - start.x);
      const h = Math.abs(cy - start.y);
      ctx.marqueeEl.style.left = x + "px";
      ctx.marqueeEl.style.top = y + "px";
      ctx.marqueeEl.style.width = w + "px";
      ctx.marqueeEl.style.height = h + "px";
      updateMarqueeSelection(x, y, w, h);
    };

    const finish = () => {
      ctx.canvas.removeEventListener("pointermove", move);
      ctx.canvas.removeEventListener("pointerup", finish);
      ctx.canvas.removeEventListener("pointercancel", finish);
      ctx.activeCancel = null;
      ctx.marqueeEl.hidden = true;
      if (!moved && !additive) clearSelection(ctx);
      else renderAll(ctx);
    };

    ctx.activeCancel = finish;
    ctx.on(ctx.canvas, "pointermove", move);
    ctx.on(ctx.canvas, "pointerup", finish);
    ctx.on(ctx.canvas, "pointercancel", finish);
  }

  function startPan(ctx, e) {
    const start = { x: e.clientX, y: e.clientY };
    const original = { ...ctx.viewport };
    let moved = false;
    capturePointer(ctx, e.pointerId);

    const move = (ev) => {
      const dx = ev.clientX - start.x;
      const dy = ev.clientY - start.y;
      if (!moved && Math.hypot(dx, dy) > 4) moved = true;
      ctx.viewport = { ...ctx.viewport, x: original.x + dx, y: original.y + dy };
      ctx.world.style.transform = `translate(${ctx.viewport.x}px,${ctx.viewport.y}px) scale(${ctx.viewport.zoom})`;
      ctx.canvas.style.backgroundPosition = `${ctx.viewport.x}px ${ctx.viewport.y}px`;
    };

    const cleanup = () => {
      ctx.canvas.removeEventListener("pointermove", move);
      ctx.canvas.removeEventListener("pointerup", finish);
      ctx.canvas.removeEventListener("pointercancel", cancel);
      ctx.activeCancel = null;
    };

    const finish = () => {
      cleanup();
      if (moved) {
        if (e.button === 2) ctx.suppressNextContextMenu = true;
        persistViewport(ctx);
      }
      flushDeferredRender(ctx);
    };

    const cancel = () => {
      cleanup();
      flushDeferredRender(ctx);
    };

    ctx.activeCancel = cancel;
    ctx.on(ctx.canvas, "pointermove", move);
    ctx.on(ctx.canvas, "pointerup", finish);
    ctx.on(ctx.canvas, "pointercancel", cancel);
  }

  function persistViewport(ctx) {
    if (!ctx.state) return;
    const vp = { ...ctx.viewport };
    mutateOptimistic(ctx, {
      path: "/graph",
      method: "PUT",
      body: { ...ctx.state.graph, viewport: vp },
      isViewport: true,
      applyLocal(g) {
        g.viewport = { ...vp };
      },
    });
  }

  function disarmOutsideClose(ctx) {
    if (ctx.outsideCtl) {
      ctx.outsideCtl.abort();
      ctx.outsideCtl = null;
    }
  }

  function armOutsideClose(ctx, el, onClose, ignoreSelector = null) {
    disarmOutsideClose(ctx);
    const ctl = new AbortController();
    ctx.outsideCtl = ctl;
    setTimeout(() => {
      if (ctx.outsideCtl !== ctl) return;
      document.addEventListener(
        "pointerdown",
        (ev) => {
          const inFlyout = ctx.flyoutStack.some((f) => f && f.contains(ev.target));
          const ignored = ignoreSelector && ev.target.closest?.(ignoreSelector);
          if (!el.contains(ev.target) && !inFlyout && !ignored) onClose();
        },
        { signal: ctl.signal, capture: true },
      );
      document.addEventListener(
        "keydown",
        (ev) => {
          if (ev.key === "Escape") onClose();
        },
        { signal: ctl.signal },
      );
    }, 0);
  }

  function closeFlyouts(ctx, fromDepth) {
    ctx.flyoutStack.splice(fromDepth).forEach((el) => el.remove());
    ctx.rootMenu
      .querySelectorAll('[aria-expanded="true"]')
      .forEach((b) => b.setAttribute("aria-expanded", "false"));
  }

  function positionFlyout(ctx, panel, anchorEl) {
    const boxRect = ctx.box.getBoundingClientRect();
    const aRect = anchorEl.getBoundingClientRect();
    const w = panel.offsetWidth || 220;
    const h = panel.offsetHeight || 120;
    let left = aRect.right - boxRect.left - 3;
    if (left + w > ctx.box.clientWidth) left = aRect.left - boxRect.left - w + 3;
    left = Math.max(0, Math.min(left, Math.max(0, ctx.box.clientWidth - w)));
    let top = aRect.top - boxRect.top;
    if (top + h > ctx.box.clientHeight) top = Math.max(0, ctx.box.clientHeight - h);
    panel.style.left = left + "px";
    panel.style.top = top + "px";
  }

  function openFlyout(ctx, depth, anchorEl, html) {
    closeFlyouts(ctx, depth);
    anchorEl.setAttribute("aria-expanded", "true");
    const panel = document.createElement("div");
    panel.className = "patch-flyout";
    panel.setAttribute("role", "menu");
    panel.innerHTML = html;
    ctx.box.appendChild(panel);
    positionFlyout(ctx, panel, anchorEl);
    ctx.flyoutStack[depth] = panel;
    return panel;
  }

  function groupKeysOf(p, groupBy) {
    if (groupBy === "category") {
      return p.categories && p.categories.length ? p.categories : ["Uncategorized"];
    }
    return [p.vendor || "Unknown vendor"];
  }

  function pluginLeafHtml(p) {
    return `<button type="button" role="menuitem" class="patch-tree-leaf" data-add-plugin="${esc(p.id)}"><strong>${esc(p.name)}</strong><small>${esc(p.vendor || "Unknown vendor")}</small></button>`;
  }

  function openRootFlyout(ctx, anchorEl, section) {
    if (section === "builtins") {
      const panel = openFlyout(
        ctx,
        1,
        anchorEl,
        `<button type="button" role="menuitem" class="patch-tree-leaf" data-add-midi>MIDI device</button><button type="button" role="menuitem" class="patch-tree-leaf" data-add-router>Router</button>`,
      );
      panel.querySelector("button")?.focus();
      return;
    }
    const list = ctx.catalog.filter((p) => (section === "instruments") === isInstrumentPlugin(p));
    const groups = new Map();
    for (const p of list) {
      for (const key of groupKeysOf(p, ctx.groupBy)) {
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(p);
      }
    }
    const entries = [...groups.entries()].sort((a, b) => a[0].localeCompare(b[0]));
    const html = entries.length
      ? entries
          .map(
            ([name, items]) =>
              `<button type="button" role="menuitem" aria-haspopup="menu" aria-expanded="false" class="patch-flyout-item" data-open-items="${esc(section)}|${esc(name)}"><span>${esc(name)}</span><span class="patch-flyout-count">${items.length}</span>${ICON.chevron}</button>`,
          )
          .join("")
      : `<p class="patch-flyout-empty">No plugins</p>`;
    const panel = openFlyout(ctx, 1, anchorEl, html);
    panel.querySelector("button")?.focus();
  }

  function openItemsFlyout(ctx, anchorEl, section, groupName) {
    const items = ctx.catalog
      .filter((p) => (section === "instruments") === isInstrumentPlugin(p))
      .filter((p) => groupKeysOf(p, ctx.groupBy).includes(groupName))
      .sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base" }));
    const html = items.map(pluginLeafHtml).join("") || `<p class="patch-flyout-empty">No plugins</p>`;
    const panel = openFlyout(ctx, 2, anchorEl, html);
    panel.querySelector("button")?.focus();
  }

  function renderPicker(ctx) {
    const term = ctx.q("[data-search]").value.trim().toLowerCase();
    closeFlyouts(ctx, 0);
    const searching = !!term;
    ctx.q(".patch-root-filter").hidden = searching;
    ctx.rootMenu.hidden = searching;
    ctx.searchResults.hidden = !searching;
    if (!searching) {
      const sections = ctx.spliceEdge
        ? [["effects", "Effects"]]
        : [
            ["builtins", "Built-ins"],
            ["instruments", "Instruments"],
            ["effects", "Effects"],
          ];
      ctx.rootMenu.innerHTML = sections
        .map(
          ([key, label]) =>
            `<button type="button" role="menuitem" aria-haspopup="menu" aria-expanded="false" class="patch-flyout-item" data-open-root="${key}"><span>${label}</span>${ICON.chevron}</button>`,
        )
        .join("");
      return;
    }
    const matched = ctx.catalog.filter(
      (p) =>
        (!ctx.spliceEdge || !isInstrumentPlugin(p)) &&
        [p.name, p.vendor, ...(p.categories || []), p.plugin_type].join(" ").toLowerCase().includes(term),
    );
    const midiMatch = !ctx.spliceEdge && "midi device built-ins".includes(term);
    const routerMatch = !ctx.spliceEdge && "router built-ins".includes(term);
    const html =
      (midiMatch ? `<button type="button" class="patch-tree-leaf" data-add-midi>MIDI device</button>` : "") +
      (routerMatch ? `<button type="button" class="patch-tree-leaf" data-add-router>Router</button>` : "") +
      matched.map(pluginLeafHtml).join("");
    ctx.searchResults.innerHTML = html || "<p class='patch-tree-empty'>No matching plugins</p>";
  }

  function openPicker(ctx, pos, pointer, returnFocusEl) {
    closeCtxMenu(ctx, false);
    closePresetsMenu(ctx);
    closeConnectMenu(ctx, false);
    ctx.pickerReturnFocus = returnFocusEl || document.activeElement;
    ctx.pickerAt = pos || worldPoint(
      ctx,
      ctx.canvas.getBoundingClientRect().left + ctx.canvas.clientWidth / 2,
      ctx.canvas.getBoundingClientRect().top + ctx.canvas.clientHeight / 2,
    );
    ctx.picker.hidden = false;
    ctx.picker.classList.toggle("is-context", !!pointer && !ctx.fullscreen);
    if (pointer && !ctx.fullscreen) {
      const r = ctx.box.getBoundingClientRect();
      const pw = ctx.picker.offsetWidth || 320;
      const ph = ctx.picker.offsetHeight || 340;
      ctx.picker.style.left = Math.max(0, Math.min(ctx.box.clientWidth - pw, pointer.x - r.left)) + "px";
      ctx.picker.style.top = Math.max(0, Math.min(ctx.box.clientHeight - ph, pointer.y - r.top)) + "px";
    } else {
      ctx.picker.style.left = "";
      ctx.picker.style.top = "";
    }
    refreshCatalogAndDevices(ctx);
    ctx.q("[data-search]").value = "";
    renderPicker(ctx);
    ctx.q("[data-search]").focus();
    armOutsideClose(ctx, ctx.picker, () => closePicker(ctx, true), '[data-action="add"]');
    ctx.hooks.onLayout();
  }

  function closePicker(ctx, restoreFocus = false) {
    if (ctx.picker.hidden) return;
    ctx.picker.hidden = true;
    ctx.pickerAt = null;
    ctx.spliceEdge = null;
    closeFlyouts(ctx, 0);
    disarmOutsideClose(ctx);
    ctx.hooks.onLayout();
    if (restoreFocus) {
      const target = ctx.pickerReturnFocus?.isConnected ? ctx.pickerReturnFocus : ctx.canvas;
      target.focus();
    }
    ctx.pickerReturnFocus = null;
  }

  function openSplicePicker(ctx, edge) {
    ctx.spliceEdge = edge;
    const fromEl = ctx.nodesEl.querySelector(`[data-node="${CSS.escape(String(edge.from))}"] [data-port="out"]`);
    const toEl = ctx.nodesEl.querySelector(`[data-node="${CSS.escape(String(edge.to))}"] [data-port="in"]`);
    const r = ctx.box.getBoundingClientRect();
    const anchor =
      fromEl && toEl
        ? {
            x: (fromEl.getBoundingClientRect().right + toEl.getBoundingClientRect().left) / 2,
            y: (fromEl.getBoundingClientRect().top + toEl.getBoundingClientRect().top) / 2,
          }
        : { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    openPicker(ctx, worldPoint(ctx, anchor.x, anchor.y), anchor, ctx.canvas);
    const btn = ctx.rootMenu.querySelector('[data-open-root="effects"]');
    if (btn) openRootFlyout(ctx, btn, "effects");
  }

  async function spliceEffect(ctx, edge, plugin) {
    const fromEl = ctx.nodesEl.querySelector(`[data-node="${CSS.escape(String(edge.from))}"] [data-port="out"]`);
    const toEl = ctx.nodesEl.querySelector(`[data-node="${CSS.escape(String(edge.to))}"] [data-port="in"]`);
    let rawPos = {
      x: (ctx.canvas.clientWidth / 2 - 50 - ctx.viewport.x) / ctx.viewport.zoom,
      y: (ctx.canvas.clientHeight / 2 - 50 - ctx.viewport.y) / ctx.viewport.zoom,
    };
    if (fromEl && toEl) {
      const a = fromEl.getBoundingClientRect();
      const b = toEl.getBoundingClientRect();
      const mid = worldPoint(ctx, (a.right + b.left) / 2, (a.top + b.top) / 2);
      rawPos = { x: mid.x - 50, y: mid.y };
    }
    const pos = snapPoint(rawPos, ctx.viewport);
    const node = {
      id: makeId(),
      kind: "plugin",
      plugin_id: Number(plugin.id),
      name: plugin.name,
      instrument: false,
      position: pos,
    };
    const e1 = { id: makeId(), from: edge.from, to: node.id, type: "audio" };
    const e2 = { id: makeId(), from: node.id, to: edge.to, type: "audio" };
    ctx.autoOpenNodes.add(node.id);
    const res = await mutateOptimistic(ctx, {
      path: "/splice",
      method: "POST",
      body: { edge_id: edge.id, node },
      applyLocal(g) {
        g.nodes.push({ ...node, status: "loading" });
        g.edges = g.edges.filter((x) => x.id !== edge.id);
        g.edges.push(e1, e2);
      },
      onSuccess(result) {
        if (result?.node_id && result.node_id !== node.id) {
          if (ctx.autoOpenNodes.delete(node.id)) ctx.autoOpenNodes.add(result.node_id);
          ctx.pendingFrames.delete(node.id);
        }
      },
    });
    if (!res) ctx.autoOpenNodes.delete(node.id);
    ctx.hooks.onLayout();
  }

  async function addNodeFromPicker(ctx, addBtn) {
    if (ctx.spliceEdge && addBtn.hasAttribute("data-add-plugin")) {
      const edge = ctx.spliceEdge;
      const plugin = ctx.catalog.find((p) => String(p.id) === addBtn.dataset.addPlugin);
      closePicker(ctx, true);
      if (plugin && !isInstrumentPlugin(plugin)) await spliceEffect(ctx, edge, plugin);
      return;
    }
    const plugin = ctx.catalog.find((p) => String(p.id) === addBtn.dataset.addPlugin);
    const rawPos = ctx.pickerAt || {
      x: (ctx.canvas.clientWidth / 2 - 50 - ctx.viewport.x) / ctx.viewport.zoom,
      y: (ctx.canvas.clientHeight / 2 - 50 - ctx.viewport.y) / ctx.viewport.zoom,
    };
    const pos = snapPoint(rawPos, ctx.viewport);
    const node = addBtn.hasAttribute("data-add-midi")
      ? { id: makeId(), kind: "midi", position: pos }
      : addBtn.hasAttribute("data-add-router")
        ? { id: makeId(), kind: "router", position: pos }
        : {
            id: makeId(),
            kind: "plugin",
            plugin_id: Number(plugin.id),
            instrument: isInstrumentPlugin(plugin),
            position: pos,
          };
    const optimisticExtra =
      node.kind === "plugin"
        ? { name: plugin?.name, status: "loading" }
        : { status: "open" };
    closePicker(ctx, true);
    if (node.kind === "plugin") ctx.autoOpenNodes.add(node.id);
    const res = await mutateOptimistic(ctx, {
      path: "/nodes",
      method: "POST",
      body: node,
      applyLocal(g) {
        g.nodes.push({ ...node, ...optimisticExtra });
      },
    });
    if (!res) ctx.autoOpenNodes.delete(node.id);
    ctx.hooks.onLayout();
  }

  function openCtxMenu(ctx, items, clientX, clientY) {
    closePicker(ctx, false);
    closePresetsMenu(ctx);
    closeConnectMenu(ctx, false);
    ctx.ctxReturnFocus = document.activeElement;
    ctx.ctxMenuItems = items;
    ctx.ctxmenu.innerHTML = items
      .map((it, i) =>
        it.sep
          ? "<hr>"
          : `<button type="button" role="menuitem" data-ctx-idx="${i}" ${it.disabled ? "disabled" : ""}>${esc(it.label)}</button>`,
      )
      .join("");
    ctx.ctxmenu.hidden = false;
    const r = ctx.box.getBoundingClientRect();
    ctx.ctxmenu.style.left = Math.max(0, Math.min(ctx.box.clientWidth - 170, clientX - r.left)) + "px";
    ctx.ctxmenu.style.top =
      Math.max(0, Math.min(ctx.box.clientHeight - 32 * items.length - 10, clientY - r.top)) + "px";
    ctx.ctxmenu.querySelector("button:not(:disabled)")?.focus();
    armOutsideClose(ctx, ctx.ctxmenu, () => closeCtxMenu(ctx, true));
  }

  function closeCtxMenu(ctx, restoreFocus = false) {
    if (ctx.ctxmenu.hidden) return;
    ctx.ctxmenu.hidden = true;
    ctx.ctxMenuItems = null;
    disarmOutsideClose(ctx);
    if (restoreFocus && ctx.ctxReturnFocus?.isConnected) ctx.ctxReturnFocus.focus();
    ctx.ctxReturnFocus = null;
  }

  function openConnectMenu(ctx, sourceNode) {
    const [, outType] = portsOf(sourceNode);
    if (!outType || !ctx.state) return;
    closePicker(ctx, false);
    closeCtxMenu(ctx, false);
    closePresetsMenu(ctx);
    const targets = ctx.state.graph.nodes.filter(
      (n) => !validateConnection(ctx.state.graph, sourceNode.id, n.id, outType),
    );
    const sourceLabel = nodeName(sourceNode, ctx.catalog);
    if (!targets.length) {
      showTransientStatus(ctx, `No compatible ${outType} targets for ${sourceLabel}.`, false);
      return;
    }
    ctx.connectSource = { id: sourceNode.id, type: outType, returnEl: document.activeElement };
    const head = `<div class="patch-connect-head">Connect ${esc(sourceLabel)} (${esc(outType)}) to:</div>`;
    const btns = targets
      .map(
        (t) =>
          `<button type="button" role="menuitem" data-connect-target="${esc(t.id)}">${esc(nodeName(t, ctx.catalog))}</button>`,
      )
      .join("");
    ctx.connectMenuEl.innerHTML = head + btns;
    ctx.connectMenuEl.hidden = false;
    const nodeEl = ctx.nodesEl.querySelector(`[data-node="${CSS.escape(sourceNode.id)}"]`);
    if (nodeEl) {
      const nr = nodeEl.getBoundingClientRect();
      const cr = ctx.canvas.getBoundingClientRect();
      const left = Math.max(8, Math.min(ctx.canvas.clientWidth - 220, nr.right - cr.left + 8));
      const top = Math.max(8, Math.min(ctx.canvas.clientHeight - 200, nr.top - cr.top));
      ctx.connectMenuEl.style.left = left + "px";
      ctx.connectMenuEl.style.top = top + "px";
    }
    ctx.connectMenuEl.querySelector("[data-connect-target]")?.focus();
    armOutsideClose(ctx, ctx.connectMenuEl, () => closeConnectMenu(ctx, true));
  }

  function closeConnectMenu(ctx, restoreFocus = false) {
    if (!ctx.connectMenuEl || ctx.connectMenuEl.hidden) return;
    ctx.connectMenuEl.hidden = true;
    const ret = ctx.connectSource?.returnEl;
    ctx.connectSource = null;
    disarmOutsideClose(ctx);
    if (restoreFocus) (ret?.isConnected ? ret : ctx.canvas).focus();
  }

  function renderPresetsMenu(ctx) {
    ctx.presetsMenu.innerHTML = ctx.presetNames.length
      ? ctx.presetNames
          .map(
            (name) =>
              `<button type="button" class="patch-tree-leaf" data-load-preset="${esc(name)}">${esc(name)}</button>`,
          )
          .join("")
      : `<p class="patch-flyout-empty">No saved presets</p>`;
  }

  function openPresetsMenu(ctx) {
    closePicker(ctx, false);
    closeCtxMenu(ctx, false);
    closeConnectMenu(ctx, false);
    renderPresetsMenu(ctx);
    ctx.presetsMenu.hidden = false;
    ctx.presetsBtn.setAttribute("aria-expanded", "true");
    armOutsideClose(ctx, ctx.presetsDock, () => closePresetsMenu(ctx));
  }

  function closePresetsMenu(ctx) {
    if (ctx.presetsMenu.hidden) return;
    ctx.presetsMenu.hidden = true;
    ctx.presetsBtn.setAttribute("aria-expanded", "false");
    disarmOutsideClose(ctx);
  }

  function setDevices(ctx, d) {
    const reserved = Array.isArray(d?.reserved_inputs) ? d.reserved_inputs : [];
    const list = Array.isArray(d) ? d : d?.inputs || d?.devices || [];
    ctx.devices = list.filter(
      (x) =>
        !reserved.includes(typeof x === "string" ? x : x.id) &&
        !reserved.includes(typeof x === "string" ? x : x.name),
    );
  }

  async function refreshCatalogAndDevices(ctx) {
    const [cRes, dRes] = await Promise.allSettled([
      V.api("/api/playground/plugins"),
      V.api("/api/midi/devices"),
    ]);
    if (cRes.status === "fulfilled" && Array.isArray(cRes.value)) {
      ctx.catalog = cRes.value;
    } else if (cRes.status === "rejected" && !ctx.catalog.length) {
      reportError(ctx, cRes.reason || "Failed to load plugin catalog");
    }
    if (dRes.status === "fulfilled") {
      setDevices(ctx, dRes.value);
    } else if (dRes.status === "rejected" && !ctx.devices.length) {
      reportError(ctx, dRes.reason || "Failed to load MIDI devices");
    }
    if (!ctx.destroyed && ctx.state && !ctx.picker.hidden) renderPicker(ctx);
  }

  async function loadPresets(ctx) {
    try {
      const p = await V.api(BASE + "/presets");
      const arr = Array.isArray(p) ? p : p.presets || [];
      ctx.presetNames = arr.map((x) => (typeof x === "string" ? x : x.name));
      ctx.presetsBtn.disabled = !ctx.presetNames.length;
      if (!ctx.presetsMenu.hidden) renderPresetsMenu(ctx);
    } catch (e) {
      reportError(ctx, e);
    }
  }

  function setFullscreen(ctx, v) {
    ctx.fullscreen = v;
    if (v && !ctx.fsAnchor) {
      ctx.fsAnchor = document.createComment("patch-fullscreen-anchor");
      ctx.box.parentNode.insertBefore(ctx.fsAnchor, ctx.box);
      document.body.appendChild(ctx.box);
    } else if (!v && ctx.fsAnchor) {
      ctx.fsAnchor.parentNode.replaceChild(ctx.box, ctx.fsAnchor);
      ctx.fsAnchor = null;
    }
    ctx.box.classList.toggle("is-fullscreen", v);
    document.body.classList.toggle("patcher-fullscreen", v);
    const btn = ctx.q("[data-action=fullscreen]");
    btn.setAttribute("aria-pressed", String(v));
    btn.title = v ? "Exit full screen" : "Full screen";
    btn.innerHTML = v ? ICON.exitFullscreen : ICON.fullscreen;
    ctx.hooks.onLayout();
  }

  function nodeMenuItems(ctx, n) {
    const items = [];
    if (n.kind === "plugin") items.push({ label: "Open editor", run: () => openNodeThing(ctx, n.id) });
    if (isBypassableNode(n)) {
      items.push({ label: n.bypass ? "Un-bypass" : "Bypass", run: () => toggleBypass(ctx, n) });
    }
    if (portsOf(n)[1]) {
      items.push({ label: "Connect to…", run: () => openConnectMenu(ctx, n) });
    }
    if (isRemovableNode(n)) {
      if (items.length) items.push({ sep: true });
      items.push({ label: "Remove", run: () => removeNode(ctx, n.id) });
    }
    if (!items.length) items.push({ label: "Select", run: () => selectOnly(ctx, n.id) });
    return items;
  }

  function edgeMenuItems(ctx, e) {
    const items = [{ label: "Disconnect", run: () => removeEdge(ctx, e.id) }];
    if (e.type === "audio") {
      items.push({ label: "Add effect…", run: () => openSplicePicker(ctx, e) });
    }
    return items;
  }

  function nudgeSelectedNodes(ctx, dx, dy) {
    if (!ctx.state) return;
    const step = ctx.viewport.grid ? ctx.viewport.grid_size || 20 : 10;
    const targets = ctx.state.graph.nodes.filter((n) => ctx.selected.has(n.id));
    if (!targets.length) return;
    for (const n of targets) {
      const next = {
        x: (Number(n.position?.x) || 0) + dx * step,
        y: (Number(n.position?.y) || 0) + dy * step,
      };
      n.position = next;
      const el = ctx.nodesEl.querySelector(`[data-node="${CSS.escape(n.id)}"]`);
      if (el) {
        el.style.left = next.x + "px";
        el.style.top = next.y + "px";
      }
      clearTimeout(ctx.nudgeTimers.get(n.id));
      ctx.nudgeTimers.set(
        n.id,
        setTimeout(() => {
          ctx.nudgeTimers.delete(n.id);
          mutateOptimistic(ctx, {
            path: "/nodes/" + encodeURIComponent(n.id) + "/controls",
            method: "PATCH",
            body: { position: next },
            applyLocal(g) {
              const target = g.nodes.find((item) => item.id === n.id);
              if (target) target.position = { ...next };
            },
          });
        }, 80),
      );
    }
    requestAnimationFrame(() => drawWires(ctx));
  }

  function handleToolbarAction(ctx, action, target) {
    if (action === "tempo-down" || action === "tempo-up" || action === "tempo-tap") {
      if (action === "tempo-tap") tapTempo(ctx);
      else nudgeTempo(ctx, action === "tempo-up" ? 1 : -1);
      return true;
    }
    if (action === "add") {
      if (ctx.picker.hidden) openPicker(ctx, null, null, target);
      else closePicker(ctx, true);
      return true;
    }
    if (action === "close-picker") {
      closePicker(ctx, true);
      return true;
    }
    if (action === "presets") {
      if (ctx.presetsMenu.hidden) openPresetsMenu(ctx);
      else closePresetsMenu(ctx);
      return true;
    }
    if (action === "fullscreen") {
      setFullscreen(ctx, !ctx.fullscreen);
      return true;
    }
    if (action === "close-inspector") {
      ctx.inspectorOpenFor = null;
      clearSelection(ctx);
      return true;
    }
    if (action === "grid") {
      ctx.viewport.grid = !ctx.viewport.grid;
      ctx.viewport.grid_size = ctx.viewport.grid_size || 20;
      renderAll(ctx);
      persistViewport(ctx);
      return true;
    }
    if (action === "fit" && ctx.state) {
      ctx.viewport = computeFitViewport(
        ctx.state.graph.nodes,
        ctx.viewport,
        ctx.canvas.clientWidth,
        ctx.canvas.clientHeight,
        0.25,
        1.5,
      );
      renderAll(ctx);
      persistViewport(ctx);
      return true;
    }
    return false;
  }

  async function handleAsyncToolbarAction(ctx, action) {
    if (action === "clear" && ctx.state) {
      const removable = ctx.state.graph.nodes.filter(isRemovableNode);
      if (!removable.length) return;
      const ok = V.confirmDialog
        ? await V.confirmDialog(
            "Clear this patch? Every plugin, MIDI, and router node will be removed.",
          )
        : true;
      if (!ok) return;
      for (const n of removable) await removeNode(ctx, n.id);
      return;
    }
    if (action === "save") {
      const name = await V.promptDialog("Patch preset name", "Name");
      if (!name) return;
      const saved = await mutateOptimistic(ctx, {
        path: "/presets/" + encodeURIComponent(name),
        method: "POST",
      });
      if (saved) showTransientStatus(ctx, "Preset saved (routing)", false);
      loadPresets(ctx);
    }
  }

  function handleBoxClick(ctx, e) {
    if (e.target.closest?.(".patch-toolbar, .patch-picker")) dismissEmptyHint(ctx);
    const openRoot = e.target.closest("[data-open-root]");
    if (openRoot) {
      openRootFlyout(ctx, openRoot, openRoot.dataset.openRoot);
      return;
    }
    const openItems = e.target.closest("[data-open-items]");
    if (openItems) {
      const [section, groupName] = openItems.dataset.openItems.split("|");
      openItemsFlyout(ctx, openItems, section, groupName);
      return;
    }
    const connectTarget = e.target.closest("[data-connect-target]");
    if (connectTarget && ctx.connectSource) {
      const { id, type } = ctx.connectSource;
      const targetId = connectTarget.dataset.connectTarget;
      const r = connectTarget.getBoundingClientRect();
      closeConnectMenu(ctx, true);
      commitConnection(ctx, id, targetId, type, {
        targetCoords: { x: r.left + r.width / 2, y: r.top + r.height / 2 },
      });
      return;
    }
    const loadPreset = e.target.closest("[data-load-preset]");
    if (loadPreset) {
      closePresetsMenu(ctx);
      mutateOptimistic(ctx, {
        path: "/presets/" + encodeURIComponent(loadPreset.dataset.loadPreset) + "/load",
        method: "POST",
      });
      return;
    }
    const actionBtn = e.target.closest("[data-action]");
    if (actionBtn) {
      const action = actionBtn.dataset.action;
      if (!handleToolbarAction(ctx, action, actionBtn)) handleAsyncToolbarAction(ctx, action);
      return;
    }
    const add = e.target.closest("[data-add-plugin], [data-add-midi], [data-add-router]");
    if (add) {
      addNodeFromPicker(ctx, add);
      return;
    }
    const ctxBtn = e.target.closest("[data-ctx-idx]");
    if (ctxBtn) {
      const item = ctx.ctxMenuItems?.[Number(ctxBtn.dataset.ctxIdx)];
      closeCtxMenu(ctx, false);
      if (item && !item.disabled && item.run) item.run();
      return;
    }
    const article = e.target.closest("[data-node]");
    if (!article) return;
    const id = article.dataset.node;
    const act = e.target.closest("[data-node-action]")?.dataset.nodeAction;
    if (act === "remove") removeNode(ctx, id);
    else if (act === "bypass") {
      const n = ctx.state?.graph?.nodes.find((x) => x.id === id);
      if (n) toggleBypass(ctx, n);
    }
  }

  function handleCanvasPointerDown(ctx, e) {
    dismissEmptyHint(ctx);
    const wireHit = e.target.closest(".patch-wire-hit");
    if (wireHit && e.button === 0) {
      e.stopPropagation();
      const edge = ctx.state?.graph?.edges.find((x) => x.id === wireHit.dataset.edge);
      if (!edge) return;
      startPendingWireOrCableGesture(
        ctx,
        e,
        (upEv) => {
          if (upEv.shiftKey || upEv.ctrlKey || upEv.metaKey) selectToggle(ctx, edge.id);
          else selectOnly(ctx, edge.id);
          wireHit.focus();
        },
        (dragEv) => {
          const fromEl = ctx.nodesEl.querySelector(
            `[data-node="${CSS.escape(edge.from)}"] [data-port="out"]`,
          );
          const toEl = ctx.nodesEl.querySelector(
            `[data-node="${CSS.escape(edge.to)}"] [data-port="in"]`,
          );
          let targetPort = "in";
          if (fromEl && toEl) {
            const fr = fromEl.getBoundingClientRect();
            const tr = toEl.getBoundingClientRect();
            const df = Math.hypot(dragEv.clientX - fr.right, dragEv.clientY - (fr.top + fr.height / 2));
            const dt = Math.hypot(dragEv.clientX - tr.left, dragEv.clientY - (tr.top + tr.height / 2));
            if (df < dt) targetPort = "out";
          }
          startRerouteDrag(ctx, edge, targetPort, dragEv);
        },
      );
      return;
    }

    const portEl = e.target.closest("[data-port]");
    if (!portEl && e.target.closest("button,input,select")) return;
    if (ctx.wireDrag && e.button === 0) {
      if (portEl && portEl.dataset.port === (ctx.wireDrag.targetPort || "in")) {
        tryConnectPort(ctx, portEl, { x: e.clientX, y: e.clientY });
        return;
      }
      if (!portEl) cancelWireDrag(ctx);
    }
    if (e.button === 2 || e.button === 1 || (e.button === 0 && ctx.spaceDown)) {
      startPan(ctx, e);
      return;
    }
    if (e.button !== 0) return;
    if (portEl && portEl.dataset.port === "out") {
      startWireDrag(ctx, e, portEl);
      return;
    }
    if (portEl && portEl.dataset.port === "in") {
      const nodeId = portEl.closest("[data-node]").dataset.node;
      const incoming = ctx.state?.graph?.edges.filter(
        (edge) => edge.to === nodeId && edge.type === portEl.dataset.type,
      );
      if (incoming?.length) {
        startPendingWireOrCableGesture(ctx, e, null, (dragEv) => {
          startRerouteDrag(ctx, incoming[incoming.length - 1], "in", dragEv);
        });
      }
      return;
    }
    const article = e.target.closest("[data-node]");
    if (article) {
      startNodeDrag(ctx, e, article);
      return;
    }
    startMarquee(ctx, e);
  }

  function handleMenuArrowKeys(menuEl, e) {
    const items = [...menuEl.querySelectorAll("button:not(:disabled)")];
    if (!items.length) return false;
    const idx = items.indexOf(document.activeElement);
    if (e.key === "ArrowDown") {
      e.preventDefault();
      items[(idx + 1) % items.length].focus();
      return true;
    }
    if (e.key === "ArrowUp") {
      e.preventDefault();
      items[(idx - 1 + items.length) % items.length].focus();
      return true;
    }
    if (e.key === "Home") {
      e.preventDefault();
      items[0].focus();
      return true;
    }
    if (e.key === "End") {
      e.preventDefault();
      items[items.length - 1].focus();
      return true;
    }
    return false;
  }

  function handleEscapeKey(ctx) {
    if (!ctx.connectMenuEl.hidden) {
      closeConnectMenu(ctx, true);
      return true;
    }
    if (ctx.wireDrag) {
      cancelWireDrag(ctx);
      return true;
    }
    if (!ctx.picker.hidden) {
      closePicker(ctx, true);
      return true;
    }
    if (!ctx.ctxmenu.hidden) {
      closeCtxMenu(ctx, true);
      return true;
    }
    if (!ctx.presetsMenu.hidden) {
      closePresetsMenu(ctx);
      return true;
    }
    if (ctx.selected.size) {
      clearSelection(ctx);
      return true;
    }
    if (ctx.fullscreen) {
      setFullscreen(ctx, false);
      return true;
    }
    return false;
  }

  function resolveActiveNodeId(ctx, target) {
    const focused = target?.closest?.("[data-node]")?.dataset?.node;
    if (focused) return focused;
    const selNodes = [...ctx.selected].filter((id) =>
      ctx.state?.graph?.nodes.some((n) => n.id === id),
    );
    return selNodes.length === 1 ? selNodes[0] : null;
  }

  function handleBoxKeyDown(ctx, e) {
    dismissEmptyHint(ctx);
    if (e.key === " " && e.target === ctx.canvas) {
      ctx.spaceDown = true;
    }
    if (e.key === "Escape") {
      handleEscapeKey(ctx);
      return;
    }
    if (["input", "select", "textarea"].includes((e.target.tagName || "").toLowerCase())) {
      return;
    }
    if (!ctx.connectMenuEl.hidden && handleMenuArrowKeys(ctx.connectMenuEl, e)) return;
    if (!ctx.ctxmenu.hidden && handleMenuArrowKeys(ctx.ctxmenu, e)) return;

    if ((e.key === "Delete" || e.key === "Backspace") && ctx.selected.size) {
      e.preventDefault();
      deleteSelection(ctx);
      return;
    }
    if ((e.key === "a" || e.key === "A") && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      ctx.selected = new Set((ctx.state?.graph?.nodes || []).map((n) => n.id));
      renderAll(ctx);
      return;
    }
    if ((e.key === "c" || e.key === "C") && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const nid = resolveActiveNodeId(ctx, e.target);
      const node = nid ? ctx.state?.graph?.nodes.find((n) => n.id === nid) : null;
      if (node && portsOf(node)[1]) {
        e.preventDefault();
        openConnectMenu(ctx, node);
      }
      return;
    }
    if (e.key === "Enter") {
      const portEl = e.target.closest?.("[data-port]");
      if (portEl) {
        e.preventDefault();
        if (ctx.wireDrag && portEl.dataset.port === (ctx.wireDrag.targetPort || "in")) {
          tryConnectPort(ctx, portEl);
        } else if (portEl.dataset.port === "out") {
          ctx.wireDrag = {
            id: portEl.closest("[data-node]").dataset.node,
            type: portEl.dataset.type,
            targetPort: "in",
          };
          ctx.activeHint = `Focus a ${ctx.wireDrag.type} input and press Enter. Escape cancels.`;
          refreshStatusLine(ctx);
        }
        return;
      }
      const wireHit = e.target.closest?.(".patch-wire-hit");
      if (wireHit) {
        e.preventDefault();
        selectOnly(ctx, wireHit.dataset.edge);
        return;
      }
      const nid = resolveActiveNodeId(ctx, e.target);
      if (nid && !e.target.closest("button")) {
        e.preventDefault();
        openNodeThing(ctx, nid);
      }
      return;
    }
    const arrows = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
    if (arrows[e.key] && ctx.selected.size && !e.target.closest("button")) {
      e.preventDefault();
      const [dx, dy] = arrows[e.key];
      nudgeSelectedNodes(ctx, dx, dy);
    }
  }

  // Master tempo: one BPM for every graph instance. The backend keeps it (POST /api/patcher/tempo, saved with the
  // Patcher), so the control shows the server's value; clamping, parsing and tap averaging come from
  // plugin-tempo.js (globalThis.VEXT_PLUGIN_TEMPO), which index.html loads first.
  const TEMPO_URL = "/api/patcher/tempo";
  const TEMPO_DEBOUNCE_MS = 250;
  const TEMPO_DEFAULT = 100;

  const tempoHelpers = () => globalThis.VEXT_PLUGIN_TEMPO || null;

  function tempoField(ctx) {
    return ctx.box.querySelector("[data-tempo-input]");
  }

  // Shows a tempo unless the user is typing in the field (their text is not replaced by a poll).
  function showTempo(ctx, bpm) {
    const input = tempoField(ctx);
    if (!input || document.activeElement === input) return;
    input.value = String(bpm);
  }

  function setTempo(ctx, bpm) {
    ctx.tempo.bpm = bpm;
    showTempo(ctx, bpm);
  }

  // The tempo the server reports; the default when the state has none (an older backend).
  function syncTempo(ctx, s) {
    const T = tempoHelpers();
    if (ctx.tempo.timer || ctx.tempo.sending) return;
    setTempo(ctx, T ? T.normalizeTempo({ tempo_bpm: s?.tempo_bpm }).bpm : TEMPO_DEFAULT);
  }

  function queueTempo(ctx, { now = false } = {}) {
    clearTimeout(ctx.tempo.timer);
    ctx.tempo.timer = null;
    if (now) {
      sendTempo(ctx);
      return;
    }
    ctx.tempo.timer = setTimeout(() => {
      ctx.tempo.timer = null;
      sendTempo(ctx);
    }, TEMPO_DEBOUNCE_MS);
  }

  async function sendTempo(ctx) {
    if (ctx.destroyed) return;
    const bpm = ctx.tempo.bpm;
    ctx.tempo.sending += 1;
    try {
      const res = await V.api(TEMPO_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ bpm }),
      });
      const T = tempoHelpers();
      const shown = T ? T.clampBpm(res && res.bpm) : null;
      // Show the server's clamped value unless the user has changed the tempo since (a newer send is pending).
      if (!ctx.destroyed && shown !== null && !ctx.tempo.timer && ctx.tempo.sending === 1) setTempo(ctx, shown);
    } catch (err) {
      if (!ctx.destroyed) reportError(ctx, err);
    } finally {
      ctx.tempo.sending -= 1;
    }
  }

  // The typed text as a tempo (clamped), or null when it is not a number.
  function typedTempo(ctx) {
    const T = tempoHelpers();
    const input = tempoField(ctx);
    if (!T || !input) return null;
    return T.parseBpmText(input.value);
  }

  function nudgeTempo(ctx, step) {
    const T = tempoHelpers();
    if (!T) return;
    const base = typedTempo(ctx) ?? ctx.tempo.bpm;
    setTempo(ctx, T.clampBpm(base + step));
    queueTempo(ctx);
  }

  function tapTempo(ctx) {
    const T = tempoHelpers();
    if (!T) return;
    const result = T.tapTempo(ctx.tempo.taps, performance.now());
    ctx.tempo.taps = result.taps;
    if (result.bpm === null) return;
    setTempo(ctx, result.bpm);
    queueTempo(ctx);
  }

  function commitTypedTempo(ctx, { now }) {
    const bpm = typedTempo(ctx);
    if (bpm === null) {
      showTempo(ctx, ctx.tempo.bpm); // not a number: back to the last tempo
      return;
    }
    const changed = bpm !== ctx.tempo.bpm;
    setTempo(ctx, bpm);
    if (now || changed || ctx.tempo.timer) queueTempo(ctx, { now });
  }

  function bindTempoField(ctx) {
    const input = tempoField(ctx);
    if (!input) return;
    ctx.on(input, "keydown", (e) => {
      e.stopPropagation(); // the canvas and box shortcuts are not for this field
      if (e.key === "Enter") {
        e.preventDefault();
        commitTypedTempo(ctx, { now: true });
      } else if (e.key === "ArrowUp" || e.key === "ArrowDown") {
        e.preventDefault();
        nudgeTempo(ctx, (e.key === "ArrowUp" ? 1 : -1) * (e.shiftKey ? 10 : 1));
      } else if (e.key === "Escape") {
        e.preventDefault();
        showTempo(ctx, ctx.tempo.bpm);
        input.blur();
      }
    });
    ctx.on(input, "blur", () => commitTypedTempo(ctx, { now: false }));
    // The wheel nudges only while the field has focus, so it does not take over page scrolling.
    ctx.on(input, "wheel", (e) => {
      if (document.activeElement !== input) return;
      e.preventDefault();
      nudgeTempo(ctx, (e.deltaY < 0 ? 1 : -1) * (e.shiftKey ? 10 : 1));
    }, { passive: false });
  }

  function bindEvents(ctx) {
    bindTempoField(ctx);
    ctx.host.querySelectorAll("[data-mode]").forEach((b) =>
      ctx.on(b, "click", async () => {
        if (b.dataset.mode === ctx.state?.mode) return;
        if (b.dataset.mode !== "patcher") resetAutoOpen(ctx);
        if (ctx.hooks.beforeModeChange) await ctx.hooks.beforeModeChange();
        await mutateOptimistic(ctx, { path: "/mode", method: "POST", body: { mode: b.dataset.mode } });
      }),
    );

    ctx.on(ctx.box, "click", (e) => handleBoxClick(ctx, e));
    ctx.on(ctx.box, "change", (e) => {
      if (e.target.matches('input[name="patch-groupby"]')) {
        ctx.groupBy = e.target.value;
        renderPicker(ctx);
        return;
      }
      if (!e.target.matches("[data-control]")) return;
      const id = e.target.closest("[data-node]").dataset.node;
      const key = e.target.dataset.control;
      const value =
        key === "bypass"
          ? e.target.checked
          : key === "gain"
            ? Number(e.target.value)
            : key === "channel"
              ? e.target.value
                ? Number(e.target.value)
                : "all"
              : e.target.value;
      mutateOptimistic(ctx, {
        path: "/nodes/" + encodeURIComponent(id) + "/controls",
        method: "PATCH",
        body: { [key]: value },
        applyLocal(g) {
          const target = g.nodes.find((x) => x.id === id);
          if (target) target[key] = value;
        },
      });
    });

    ctx.on(ctx.q("[data-search]"), "input", () => renderPicker(ctx));
    ctx.on(ctx.box, "focusin", (e) => {
      if (e.target.matches?.(".patch-node")) {
        const id = e.target.dataset.node;
        if (id && !ctx.selected.has(id)) {
          ctx.inspectorOpenFor = null;
          ctx.selected = new Set([id]);
          for (const el of ctx.nodesEl.children) {
            const on = el.dataset.node === id;
            el.classList.toggle("is-selected", on);
            el.classList.toggle("selected", on);
          }
          renderInspector(ctx);
          drawWires(ctx);
        }
      } else if (e.target.matches?.(".patch-wire-hit")) {
        const eid = e.target.dataset.edge;
        if (eid && !ctx.selected.has(eid)) {
          ctx.selected = new Set([eid]);
          drawWires(ctx);
        }
      }
    });

    ctx.on(ctx.canvas, "contextmenu", (e) => {
      e.preventDefault();
      dismissEmptyHint(ctx);
      if (ctx.suppressNextContextMenu) {
        ctx.suppressNextContextMenu = false;
        return;
      }
      const article = e.target.closest("[data-node]");
      const wirePath = e.target.closest(".patch-wire");
      if (article) {
        const id = article.dataset.node;
        const n = ctx.state?.graph?.nodes.find((x) => x.id === id);
        if (n) {
          if (!ctx.selected.has(id)) selectOnly(ctx, id);
          openCtxMenu(ctx, nodeMenuItems(ctx, n), e.clientX, e.clientY);
        }
        return;
      }
      if (wirePath) {
        const edge = ctx.state?.graph?.edges.find((x) => x.id === wirePath.dataset.edge);
        if (edge) {
          selectOnly(ctx, edge.id);
          openCtxMenu(ctx, edgeMenuItems(ctx, edge), e.clientX, e.clientY);
        }
        return;
      }
      openPicker(ctx, worldPoint(ctx, e.clientX, e.clientY), { x: e.clientX, y: e.clientY }, ctx.canvas);
    });

    ctx.on(ctx.canvas, "dragstart", (e) => e.preventDefault());
    ctx.on(ctx.canvas, "pointerdown", (e) => handleCanvasPointerDown(ctx, e));
    ctx.on(ctx.canvas, "pointermove", (e) => {
      if (ctx.wireDrag) updateGhost(ctx, e.clientX, e.clientY);
    });

    ctx.on(
      ctx.canvas,
      "wheel",
      (e) => {
        e.preventDefault();
        dismissEmptyHint(ctx);
        const r = ctx.canvas.getBoundingClientRect();
        const px = e.clientX - r.left;
        const py = e.clientY - r.top;
        const oldZ = ctx.viewport.zoom;
        const nextZ = Math.max(0.35, Math.min(2, oldZ * (e.deltaY < 0 ? 1.1 : 1 / 1.1)));
        const scale = nextZ / oldZ;
        ctx.viewport = {
          ...ctx.viewport,
          x: px - (px - ctx.viewport.x) * scale,
          y: py - (py - ctx.viewport.y) * scale,
          zoom: nextZ,
        };
        ctx.world.style.transform = `translate(${ctx.viewport.x}px,${ctx.viewport.y}px) scale(${ctx.viewport.zoom})`;
        const gSize = (ctx.viewport.grid_size || 20) * ctx.viewport.zoom;
        ctx.canvas.style.backgroundSize = `${gSize}px ${gSize}px`;
        ctx.canvas.style.backgroundPosition = `${ctx.viewport.x}px ${ctx.viewport.y}px`;
        clearTimeout(ctx.zoomTimer);
        ctx.zoomTimer = setTimeout(() => persistViewport(ctx), 300);
      },
      { passive: false },
    );

    ctx.on(ctx.box, "keydown", (e) => handleBoxKeyDown(ctx, e));
    ctx.on(ctx.box, "keyup", (e) => {
      if (e.key === " ") ctx.spaceDown = false;
    });
  }

  async function pollState(ctx) {
    if (ctx.destroyed || !ctx.host.isConnected || !ctx.state) return;
    try {
      const s = await V.api(BASE);
      syncTempo(ctx, s);
      const focusedForm =
        ctx.box.contains(document.activeElement) &&
        document.activeElement.matches("input, select, textarea");
      const interacting = !!ctx.activeCancel || !!ctx.wireDrag || ctx.saving > 0 || focusedForm;
      const graphChanged =
        JSON.stringify({ graph: s.graph, errors: s.status?.node_errors }) !== ctx.renderedGraph;

      if (s.mode !== ctx.state.mode || (!interacting && graphChanged)) {
        applyServerSnapshot(ctx, s);
      } else {
        if (!ctx.pendingOps.length && (!ctx.confirmedState || (s.revision ?? 0) >= (ctx.confirmedState.revision ?? 0))) {
          ctx.confirmedState = cloneJson(s);
          rebuildWorkingState(ctx);
        } else {
          ctx.state = { ...ctx.state, status: s.status, mode: s.mode };
        }
        if (ctx.hooks.onState) ctx.hooks.onState(s);
        syncAutoOpenNodes(ctx);
        refreshStatusLine(ctx);
        updateOutputMeter(ctx, s);
      }
    } catch (_) {
      /* Polling failures are transient; wait for next tick. */
    }
  }

  async function initialize(ctx) {
    try {
      const [s, cRes, dRes] = await Promise.all([
        V.api(BASE),
        V.api("/api/playground/plugins").then((v) => ({ ok: true, v }), (e) => ({ ok: false, e })),
        V.api("/api/midi/devices").then((v) => ({ ok: true, v }), (e) => ({ ok: false, e })),
      ]);
      ctx.catalog = cRes.ok && Array.isArray(cRes.v) ? cRes.v : [];
      if (dRes.ok) setDevices(ctx, dRes.v);
      applyServerSnapshot(ctx, s, { fitFirst: true });
      syncTempo(ctx, s);
      if (!cRes.ok) reportError(ctx, cRes.e || "Failed to load plugin catalog");
      else if (!dRes.ok) reportError(ctx, dRes.e || "Failed to load MIDI devices");
      loadPresets(ctx);
    } catch (e) {
      reportError(ctx, e);
    }
  }

  V.PlaygroundPatcher = {
    create(host, hooks = {}) {
      const box = host.querySelector(".pg-patcher");
      const single = host.querySelector(".pg-single");
      const controller = new AbortController();
      const on = (target, type, handler, options = {}) =>
        target.addEventListener(type, handler, { ...options, signal: controller.signal });

      box.innerHTML = `<div class="patch-toolbar"><button type="button" data-action="add" class="patch-add-btn" aria-haspopup="dialog" aria-label="Add node" title="Add node">${ICON.add}<span>Add</span></button><button type="button" data-action="save" class="patch-icon-btn" aria-label="Save preset" title="Save preset">${ICON.save}</button><button type="button" data-action="fit" class="patch-icon-btn" aria-label="Fit graph" title="Fit graph">${ICON.fit}</button><button type="button" data-action="grid" class="patch-icon-btn" aria-pressed="false" aria-label="Snap nodes to grid" title="Snap nodes to grid">${ICON.grid}</button><button type="button" data-action="clear" class="patch-icon-btn" aria-label="Clear patcher" title="Clear patcher">${ICON.clear}</button><button type="button" data-action="fullscreen" class="patch-icon-btn" aria-pressed="false" aria-label="Full screen" title="Full screen">${ICON.fullscreen}</button><span class="patch-tempo" role="group" aria-label="Master tempo"><label class="patch-tempo-field"><span class="patch-tempo-name">BPM</span><input type="number" data-tempo-input min="20" max="300" step="1" inputmode="decimal" value="100" aria-label="Master tempo, beats per minute (20 to 300)" title="Master tempo (BPM), 20 to 300. Enter applies; arrow keys nudge by 1, Shift by 10"></label><button type="button" data-action="tempo-down" class="patch-icon-btn" aria-label="Lower tempo by 1 BPM" title="Lower tempo by 1 BPM">&minus;</button><button type="button" data-action="tempo-up" class="patch-icon-btn" aria-label="Raise tempo by 1 BPM" title="Raise tempo by 1 BPM">+</button><button type="button" data-action="tempo-tap" class="patch-tap-btn" aria-label="Tap tempo" title="Tap tempo: the average of the last four taps; a pause over 2 seconds starts again">Tap</button></span><span class="patch-output-level" aria-label="General Output level">Out <meter min="0" max="1" value="0"></meter><span>-inf dB</span></span></div><div class="patch-status" role="status" aria-live="polite"></div><div class="patch-canvas" tabindex="0" role="application" aria-label="Patcher canvas"><div class="patch-world"><svg class="patch-wires"></svg><svg class="patch-wires-ghost"><path class="patch-wire-ghost" d=""></path></svg><div class="patch-nodes"></div></div><div class="patch-empty-hint" hidden>Click Add or right-click canvas to add a node. Middle-drag or Space+drag to pan.</div><div class="patch-marquee" hidden></div><div class="patch-connect-error" hidden role="alert"></div><div class="patch-connect-menu" hidden role="menu" aria-label="Connect to target node"></div><div class="patch-presets-dock"><button type="button" data-action="presets" aria-haspopup="true" aria-expanded="false">Presets</button><div class="patch-presets-menu" hidden></div></div></div><div class="patch-inspector" hidden></div><div class="patch-picker" hidden role="dialog" aria-label="Add node"><div class="patch-picker-head"><strong>Add node</strong><button type="button" data-action="close-picker" class="patch-picker-close" aria-label="Close Add node">&#215;</button></div><input data-search placeholder="Search plugins" aria-label="Search plugins"><div class="patch-root-filter" role="radiogroup" aria-label="Group by"><label><input type="radio" name="patch-groupby" value="vendor" checked> Vendor</label><label><input type="radio" name="patch-groupby" value="category"> Category</label></div><hr><div class="patch-root-menu" role="menu"></div><div class="patch-search-results" hidden></div></div><div class="patch-ctxmenu" hidden role="menu"></div>`;

      const q = (s) => box.querySelector(s);
      const ctx = {
        host,
        hooks,
        box,
        single,
        controller,
        on,
        q,
        canvas: q(".patch-canvas"),
        world: q(".patch-world"),
        nodesEl: q(".patch-nodes"),
        wires: q(".patch-wires"),
        ghost: q(".patch-wire-ghost"),
        marqueeEl: q(".patch-marquee"),
        emptyHintEl: q(".patch-empty-hint"),
        connectErrEl: q(".patch-connect-error"),
        connectMenuEl: q(".patch-connect-menu"),
        picker: q(".patch-picker"),
        rootMenu: q(".patch-root-menu"),
        searchResults: q(".patch-search-results"),
        presetsDock: q(".patch-presets-dock"),
        presetsBtn: q("[data-action=presets]"),
        presetsMenu: q(".patch-presets-menu"),
        ctxmenu: q(".patch-ctxmenu"),
        statusEl: q(".patch-status"),
        destroyed: false,
        firstGraph: true,
        renderedGraph: "",
        confirmedState: null,
        state: null,
        pendingOps: [],
        opSeq: 0,
        deferredRender: false,
        draggingNodeId: null,
        catalog: [],
        devices: [],
        presetNames: [],
        selected: new Set(),
        bridgedEdgeIds: new Set(),
        nudgeTimers: new Map(),
        pickerAt: null,
        pickerReturnFocus: null,
        ctxReturnFocus: null,
        connectSource: null,
        fullscreen: false,
        fsAnchor: null,
        groupBy: "vendor",
        ctxMenuItems: null,
        wireDrag: null,
        saving: 0,
        spaceDown: false,
        suppressNextContextMenu: false,
        viewport: { x: 20, y: 20, zoom: 1 },
        activeCancel: null,
        outsideCtl: null,
        lastClick: null,
        flyoutStack: [],
        spliceEdge: null,
        inspectorOpenFor: null,
        transientStatus: null,
        transientTimer: null,
        activeHint: null,
        poll: null,
        zoomTimer: null,
        hintDismissed: false,
        hintTimer: null,
        autoOpenNodes: new Set(),
        pendingFrames: new Set(),
        fastPollTimer: null,
        tempo: { bpm: 100, timer: null, sending: 0, taps: [] },
      };

      bindEvents(ctx);

      function show() {
        if (ctx.destroyed || ctx.poll) return;
        pollState(ctx);
        refreshCatalogAndDevices(ctx);
        ctx.poll = setInterval(() => pollState(ctx), 1000);
      }

      function hide() {
        clearInterval(ctx.poll);
        ctx.poll = null;
        clearTimeout(ctx.zoomTimer);
        if (ctx.hintTimer) {
          clearTimeout(ctx.hintTimer);
          ctx.hintTimer = null;
        }
        resetAutoOpen(ctx);
        if (ctx.transientTimer) {
          clearTimeout(ctx.transientTimer);
          ctx.transientTimer = null;
        }
        for (const t of ctx.nudgeTimers.values()) clearTimeout(t);
        ctx.nudgeTimers.clear();
        if (ctx.activeCancel) ctx.activeCancel();
        cancelWireDrag(ctx);
        closePicker(ctx, false);
        closeCtxMenu(ctx, false);
        closeConnectMenu(ctx, false);
        closePresetsMenu(ctx);
        if (ctx.fullscreen) setFullscreen(ctx, false);
      }

      function destroy() {
        hide();
        if (ctx.tempo.timer) queueTempo(ctx, { now: true }); // send a tempo still waiting on its debounce
        ctx.destroyed = true;
        disarmOutsideClose(ctx);
        controller.abort();
      }

      initialize(ctx);
      show();
      return { show, hide, destroy };
    },
  };
})();
