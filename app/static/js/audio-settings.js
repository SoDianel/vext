// Configuration > Audio, MIDI and Performance (one part per tab): how the Playground plays the plugin being tested
// (driver type, output device, sample rate, buffer size, Safe Mode, Test, the Automatic switches:
// Auto Fade In/Out and Auto Normalize for the Playground's new files and recordings, applied by
// js/playground.js applyAutoEdits; Auto Level Compensation = Auto-Balance on for every plugin
// opened, applied by plugin_host._after_load) and
// which MIDI keyboards play it. Every control saves as soon as it changes
// (PUT /api/settings/{key}); the backend applies the change at once to what
// the open plugin plays (its sound restarts for a moment) and to its MIDI inputs.
// Performance: the Plugin memory limit (plugin_memory_limit_gb, a job object per
// plugin worker, plugin_host._Job), applied to the next plugin opened.
// Data: GET /api/audio/config?driver=&device= (devices of a driver type and the
// sample rates the chosen device opens at), POST /api/audio/test, GET /api/midi/devices.
// Classic script in an IIFE; talks to the rest of the app only via window.VEXT.
(function () {
  const V = globalThis.VEXT;
  if (!V || typeof V.registerSection !== 'function') return;

  const esc = (v) => V.escHtml(v);
  const errText = (err) => (err && err.message) || String(err);
  const fmtHz = (r) => `${Number(r).toLocaleString('en-US')} Hz`;
  const fmtMs = (ms) => `${(Math.round(ms * 10) / 10).toLocaleString('en-US')} ms`;

  const DEFAULTS = {
    audio_driver: 'wasapi', audio_output_device: '', audio_sample_rate: '48000',
    audio_block_size: '512', audio_safe_mode: '0', audio_plugin_buffer: 'auto', audio_priority: 'high', midi_inputs: '', midi_output: '',
    midi_channel: '0', midi_block_pitchbend: '0', plugin_memory_limit_gb: '1',
    audio_auto_fade: '1', audio_auto_normalize: '0', audio_auto_balance: '0',
  };
  // Configuration > Audio's automatic switches: [setting, label, tooltip, toast when on, toast when off].
  const AUTO_SWITCHES = [
    ['audio_auto_fade', 'Auto Fade In/Out', 'A fade in and a fade out on every file loaded or recorded in the Playground',
      'New files and recordings get a fade in and out.', 'No automatic fades.'],
    ['audio_auto_balance', 'Auto Level Compensation', 'Auto-Balance turned on for every plugin you open',
      'Auto-Balance turns on for every plugin you open.', 'Plugins open with their own Auto-Balance setting.'],
    ['audio_auto_normalize', 'Auto Normalize', 'Every file loaded or recorded in the Playground normalized to -1 dBFS',
      'New files and recordings are normalized.', 'No automatic normalize.'],
  ];
  const BLOCKS = ['64', '128', '256', '512', '1024', '2048', '4096'];
  // audio_priority (app/hosting/rt_priority.py): process and audio-thread scheduling. Default high.
  const PRIORITY_OPTIONS = [['normal', 'Normal'], ['high', 'High'], ['highest', 'Highest']]
    .map(([v, t]) => `<option value="${v}">${t}</option>`).join('');
  const MEMORY_GB = ['1', '2', '4', '8', '12', '16']; // plugin_host.MEMORY_LIMITS_GB
  const SAFE_EXTRA = 2; // buffers Safe Mode adds (host_worker.SAFE_EXTRA_BLOCKS)
  const DRIVER_NOTES = {
    wasapi: 'Shared with other apps. Windows converts the sample rate when the device runs at another one.',
    wasapi_exclusive: 'Talks to the device directly for the lowest latency. Other apps go silent while VEXT plays, and only the device\'s own sample rates work.',
    directsound: 'For older drivers. More latency than WASAPI.',
    mme: 'For older drivers. The most latency of all: small buffers don\'t make it faster.',
    asio: 'The audio interface\'s own low-latency driver. While VEXT plays through it, other apps may not be able to use the interface, and the interface switches to the sample rate chosen here.',
  };

  let root = null;
  let part = 'audio';  // audio | midi | performance: the Configuration tab shown
  let values = { ...DEFAULTS };
  let config = null;          // GET /api/audio/config for values.audio_driver
  let configError = '';
  let configBusy = false;
  let midi = null;            // GET /api/midi/devices
  let midiError = '';
  let midiRequest = 0;
  let decoding = null;        // GET /api/playground/decoding
  let decodingError = '';
  let test = null;            // last Test result
  let testing = false;
  let panel = null;           // last Driver control panel result
  let panelBusy = false;
  let seq = 0;
  const bound = new WeakSet();

  const blockMs = (block, rate) => (Number(block) / (Number(rate) || 48000)) * 1000;

  // ---------- markup ----------

  function driverOptions() {
    const drivers = (config?.drivers) || [
      { id: 'wasapi', label: 'WASAPI', available: true }, { id: 'wasapi_exclusive', label: 'WASAPI (exclusive)', available: true },
      { id: 'directsound', label: 'DirectSound', available: true }, { id: 'mme', label: 'MME', available: true },
      { id: 'asio', label: 'ASIO', available: false },
    ];
    return drivers.map(d => `<option value="${esc(d.id)}"${d.available || d.id === values.audio_driver ? '' : ' disabled'}>` +
      `${esc(d.label)}${d.available ? '' : ' (no driver installed)'}</option>`).join('');
  }

  function deviceOptions() {
    const list = (config?.outputs) || [];
    const saved = values.audio_output_device || '';
    const resolved = list.find(d => d.id === (config?.device));
    const driver = values.audio_driver;
    let defaultDeviceLabel;

    if (driver === 'asio') {
      defaultDeviceLabel = 'First ASIO driver';
    } else if (driver.startsWith('wasapi')) {
      defaultDeviceLabel = 'System default';
    } else {
      defaultDeviceLabel = 'Default device';
    }

    const dflt = defaultDeviceLabel;
    const resolvedDeviceSuffix = !saved && resolved ? ` (${esc(resolved.name)})` : '';
    let html = `<option value="">${dflt}${resolvedDeviceSuffix}</option>`;
    if (saved && !list.some(d => d.id === saved)) {
      // Stored as "name, host API"; shown as "name (not connected)".
      const name = saved.replace(/, (Windows WASAPI|Windows DirectSound|MME|ASIO)$/, '');
      html += `<option value="${esc(saved)}">${esc(name)}${config ? ' (not connected)' : ''}</option>`;
    }
    html += list.map(d => `<option value="${esc(d.id)}">${esc(d.name)}${d.api_default && driver !== 'asio' ? ' (default)' : ''}</option>`).join('');
    return html;
  }

  // The Audio tab's decoding (GET /api/playground/decoding): FFmpeg's libraries, built in via PyAV.
  function decodingHtml() {
    if (decodingError) return `<p class="hint aud-note is-warn">Couldn't check the audio decoding: ${esc(decodingError)}</p>`;
    if (!decoding) return '<p class="hint aud-note"><span class="spinner" aria-hidden="true"></span> Checking…</p>';
    if (!decoding.ok) {
      return `<p class="hint aud-note is-warn">${esc(decoding.engine)} isn't working: ${esc(decoding.error || 'unknown error')}. ` +
        'The Playground\'s Audio tab can\'t open files until it is (reinstalling VEXT restores it).</p>';
    }
    const version = [decoding.ffmpeg ? `FFmpeg ${esc(decoding.ffmpeg)}` : '', decoding.pyav ? `PyAV ${esc(decoding.pyav)}` : '']
      .filter(Boolean).join(' · ');
    const versionHtml = version ? ` <span class="hint">${version}</span>` : '';
    return `<p class="aud-decoding-line"><span class="aud-ok" aria-hidden="true">✓</span>
        <span><strong>${esc(decoding.engine)}</strong>${versionHtml}</span></p>
      <p class="hint aud-note">The Playground's Audio tab opens ${esc(decoding.formats || 'any format FFmpeg reads')}.
        It comes with VEXT: nothing to install, and the separate FFmpeg program isn't needed (decoding, fades and saving
        the recording all run inside VEXT).</p>`;
  }

  function deviceNote() {
    if (configBusy && !config) return '<p class="hint aud-note"><span class="spinner" aria-hidden="true"></span> Listing the devices…</p>';
    if (configError) return `<p class="hint aud-note is-warn">${esc(configError)}</p>`;
    if (config?.error) return `<p class="hint aud-note is-warn">${esc(config.error)}</p>`;
    const saved = values.audio_output_device;
    const parts = [];
    if (config && saved && !(config.outputs || []).some(d => d.id === saved)) {
      parts.push('<p class="hint aud-note is-warn">The saved device isn\'t connected right now: until it is, the Playground uses the default device.</p>');
    }
    if (config && !(config.outputs || []).length && !config.error) {
      parts.push('<p class="hint aud-note is-warn">This driver type has no output devices.</p>');
    }
    parts.push(`<p class="hint aud-note">${esc(DRIVER_NOTES[values.audio_driver] || '')}</p>`);
    return parts.join('');
  }

  // The rates the chosen device opens at. Shared modes open at any rate (Windows
  // converts); the device's own rate is marked when it's known.
  function rateOptions() {
    const r = (config?.rates) || { rates: [44100, 48000, 88200, 96000, 176400, 192000], native: [] };
    const native = r.native || [];
    const converted = native.length && native.length < r.rates.length;
    let html = r.rates.map(rate => {
      let rateConversionNote;

      if (converted) {
        if (native.includes(rate)) {
          rateConversionNote = ' (device rate)';
        } else {
          rateConversionNote = ' (converted by Windows)';
        }
      } else {
        rateConversionNote = '';
      }

      const note = rateConversionNote;
      return `<option value="${rate}">${fmtHz(rate)}${note}</option>`;
    }).join('');
    const saved = Number(values.audio_sample_rate);
    if (config && !r.rates.includes(saved)) {
      html = `<option value="${saved}">${fmtHz(saved)} (this device can't)</option>` + html;
    }
    return html;
  }

  function rateNote() {
    const r = config?.rates;
    const saved = Number(values.audio_sample_rate);
    if (r?.rates?.length && !r.rates.includes(saved)) {
      const at = config.device_rate ? fmtHz(config.device_rate) : 'its own rate';
      return `<p class="hint aud-note is-warn">This device doesn't play at ${fmtHz(saved)}: the Playground falls back to ${esc(at)}. Choose one of its rates.</p>`;
    }
    return '';
  }

  // Buffer sizes with the time each one is at the chosen rate.
  function blockOptions() {
    const rate = Number(values.audio_sample_rate) || 48000;
    return BLOCKS.map(b => `<option value="${b}">${Number(b).toLocaleString('en-US')} samples (${fmtMs(blockMs(b, rate))})</option>`).join('');
  }

  // The one Buffer length (FL Studio style): ASIO gets its size from the
  // driver's own panel, every other driver type from VEXT's options.
  function asioBufferSize() {
    return Number(panel?.buffer_size) || Number(config?.buffer_size) || Number(values.audio_block_size) || 512;
  }

  function bufferControlHtml() {
    if (values.audio_driver === 'asio') {
      const rate = Number(values.audio_sample_rate) || 48000;
      const asioBuf = asioBufferSize();
      const label = panelBusy
        ? 'Waiting for ASIO panel…'
        : `${Number(asioBuf).toLocaleString('en-US')} samples (${fmtMs(blockMs(asioBuf, rate))}) · Show ASIO panel`;
      return `
        <label>Buffer length
          <button type="button" id="aud-asio-buffer" class="aud-asio-btn" data-act="panel"${panelBusy ? ' disabled' : ''}>
            ${label}
          </button>
        </label>`;
    }
    return `
      <label>Buffer length
        <select id="aud-block" data-key="audio_block_size">${blockOptions()}</select>
      </label>`;
  }

  function latencyHtml() {
    const rate = Number(values.audio_sample_rate) || 48000;
    const setting = values.audio_driver === 'asio' ? asioBufferSize() : values.audio_block_size;
    const buf = blockMs(setting, rate);
    const safe = values.audio_safe_mode === '1';
    const bufferSummary = safe
      ? `${SAFE_EXTRA + 1} buffers (${fmtMs(buf * (SAFE_EXTRA + 1))}, Safe Mode)` : `one buffer (${fmtMs(buf)})`;

    let html = `<p class="hint aud-latency"><strong>${Number(setting).toLocaleString('en-US')} samples</strong> (${fmtMs(buf)}) per buffer.
      VEXT adds ${bufferSummary} to the device's own latency. Safe Mode queues ${SAFE_EXTRA} extra buffers ahead of the device
      (like Triple buffer), so heavy plugins and busy moments keep playing without crackles, at ${fmtMs(SAFE_EXTRA * buf)} more latency.
      Smaller buffers may crackle with heavy plugins: choose a bigger one, or turn Safe Mode on.</p>`;
    const a = test?.ok && test.audio;
    if (a) {
      html += `<p class="hint aud-latency">Last test: <strong>${fmtMs(a.latency_ms)}</strong> output latency measured by the device
        (${esc(a.device_name || 'default device')}, ${fmtHz(a.rate)}, ${Number(a.block).toLocaleString('en-US')} samples${a.safe ? ', Safe Mode' : ''}).</p>`;
    }
    return html;
  }

  function testHtml() {
    if (testing) return '<span class="aud-test-run"><span class="spinner" aria-hidden="true"></span> Playing a test tone…</span>';
    if (!test) return '';
    if (!test.ok) return `<div class="pg-error">${esc(test.error || 'The test failed.')}</div>`;
    const a = test.audio || {};
    const label = ((config?.drivers) || []).find(d => d.id === a.driver);
    const parts = [a.device_name || 'the default device', label ? label.label : a.hostapi, fmtHz(a.rate),
      `${Number(a.block).toLocaleString('en-US')} samples`].filter(Boolean);
    let dropoutSummary;

    if (a.xruns) {
      dropoutSummary = ` · ${a.xruns} dropout${a.xruns === 1 ? '' : 's'}`;
    } else {
      dropoutSummary = '';
    }

    let html = `<span class="aud-test-ok">Played a test tone through ${esc(parts.join(' · '))}${a.safe ? ' · Safe Mode' : ''}.
      Output latency ${fmtMs(a.latency_ms)}${dropoutSummary}.</span>`;
    if (test.via === 'plugin') html += '<span class="hint">Mixed into the sound of the plugin open in the Playground (it holds the device).</span>';
    for (const n of test.notes || []) html += `<span class="aud-test-note">${esc(n)}</span>`;
    return html;
  }

  function panelHtml() {
    if (panelBusy) return '<span class="aud-test-run"><span class="spinner" aria-hidden="true"></span> Waiting for the driver\'s control panel to close…</span>';
    if (!panel) return '';
    if (!panel.ok) return `<div class="pg-error">${esc(panel.error || "The driver's control panel couldn't open.")}</div>`;
    const panelBufferSuffix = panel.buffer_size ? `: ${Number(panel.buffer_size).toLocaleString('en-US')} samples` : '';
    return `<span class="aud-test-ok">Buffer size set in the driver's panel${panelBufferSuffix}.
      VEXT's Buffer size now follows it.</span>`;
  }

  // ---------- MIDI markup ----------

  function savedMidi() {
    const v = values.midi_inputs;
    if (v === '*') return { all: true, ids: [] };
    try { const ids = JSON.parse(v || '[]'); return { all: false, ids: Array.isArray(ids) ? ids : [] }; }
    catch { return { all: false, ids: [] }; }
  }

  function midiListHtml() {
    if (midiError) return `<p class="hint aud-note is-warn">Couldn't list the MIDI inputs: ${esc(midiError)}</p>`;
    if (!midi) return '<p class="hint aud-note"><span class="spinner" aria-hidden="true"></span> Listing the MIDI inputs…</p>';
    const { all, ids: saved } = savedMidi();
    const connected = midi.inputs || [];
    const ids = new Set(connected.map(d => d.id));
    const extra = all ? [] : saved.filter(id => !ids.has(id));
    let html = `<label class="aud-device aud-device-all"><input type="checkbox" data-midi="all"${all ? ' checked' : ''}>
      <span class="aud-device-name">Every connected MIDI input</span></label>`;
    if (!connected.length && !extra.length) {
      html += '<p class="hint aud-note">No MIDI inputs are connected. Plug in a keyboard and press Refresh; the Playground\'s on-screen keyboard works without one.</p>';
      return html;
    }
    html += '<div class="aud-midi-list">';
    html = connectedMidiHtml(connected, midi, all, saved, html, esc);
    for (const id of extra) {
      html += `<label class="aud-device is-missing"><input type="checkbox" data-midi-id="${esc(id)}" checked>
        <span class="aud-device-name">${esc(id)}</span><span class="aud-device-meta">Not connected</span></label>`;
    }
    return html + '</div>';
  }

  function connectedMidiHtml(connected, midi, all, saved, html, esc) {
    for (const d of connected) {
      const detail = d.id === d.name ? '' : esc(d.id.slice(d.name.length).trim());
      if ((midi.reserved_inputs || [midi.reserved || '']).some(name => name.toLowerCase() === d.name.toLowerCase())) {
        html += `<label class="aud-device is-reserved"><input type="checkbox" disabled>
          <span class="aud-device-name">${esc(d.name)}</span><span class="aud-device-meta">Reserved for MIDI commands</span></label>`;
        continue;
      }
      const on = all || saved.includes(d.id);
      const deviceDetailHtml = detail ? `<span class="aud-device-meta">${detail}</span>` : '';
      html += `<label class="aud-device"><input type="checkbox" data-midi-id="${esc(d.id)}"${on ? ' checked' : ''}${all ? ' disabled' : ''}>
        <span class="aud-device-name">${esc(d.name)}</span>${deviceDetailHtml}</label>`;
    }
    return html;
  }

  function midiStatusHtml() {
    if (!midi) return '';
    if (midi.open == null) return '<p class="hint aud-note">They open while a plugin is open in the Playground (and are free for other apps otherwise).</p>';
    let html = midi.open.length
      ? `<p class="hint aud-note">Open in the Playground now: ${esc(midi.open.join(', '))}.</p>`
      : '<p class="hint aud-note">The Playground has no MIDI input open now.</p>';
    for (const f of midi.failed || []) html += `<p class="hint aud-note is-warn">${esc(f.id)}: ${esc(f.error)}.</p>`;
    return html;
  }

  function channelOptions() {
    let html = '<option value="0">All channels</option>';
    for (let c = 1; c <= 16; c++) html += `<option value="${c}">Channel ${c}</option>`;
    return html;
  }

  function midiOutputOptions() {
    const list = midi?.outputs || [];
    const reserved = new Set((midi?.reserved_outputs || []).map(n => String(n).toLowerCase()));
    const saved = values.midi_output || '';
    let html = '<option value="">Off</option>';
    if (saved && !list.some(d => d.id === saved)) {
      html += `<option value="${esc(saved)}">${esc(saved)}${midi ? ' (not connected)' : ''}</option>`;
    }
    for (const d of list) {
      const name = String(d.name || d.id || '');
      if (reserved.has(name.toLowerCase())) {
        html += `<option value="${esc(d.id)}" disabled>${esc(name)} (used by FL Studio control)</option>`;
      } else {
        html += `<option value="${esc(d.id)}">${esc(name)}</option>`;
      }
    }
    return html;
  }

  function midiOutputNote() {
    const saved = values.midi_output || '';
    if (midi && saved && !(midi.outputs || []).some(d => d.id === saved)) {
      return '<p class="hint aud-note is-warn">The saved MIDI output isn\'t connected right now.</p>';
    }
    return '';
  }

  function render() {
    if (!root) return;

    const automaticSwitchesHtml = AUTO_SWITCHES.map(([key, label, title]) => `
            <label class="switch-row" title="${esc(title)}">
              <input type="checkbox" class="switch" data-auto-key="${key}"${values[key] === '1' ? ' checked' : ''}> ${label}
            </label>`).join('');

    const parts = {
      audio: `
        <div class="subsection first">
          <h3>Audio device</h3>
          <p class="hint">Where VEXT plays the Playground's browser, files, signals and plugins. Changes apply at once:
            whatever is playing restarts on the chosen device.</p>
          <div class="aud-fields">
            <label>Driver type
              <select id="aud-driver" data-key="audio_driver" aria-label="Driver type">${driverOptions()}</select>
            </label>
            <label>Priority
              <select id="aud-priority" data-key="audio_priority" aria-label="Priority">${PRIORITY_OPTIONS}</select>
            </label>
            <label class="aud-grow">Output device
              <span class="aud-row">
                <select id="aud-device" data-key="audio_output_device" aria-label="Output device">${deviceOptions()}</select>
                <button type="button" data-act="refresh">Refresh</button>
              </span>
            </label>
          </div>
          <div class="aud-device-note">${deviceNote()}</div>
          <p class="hint">Priority: how firmly Windows schedules VEXT's audio. High is the default; Highest is the most
            glitch-proof but can slow other apps.</p>
        </div>

        <div class="subsection">
          <h3>Sample rate and buffer</h3>
          <div class="aud-fields">
            <label>Sample rate
              <select id="aud-rate" data-key="audio_sample_rate">${rateOptions()}</select>
            </label>
            <div class="aud-buffer-slot">${bufferControlHtml()}</div>
            <label class="switch-row aud-safe" title="Trades latency for stability">
              <input type="checkbox" class="switch" id="aud-safe"${values.audio_safe_mode === '1' ? ' checked' : ''}> Safe Mode
            </label>
          </div>
          ${values.audio_driver === 'asio' ? `<div class="aud-panel-note">${panelHtml()}</div>` : ''}
          <div class="aud-rate-note">${rateNote()}</div>
          <div class="aud-latency-box">${latencyHtml()}</div>
          <div class="aud-test">
            <button type="button" data-act="test">Test</button>
            <div class="aud-test-result" role="status" aria-live="polite">${testHtml()}</div>
          </div>
        </div>

        <div class="subsection">
          <h3>Automatic</h3>
          <div class="aud-auto">
            ${automaticSwitchesHtml}
          </div>
          <p class="hint aud-note"><strong>Auto Fade In/Out</strong>: a file you load and a recording of the browser get a fade in
            and a fade out, as long as the Fade length chosen in the Playground's Audio tab. <strong>Auto Level Compensation</strong>:
            every plugin opens with Auto-Balance on, which keeps what comes out about as loud as what goes in (peaks under
            -1 dBFS); you can still switch it off in the plugin's frame. <strong>Auto Normalize</strong>: a file you load and a
            recording are brought to -1 dBFS peak once they finish loading. The automatic edits are normal edits:
            Undo in the Audio tab takes them off.</p>
        </div>

        <div class="subsection">
          <h3>Audio decoding</h3>
          <div class="aud-decoding">${decodingHtml()}</div>
        </div>
`,
      midi: `
        <div class="subsection first">
          <div class="subsection-head">
            <h3>MIDI input</h3>
            <div class="section-actions"><button type="button" data-act="refresh-midi">Refresh</button></div>
          </div>
          <p class="hint">Connect a MIDI keyboard to play Playground instruments. It plays the instrument open in the
            Playground (and effects that take MIDI). Changes apply at once.</p>
          <div class="aud-midi">${midiListHtml()}</div>
          <div class="aud-midi-status">${midiStatusHtml()}</div>
        </div>
        <div class="subsection">
          <h3>MIDI output</h3>
          <p class="hint">Where plugins' MIDI output (arpeggiators, MIDI effects, instruments that echo notes) is sent.</p>
          <div class="aud-fields">
            <label class="aud-grow">MIDI output
              <select id="aud-midi-output" data-key="midi_output" aria-label="MIDI output">${midiOutputOptions()}</select>
            </label>
          </div>
          <div class="aud-midi-output-note">${midiOutputNote()}</div>
        </div>
        <div class="subsection">
          <h3>Keyboard</h3>
          <div class="aud-options">
            <div class="aud-option">
              <div class="aud-option-text"><strong>Listen to</strong>
                <span class="hint">The MIDI channel the Playground answers to.</span></div>
              <select id="aud-channel" data-key="midi_channel">${channelOptions()}</select>
            </div>
            <label class="aud-option aud-bend" title="Keeps the keyboard's pitch wheel from bending the plugin">
              <div class="aud-option-text"><strong>Bypass pitch bend</strong>
                <span class="hint">The pitch wheel never reaches the plugin. Useful when a wheel drifts off centre or
                  jitters and leaves the instrument slightly out of tune. Turning it on recentres any bend already applied.</span></div>
              <input type="checkbox" class="switch" id="aud-bend"${values.midi_block_pitchbend === '1' ? ' checked' : ''}>
            </label>
          </div>
        </div>
`,
      performance: `
        <div class="subsection first">
          <h3>Performance</h3>
          <div class="aud-fields">
            <label>Plugin memory limit
              <select id="aud-memory" data-key="plugin_memory_limit_gb">${memoryOptions()}</select>
            </label>
          </div>
          <p class="hint aud-note">The most memory one plugin may use while it's open in the Playground (each plugin runs
            in its own process). It protects your PC from a plugin that runs away with memory; it doesn't make plugins
            open faster. A plugin that needs more stops with a message saying so. Big sample libraries (Kontakt, Vienna,
            large ROMplers) can need several GB. Applies to the next plugin you open.</p>
        </div>`,
    };
    root.innerHTML = `
      <div class="aud">
${parts[part] || parts.audio}
      </div>`;
    applyValues();
  }

  function memoryOptions() {
    return MEMORY_GB.map(g => `<option value="${g}">${g} GB${g === DEFAULTS.plugin_memory_limit_gb ? ' (default)' : ''}</option>`).join('');
  }

  function applyValues() {
    if (!root) return;
    for (const sel of root.querySelectorAll('select[data-key]')) {
      const v = values[sel.dataset.key] ?? '';
      sel.value = v;
      if (sel.value !== v && sel.options.length) sel.value = DEFAULTS[sel.dataset.key];
    }
  }

  // The ASIO panel result/note follows the driver choice: created when ASIO is
  // picked (without a full re-render), removed when another driver type is.
  function refreshPanelNote() {
    let note = root.querySelector('.aud-panel-note');
    if (values.audio_driver !== 'asio') {
      if (note) note.remove();
      return;
    }
    if (!note) {
      const fields = root.querySelector('.aud-buffer-slot')?.closest('.aud-fields');
      if (!fields) return;
      fields.insertAdjacentHTML('afterend', '<div class="aud-panel-note"></div>');
      note = root.querySelector('.aud-panel-note');
    }
    if (note) note.innerHTML = panelHtml();
  }

  // Parts that change without rebuilding the whole pane (keeps focus where it is).
  function refreshParts() {
    if (!root?.querySelector('.aud')) { render(); return; }
    const set = (sel, html) => { const el = root.querySelector(sel); if (el) el.innerHTML = html; };
    set('#aud-driver', driverOptions());
    set('#aud-device', deviceOptions());
    set('.aud-device-note', deviceNote());
    set('.aud-decoding', decodingHtml());
    set('#aud-rate', rateOptions());
    set('.aud-rate-note', rateNote());
    set('.aud-buffer-slot', bufferControlHtml());
    refreshPanelNote();
    set('.aud-latency-box', latencyHtml());
    set('.aud-test-result', testHtml());
    set('.aud-midi', midiListHtml());
    set('.aud-midi-status', midiStatusHtml());
    set('#aud-midi-output', midiOutputOptions());
    set('.aud-midi-output-note', midiOutputNote());
    const safe = root.querySelector('#aud-safe');
    if (safe) safe.checked = values.audio_safe_mode === '1';
    const bend = root.querySelector('#aud-bend');
    if (bend) bend.checked = values.midi_block_pitchbend === '1';
    root.querySelectorAll('[data-auto-key]').forEach(c => { c.checked = values[c.dataset.autoKey] === '1'; });
    applyValues();
  }

  // ---------- data ----------

  async function loadConfig(opts = {}) {
    const s = seq;
    configBusy = true;
    if (!config) refreshParts();
    const q = new URLSearchParams({ driver: values.audio_driver });
    if (opts.device != null) q.set('device', opts.device);
    if (opts.refresh) q.set('refresh', 'true');
    try {
      const c = await V.api(`/api/audio/config?${q}`);
      if (s !== seq) return null;
      config = c;
      configError = '';
      // ASIO's buffer is set in the driver's panel: follow the exact size reported.
      if (values.audio_driver === 'asio' && Number.isInteger(c?.buffer_size) && c.buffer_size > 0) {
        values.audio_block_size = String(c.buffer_size);
      }
    } catch (err) {
      if (s !== seq) return null;
      configError = `Couldn't list the audio devices: ${errText(err)}`;
    } finally {
      configBusy = false;
    }
    return config;
  }

  async function loadDecoding() {
    try {
      decoding = await V.api('/api/playground/decoding');
      decodingError = '';
    } catch (err) {
      decodingError = errText(err);
    }
  }

  async function loadMidi() {
    const request = ++midiRequest;
    let nextMidi, nextError = '';
    try { await V.api('/api/midi/loopback'); }
    catch { /* Optional diagnostics may fail; the device picker still works. */ }
    try { nextMidi = await V.api('/api/midi/devices'); }
    catch (err) { nextMidi = null; nextError = errText(err); }
    if (request !== midiRequest) return;
    midi = nextMidi;
    midiError = nextError;
  }

  async function put(key, value) {
    await V.api(`/api/settings/${encodeURIComponent(key)}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ value }),
    });
    values[key] = value;
  }

  // The saved rate must be one the device opens at: otherwise the nearest one it has (48 kHz first).
  async function fitRate() {
    const r = config?.rates;
    if (!r?.rates?.length) return;
    const saved = Number(values.audio_sample_rate);
    if (r.rates.includes(saved)) return;
    const pick = (r.native?.includes(48000)) || r.rates.includes(48000) ? 48000
      : r.rates.reduce((a, b) => (Math.abs(b - saved) < Math.abs(a - saved) ? b : a));
    try {
      await put('audio_sample_rate', String(pick));
      V.toast(`This device doesn't play at ${fmtHz(saved)}: the sample rate is now ${fmtHz(pick)}.`);
    } catch { /* the note explains it */ }
  }

  async function save(sel) {
    const key = sel.dataset.key;
    const value = sel.value;
    const prev = values[key];
    if (value === prev) return;
    sel.disabled = true;
    try {
      await put(key, value);
      if (key === 'audio_driver') {
        // Devices belong to one driver type: start from its default device.
        panel = null;
        test = null;
        if (values.audio_output_device) await put('audio_output_device', '');
        config = null;
        refreshParts();
        await loadConfig();
        await fitRate();
      } else if (key === 'audio_output_device') {
        panel = null;
        test = null;
        await loadConfig();
        await fitRate();
      }
      V.toast('Saved.');
    } catch (err) {
      values[key] = prev;
      V.toast('Could not save: ' + errText(err), true);
    } finally {
      sel.disabled = false;
      refreshParts();
    }
  }

  async function saveSafe(input) {
    const value = input.checked ? '1' : '0';
    const prev = values.audio_safe_mode;
    input.disabled = true;
    try {
      await put('audio_safe_mode', value);
      V.toast(input.checked ? 'Safe Mode on.' : 'Safe Mode off.');
    } catch (err) {
      values.audio_safe_mode = prev;
      V.toast('Could not save: ' + errText(err), true);
    } finally {
      input.disabled = false;
      refreshParts();
    }
  }

  async function saveBend(input) {
    const prev = values.midi_block_pitchbend;
    input.disabled = true;
    try {
      await put('midi_block_pitchbend', input.checked ? '1' : '0');
      V.toast(input.checked ? 'Pitch bend bypassed.' : 'Pitch bend passes through again.');
    } catch (err) {
      values.midi_block_pitchbend = prev;
      V.toast('Could not save: ' + errText(err), true);
    } finally {
      input.disabled = false;
      refreshParts();
    }
  }

  async function saveAuto(input) {
    const key = input.dataset.autoKey;
    const spec = AUTO_SWITCHES.find(s => s[0] === key);
    const prev = values[key];
    input.disabled = true;
    try {
      await put(key, input.checked ? '1' : '0');
      V.toast(input.checked ? spec[3] : spec[4]);
    } catch (err) {
      values[key] = prev;
      V.toast('Could not save: ' + errText(err), true);
    } finally {
      input.disabled = false;
      refreshParts();
    }
  }

  async function saveMidi() {
    const all = root.querySelector('[data-midi="all"]');
    let value;
    if (all?.checked) value = '*';
    else {
      const ids = [...root.querySelectorAll('[data-midi-id]')].filter(c => c.checked).map(c => c.dataset.midiId);
      value = ids.length ? JSON.stringify(ids) : '';
    }
    if (value === values.midi_inputs) return;
    const prev = values.midi_inputs;
    try {
      await put('midi_inputs', value);
      V.toast('Saved.');
      setTimeout(async () => { await loadMidi(); refreshParts(); }, 700); // the worker reopens its inputs
    } catch (err) {
      values.midi_inputs = prev;
      V.toast('Could not save: ' + errText(err), true);
    }
    refreshParts();
  }

  async function runTest() {
    testing = true;
    refreshParts();
    try {
      test = await V.api('/api/audio/test', { method: 'POST' });
    } catch (err) {
      test = { ok: false, error: errText(err) };
    } finally {
      testing = false;
      refreshParts();
    }
  }

  // Shows the ASIO driver's own control panel (blocks until closed), then follows
  // whatever buffer size it left active: the exact number the driver reports.
  async function runPanel() {
    const prevBuf = asioBufferSize();
    const prevSaved = String(values.audio_block_size);
    panelBusy = true;
    refreshParts();
    try {
      panel = await V.api('/api/audio/panel', { method: 'POST' });
      if (panel.ok) {
        if (panel.rates) config = { ...config, rates: panel.rates };
        if (Number(panel.buffer_size) > 0) {
          const actual = Math.round(Number(panel.buffer_size));
          config = { ...(config || {}), buffer_size: actual };
          if (String(actual) !== String(values.audio_block_size)) {
            await put('audio_block_size', String(actual));
          }
          if (actual !== prevBuf || String(actual) !== prevSaved) {
            V.toast(`Buffer size updated to ${actual.toLocaleString('en-US')} samples.`);
          }
        }
      }
    } catch (err) {
      panel = { ok: false, error: errText(err) };
    } finally {
      panelBusy = false;
      refreshParts();
    }
  }

  function bind(el) {
    if (bound.has(el)) return;
    bound.add(el);
    el.addEventListener('change', (e) => {
      const t = e.target;
      if (!(t instanceof Element) || !el.contains(t)) return;
      if (t.matches('select[data-key]')) save(t);
      else if (t.id === 'aud-safe') saveSafe(t);
      else if (t.id === 'aud-bend') saveBend(t);
      else if (t.matches('[data-auto-key]')) saveAuto(t);
      else if (t.matches('[data-midi], [data-midi-id]')) saveMidi();
    });
    el.addEventListener('click', async (e) => {
      const btn = e.target.closest?.('[data-act]');
      if (!btn || btn.disabled || !el.contains(btn)) return;
      const s = seq;
      btn.disabled = true;
      try {
        if (btn.dataset.act === 'refresh') {
          panel = null;
          await loadConfig({ refresh: true });
          await fitRate();
        } else if (btn.dataset.act === 'refresh-midi') {
          await loadMidi();
        } else if (btn.dataset.act === 'test') {
          await runTest();
        } else if (btn.dataset.act === 'panel') {
          await runPanel();
        }
      } finally {
        btn.disabled = false;
        if (s === seq) refreshParts();
      }
    });
  }

  async function load(el, params) {
    root = el;
    part = (params?.part) || 'audio';
    bind(el);
    const s = ++seq;
    if (!el.querySelector('.aud')) el.innerHTML = '<p class="hint">Loading…</p>';
    const getSettings = typeof V.settings === 'function' ? V.settings(true) : V.api('/api/settings');
    const settings = await getSettings.catch(err => ({ __error: err }));
    if (s !== seq) return;
    if (settings?.__error) {
      V.toast('Could not load the audio settings: ' + errText(settings.__error), true);
    } else {
      values = { ...DEFAULTS };
      for (const k of Object.keys(DEFAULTS)) {
        if (settings?.[k] != null) values[k] = String(settings[k]);
      }
    }
    render();
    await Promise.all([part === 'audio' ? loadConfig() : null, part === 'audio' && !decoding ? loadDecoding() : null,
      part === 'midi' ? loadMidi() : null]);
    if (s !== seq) return;
    refreshParts();
  }

  V.registerSection('config-audio', {
    load(el, params) { return load(el, params); },
    unload() { seq++; }, // a load still in flight no longer renders
  });
})();
