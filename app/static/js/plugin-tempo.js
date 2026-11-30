// The plugin frame's BPM control, the parts with no DOM (plugin-frame.js shows them):
// the host tempo's limits and clamping, what the host snapshot says about it
// (tempo_bpm, tempo_hint), reading a typed value, and tap tempo. Loaded before
// plugin-frame.js; exposed as globalThis.VEXT_PLUGIN_TEMPO.
(function () {
  'use strict';

  const MIN_BPM = 20;
  const MAX_BPM = 300;
  const DEFAULT_BPM = 100;   // the host's tempo until one is set (vst3.py / vst2.py TEMPO)
  const TAP_KEEP = 4;        // the average is of the last four taps
  const TAP_GAP_MS = 2000;   // a longer gap starts a new count
  const LEVELS = ['declared', 'likely', 'unknown'];

  // A finite number clamped to 20..300 and rounded to 0.1, or null (not a number).
  function clampBpm(value) {
    if (value === null || value === undefined || typeof value === 'boolean' || value === '') return null;
    const n = Number(value);
    if (!Number.isFinite(n)) return null;
    const clamped = Math.min(MAX_BPM, Math.max(MIN_BPM, n));
    return Math.round(clamped * 10) / 10;
  }

  // The text of the tempo field: a number (a comma is accepted for the point), clamped; null if it isn't one.
  function parseBpmText(text) {
    const s = String(text ?? '').trim().replace(',', '.');
    if (s === '') return null;
    return clampBpm(s);
  }

  // The host snapshot's tempo as the control shows it. `supported` is false when the
  // snapshot has no tempo_bpm (a backend or worker without it): the control then
  // shows the default and an unknown level, and stays off.
  function normalizeTempo(snapshot) {
    const s = snapshot && typeof snapshot === 'object' ? snapshot : {};
    const bpm = clampBpm(s.tempo_bpm);
    const hint = s.tempo_hint && typeof s.tempo_hint === 'object' ? s.tempo_hint : {};
    const level = LEVELS.includes(hint.level) ? hint.level : 'unknown';
    const reason = typeof hint.reason === 'string' ? hint.reason.slice(0, 300) : '';
    return { supported: bpm !== null, bpm: bpm ?? DEFAULT_BPM, level, reason };
  }

  // One tap at time `t` (ms, monotonic). `taps` is the list of earlier taps of the
  // current count. Returns the new list and the tempo the taps give (null until two
  // taps). A gap longer than TAP_GAP_MS starts a new count.
  function tapTempo(taps, t) {
    const prev = Array.isArray(taps) ? taps.filter((x) => Number.isFinite(x)) : [];
    let list = prev.length && t - prev[prev.length - 1] > TAP_GAP_MS ? [] : prev.slice();
    list.push(t);
    if (list.length > TAP_KEEP) list = list.slice(list.length - TAP_KEEP);
    if (list.length < 2) return { taps: list, bpm: null };
    let sum = 0;
    for (let i = 1; i < list.length; i++) sum += list[i] - list[i - 1];
    const mean = sum / (list.length - 1);
    if (!(mean > 0)) return { taps: list, bpm: null };
    return { taps: list, bpm: clampBpm(60000 / mean) };
  }

  globalThis.VEXT_PLUGIN_TEMPO = {
    MIN_BPM, MAX_BPM, DEFAULT_BPM, TAP_KEEP, TAP_GAP_MS,
    clampBpm, parseBpmText, normalizeTempo, tapTempo,
  };
})();
