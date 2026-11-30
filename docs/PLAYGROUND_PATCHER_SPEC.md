# Playground patcher and waveform analysis

Status: implementation specification, 2026-11-18.

## Confirmed product decisions

- Playground has two equal initial halves: Browser / Signal / Audio sources,
  and Single / Patcher plugin processing. Preserve side-by-side and stacked
  orientations; make the divider adjustable and remember it per orientation.
- Analyzer A and Analyzer B are independent measurement sinks. They do not
  forward audio, and connecting them never makes a branch audible.
- Only General Output feeds the playback device. Recording captures General
  Output, not Analyzer B (which may measure a different branch).
- Single and Patcher retain separate saved setups. Use the same processing
  primitives and device clock; switching modes stops the previous engine before
  activating the other setup. Do not discard the inactive setup.
- Patches recall plugin settings as well as nodes, wires, positions and MIDI
  assignments. Report unavailable state recall honestly per plugin/format.
- First delivery supports stereo main input and output. Sidechains and multiple
  plugin buses are outside this delivery.
- No product-imposed plugin count. Multiple instances of the same catalog
  plugin are allowed; runtime resources are the practical limit.
- FL Studio integration in Patcher uses the official FL Studio VSTi through
  the normal VST2/VST3 host. `FL-NATIVE` entries remain in the catalog but cannot
  open in Single or Patcher, the same policy as AAX. Their plugins run inside
  FL Studio; VEXT no longer includes an experimental native adapter.
- Instruments are parallel sound sources. They accept MIDI, not upstream audio
  or another instrument. Their audio can feed effects, analyzers and output.
- Effects accept serial and parallel audio connections, including summed inputs.
- Each MIDI node owns one specific device and channel filter (All or 1–16),
  and can fan out to multiple instruments. A device belongs to only one MIDI
  node across the active graph, regardless of channel. Reserved VEXT control
  ports must remain unavailable as musical input devices.

## Existing code and implications

- `app/plugin_host.py:open_plugin` closes every other session. Sessions use
  catalog IDs, which cannot represent duplicate instances of one plugin.
- `app/host_worker.py:Player` owns a plugin, source, device stream, buffering,
  gains, MIDI and analysis ring. Merely allowing several sessions would create
  competing clocks rather than a connected audio graph.
- `app/analysis_tap.py` and `app/static/js/audio-bus.js` select one producer and
  assume before/after a single plugin. Graph mode must publish the actual A/B
  sinks and must not fall back to an unrelated local browser player.
- `app/browser_audio.py` mutes browser playback when routing is active. Graph
  routing must preserve that handshake even for an empty or disconnected graph;
  otherwise disconnecting Output would unexpectedly make dry audio audible.
- `desktop/src-tauri/src/plugin_frame.rs` has one `Mutex<Option<Frame>>` and a
  fixed window label. It must support instance-addressed editor windows.
- `playground.css` currently gives the plugin column 27% and stacked rows 3:2.
  Signal also stacks a scope with a 220 px minimum below the controls under
  900 px. Both conflict with the new equal split and short-window behavior.
- Analyzer already has a view registry with feed/draw/reset/snapshot lifecycle.
  Integrate the moved scope there instead of adding a second analysis transport.
- The custom VST2, CLAP and VST3 hosts do not expose a complete public preset
  round-trip API today. Full patch recall is implementation work, not JSON of
  the graph alone.

## Routing behavior

Built-in node kinds are `input`, `output`, `analyzer_a`, `analyzer_b`, and
`midi`; plugin nodes use `plugin`. Keep exactly one Input, Output, A and B per
patch; they can be moved but cannot be deleted. MIDI and plugin nodes can be
added and removed freely. A new patch starts as dry passthrough:

```mermaid
flowchart LR
  IN[General Input] --> OUT[General Output]
  IN --> A[Analyzer A]
  IN --> B[Analyzer B]
```

General Input is the current Playground source after the source's own edits,
trim/mute controls and recording/source mix. Preserve current mutually
exclusive Browser / Signal / Audio transport behavior. Instruments can sound
alongside that source; do not stop an instrument just because an audio source
starts or because the Analyzer section opens.

An input sums its incoming audio cables at unity gain. Fan-out copies the same
rendered block; it must not run a plugin separately for each cable. Do not
silently normalize parallel branches. Provide node gain/bypass and clear level
or clipping feedback. An effect bypass passes its input at the compensated
latency; an instrument bypass mutes its generated output.

Audio and MIDI ports have distinct labels, shapes/colors and validation. Reject
wrong direction/type, duplicate edges, self edges, audio into instruments and
cycles before committing a graph. Feedback loops are outside this first version;
explain an invalid connection beside the attempted action. Do not leave a visual
cable when the backend rejected it.

A disconnected Output is silence. An unconnected A or B is an absent measurement,
not automatic dry/output substitution. Multiple cables into A/B sum like any
other sink. An analyzer-only branch must process even if it cannot reach Output.
Run every node needed by Output, A or B, and keep instrument MIDI/tail handling
consistent for disconnected/reconnected nodes.

Compile a valid topological render plan and swap it at a block boundary. All
nodes receive the same sample rate, block epoch and shared transport. Align
parallel branches using each plugin's reported latency; include bypass paths and
dynamic latency changes. Keep A/B display timing explicit and aligned without
changing what either tap measures. Preserve tails across ordinary rewiring.

## Runtime and instance identity

Introduce a graph service and reusable graph processor. One graph owns the
source, rendering schedule, playback stream, recording output and analysis
publication. Plugin instances process requested blocks and do not independently
open output devices or hardware MIDI ports while attached to a graph.

Keep plugin loading/editor work on the host's required thread and processing
serialized per instance. Preserve out-of-process isolation; shared audio buffers
and bounded, sequence-tagged requests should carry block work rather than
base64/JSON audio or an HTTP request per block. A slow/crashed node must not hang
the device callback or backend. Indicate its error, silence an instrument, and
make a failed effect's fallback explicit. Preserve unaffected branches.

Every graph node has a stable string `id`. A plugin node also has a catalog
`plugin_id` and a separate integer runtime `instance_id`; never use catalog IDs
as graph session identity. Editor, gain, bypass, capture and crash events must
address the runtime instance. Keep legacy Single-mode calls compatible while
moving shared work into the processing primitives.

Hardware MIDI is opened once by the active graph's MIDI manager, filtered at the
MIDI node and timestamped to the graph block. Fan-out must preserve event order,
channel and sample offsets. Send note releases/panic before disconnect, deletion,
device reassignment, mode switch and shutdown. Device loss leaves the assignment
visible and silent; never substitute another device automatically.

Editor windows are views of loaded instances. Closing/hiding a patcher editor
keeps the plugin processing; Remove Node is the explicit unload action. Opening
another editor never closes an existing plugin or editor. Keep existing DPI,
native ownership, z-order, capture, scrolling and no-flash behavior.

## UI and picker

The processing half has a persistent Single / Patcher switch. Single retains the
existing plugin picker and straightforward audition controls. Patcher has a
toolbar (Add, presets/save, fit/reset view), an infinite-feeling pan/zoom canvas,
draggable nodes and SVG or equivalent cables whose endpoints follow dragging.
Click output then compatible input to connect. Escape cancels a pending cable;
select/delete or a cable context action disconnects it. Provide keyboard focus,
accessible port names and a non-drag way to remove nodes/connections.

User follow-up: keep canvas nodes simple and image-led rather than text-filled
containers. Plugin nodes use the plugin's existing catalog image; missing images
use a VEXT thumbnail. Built-in nodes use simple recognizable icons. Put detailed
names, errors and controls in hover/focus/selection details or a compact inspector
instead of filling each node with text. Port names remain accessible.

User follow-up: provide an optional grid with magnetic node positions. When it
is off, dragging and adding nodes use free coordinates. Persist the grid/snap
choice and spacing with the patch, and apply snapping consistently to creation
and dragging. Zoom/pan must not change the world-coordinate grid spacing.

Add opens a drawer at the bottom of the processing half; right-click canvas
opens the same picker at the pointer. Both use a shared catalog/filter model,
search box, vendor/category navigation, instrument/effect distinction and an
obvious Built-ins section for MIDI nodes. Loading a plugin adds a new instance
at the requested location. Indicate loading/errors on that node, rather than
blocking the graph or claiming an unsupported plugin is connected.

Sources and processing each own their scrolling and have `min-height: 0` and
`min-width: 0` through the sizing chain. The Signal source's controls scroll
inside its half. The native Browser viewport must be repositioned after splitter,
drawer and orientation changes. Do not scroll a native webview with the page.
At small sizes both halves and their controls remain reachable.

## Analyzer waveform module

Remove the oscilloscope from the Signal designer. Add Waveform to Analyzer's
existing view selector, retaining signal A/B/Both, overlay/split, theme, freeze,
history lifecycle and image capture. Patcher mode labels are A / B, with
Before / After context where useful in Single mode.

Waveform views include L/R overlay, L/R stacked, Mid/Side and X-Y. Add useful
time span and vertical scale controls, rising/falling/free trigger with level,
and a peak readout; keep the existing basic time/Freeze experience easy to find.
Use a bounded ring and min/max aggregation when zoomed out so peaks survive.
Frozen or hidden views must not run audio/drawing work unnecessarily. Preserve
signal-preview access as a clearly labeled preview if retained; it must never
masquerade as graph A/B audio. Live views always reflect the routed taps.

## Persistence and service contract

Use versioned graph documents with nodes, edges, positions, viewport, per-node
controls, device/channel assignments and opaque plugin state blobs. Store
plugin identity by path/format/shell identity as well as catalog reference so a
rescan does not silently bind a different plugin. Do not store device handles,
worker PIDs or native editor HWNDs. Save atomically. Loading validates the graph
and restores state before activating its audio. Missing plugins remain visible
with their saved state and actionable errors; never silently replace them.

Maintain separate Single and Patcher snapshots, an autosaved working patch and
named patch presets. A preset without supported plugin-state capture must be
reported as incomplete; it cannot be advertised as fully recalled.

Backend and frontend workers must agree exact JSON shapes before integration.
Use `/api/playground/patcher` as the graph API base, with graph read/update,
mode selection, node creation/deletion/editor/control, transport, MIDI and preset
save/load operations. Graph status includes runtime node state, instance IDs,
active mode, source, playback status and revision. Validate mutations on the
backend, serialize conflicting edits, and return the authoritative document.
Reuse `/api/playground/plugins` and `/api/midi/devices` for catalog/device lists.
Existing source routes may delegate to the active graph, but must not start a
second playback engine. Publish graph A/B through the existing analysis stream;
record General Output through a separate output tap or recorder.

Implementation contract agreed between workers:

- `GET /api/playground/patcher` returns `{mode, revision, graph, status}`.
- `PUT /graph` validates/replaces the document; `POST /mode` changes the active
  setup. Node and edge creation/deletion use `/nodes` and `/edges` beneath the
  same base. `PATCH /nodes/{id}/controls` changes node controls and
  `POST /nodes/{id}/editor` returns that instance's editor information.
- `GET /presets`, `POST /presets/{name}` and `POST /presets/{name}/load`
  list, capture and recall named patches. Errors remain explicit; graph JSON
  alone is not a successful full preset capture.
- Graph edges have `{id, from, to, type}` where type is `audio` or `midi`.
  Nodes have `{id, kind, position:{x,y}}` plus type-specific fields, including
  catalog `plugin_id`, authoritative `instrument`, `device` and `channel`.
- Plugin block RPC attaches one bounded shared audio buffer per worker using
  `graph_attach`; `graph_process` supplies a monotonic sequence, frame count,
  rate, timestamped MIDI events and transport. Requests carry no JSON audio.
  An acknowledgement returns sequence, latency or error. One request may be
  outstanding per worker; stale results must not contaminate later blocks.
- `graph_get_state` and `graph_set_state` use opaque versioned plugin state.
  Unsupported capture/recall is a first-class error. Device callbacks never
  wait for an RPC; a render thread and bounded output queue isolate that work.

Graph-node creation must not start that worker's own audio/MIDI engine or reveal
its editor through the legacy hidden-editor fallback timer. Reveal is explicit.
Only exact reserved control-port identities are excluded from MIDI assignment;
do not reject every user device whose name happens to contain VEXT.

## Delivery responsibilities and verification

Terra backend owns Python graph compilation/rendering, worker integration,
source routing, MIDI ownership, state recall, graph/preset API and meaningful
DSP/routing tests. Terra frontend owns Playground split/picker/canvas, source
integration, waveform Analyzer module and browser interaction/layout tests.
Terra desktop owns instance-addressed native frames and regression checks.
The parent agent owns specification, contract decisions and integration review.
Workers coordinate interface changes before editing another owner's files.

Required evidence:

1. Dry passthrough and disconnected Output silence for each source.
2. Two serial effects produce the composed result before a connected analyzer;
   parallel fan-out runs a shared upstream plugin once and sums correctly.
3. Two copies of one plugin keep separate state, editor and lifecycle.
4. One MIDI node drives two instruments in parallel; instruments feed effects;
   duplicate device ownership and invalid instrument/audio edges are rejected.
5. Independent A/B taps work when one is unconnected and when their branches
   differ from General Output; recording contains the Output branch.
6. Unequal-latency parallel paths align; rewiring, bypass and failures do not
   hang playback; source and mode switches leave no competing device streams.
7. Named preset round-trip restores plugin sound/settings, graph and layout;
   missing plugin or unsupported state recall remains explicit.
8. Signal plus processing remains usable in both orientations and short/narrow
   windows; moving/resizing nodes keeps wires attached; picker works from Add
   and right-click with vendor/category search and keyboard cancellation.
9. Waveform variants display real A/B, freeze, resize and capture correctly;
   existing Analyzer views, source recording and transport regressions pass.
10. Native frame closing hides an editor without deleting its node, multiple
    instances coexist, and commands/events target the intended frame only.

The working tree already contains extensive unrelated and overlapping local
changes. Preserve them; do not reset, bulk-format, stop the user's running app,
or overwrite their current audio/MIDI session during verification. Use isolated
fixtures and disposable host instances. Report any real-plugin/device checks
that could not be exercised.

## Integration clarifications

- Audio-source Pause holds the source cursor while the graph continues to
  render silence at General Input, allowing instrument notes and effect tails
  through the same output stream. Recording does not overwrite the held file
  position during pause. Single mode keeps its existing pause behavior.
- Report the General Output path's latency to the file player so leading delay
  and final buffered samples are handled correctly. A/B alignment applies only
  to measurement taps; analyzer-only paths do not add audible output latency.
- Flush delayed analyzer samples at file end without appending those extra
  frames to General Output recordings.
- Full-document graph updates carry their revision. Reject a stale revision
  with HTTP 409 and refresh the authoritative graph before another edit.
- Saved Single state is discoverable through an explicit restore control after
  restart. Apply saved plugin state before enabling automatic MIDI or audio.

## Verification boundaries

Development checks use disposable roots, fake output/MIDI devices, and isolated
plugin workers. The preceding workers also exercised two independent Blue Cat
Gain VST3 and Auburn Couture CLAP instances: stereo DSP, distinct instance state,
complete state round-trip, hidden editors and timeout isolation. These checks
did not open physical audio/MIDI devices or operate the user's active project.

Desktop compilation and browser fixture checks are separate from physical
device testing. Final delivery must distinguish them and must not imply that
all installed plugins, live hardware or a packaged desktop build were tested.

Final development validation:

- 62 Python tests passed across Patcher graph/service/source routes, worker RPC,
  frontend HTTP contracts, Signal live/stream and recording tests.
- Five focused Node checks passed: waveform math, silent A/B presence, graph
  recording lifecycle, Playground transport and Signal integration.
- The playback harness passed 21 cases, including graph pause monitoring,
  latency-aligned recording and analyzer-only end-of-file tails. The targeted
  pause regression passed again after the final monitor-recording race fix.
- `cargo check` passed for the desktop shell.
- `tools/tests/patcher_ui_fixture_server.py` provides a disposable real graph
  router with mocked processors for browser interaction checks. Grid updates,
  node creation, wiring and preset saving were exercised, and the actual VEXT
  logo fallback and built-in icons were visually inspected.
- Slow plugin loading can be cancelled without holding a graph API request for
  the load timeout; its isolated cleanup regression passed.

Physical audio/MIDI devices, FL Studio VSTi itself, and full packaged-desktop
editor window lifecycle remain unverified. No running user project was used for
these checks.
