# Changelog

All notable changes to VEXT are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- A plugin chip next to Bubble mode in the header, on every tab, while a plugin's window is open: a click shows or minimizes the plugin, the same as its minimize button. Its equalizer moves while the plugin runs.
- The plugin window's info button (i) shows the plugin's buffer size, CPU use and dropouts, with a warning when the plugin cannot keep up in real time. The Playground no longer shows the buffer line.

- Configuration > DAWs > VEXT controller script: the card now shows "FL MIDI setup" (the VEXT input and output Port numbers read from FL Studio's settings) and, when they are not set up correctly, numbered steps. Connection messages now name the exact FL MIDI setting (for example, the VEXT input and output must share one Port number) instead of only "no heartbeat received".

- Release and portable artifacts now carry the VEXT MIDI helper, static driver payload, manifest, and host library.

- Configuration > DAWs > VEXT controller script: the card now shows the VEXT MIDI port driver state and offers, after a successful script install, an explicit "Install MIDI port" consent (UAC is asked by the helper only); "Install / repair MIDI port" and "Remove MIDI port" stay available in the card.

- Actions > Organize: multiple selection. Each card (and each Unorganizable row) has a checkbox; a toolbar gives Select all, Clear selection, a live count and Propose / Mark / Unmark for the selected rows only. Shift+click selects a range, Ctrl/Cmd+A selects all visible, Esc clears.

- Actions > Organize: "Mark Unorganizable" on each card (and "Mark all listed as Unorganizable"), with an
  "Unorganizable plugins" list below to unmark them again; a marked plugin stays where it is installed.
- Configuration > DAWs > Pro Tools: a new switch, "I don't use Pro Tools: offer to quarantine my AAX
  plugins". When it is on, Actions > Cleanup has an "AAX plugins" section that lists every AAX plugin
  (whether or not Pro Tools is installed) with "Propose quarantine for all listed"; the proposals are
  applied from Actions > Pending like any other, and quarantined plugins can be restored from the Quarantine
  tab. Off by default; it only lists, nothing is proposed or moved until you ask.
- New plugins show up within seconds. When the plugin-folder watcher sees only new installs (nothing
  removed or updated, up to 200 plugins), it catalogs just those plugins on their own and refreshes the
  plug-in list at once, instead of waiting for a full scan that re-walks every folder and every plugin (about
  40 s for ~1,000 plugins). The full scan still runs a few seconds later for what only it does (relocations,
  quarantine proposals, whole-catalog upkeep), and takes over immediately if a new entry can't be cataloged
  alone. The Log now shows the timeline ("Plugin watch: started", "N new plugin(s) found, adding them now",
  "N plugin(s) added in X s").

### Changed

- Editor render diagnostics are written to logs/worker-stderr.log.
- Startup splash: opaque dark card instead of a fully transparent window, with a smaller logo and a taller loading bar.
- Hidden Playground browser audio is no longer cut: the browser is never closed or paused because of
  inactivity (the idle close and its `browser_idle_close_s` setting were removed). Hidden memory trimming
  applies only when the backend explicitly reports no audio activity.

- The plugin-folder watcher starts checking 1 s after the backend is up (was 3 s).

- FL Studio's Plugin database is no longer given visible backup folders (`Organization.vext-backup-…`,
  `Thumbnails.vext-backup-…`). Organization, thumbnail and resize changes now run in place inside a
  private, crash-recoverable transaction (journal under VEXT's data folder): on success nothing is left
  behind, on failure the files are restored byte for byte. An FL-native plugin's original thumbnail is
  kept privately before VEXT first replaces it; other thumbnails are not kept. Older backup folders are
  not deleted automatically; Configuration > Storage lists them as "Old VEXT backups (from earlier
  versions)". See docs/FILE_SAFETY.md.

- VST3 plugins (and Waves, through their WaveShell VST3) are now hosted exclusively by VEXT's own VST3 host;
  `pedalboard` was removed. The per-plugin VST3 "route" fallback (`vst3-routes.json`, `--vst3-route`) is gone
  because there is one route. Plugin state saved by the old host still restores (JUCE state blobs are read
  natively). Waves shell listings no longer load every plugin (seconds instead of ~20 s).

### Removed

- The `pedalboard` dependency (requirements, PyInstaller spec, third-party notices).
- Experimental FL Native hosting, its adapter and workers, and the FLEX pack cache feature.
  FL-NATIVE entries remain catalog-only and unavailable to open, like AAX.
  Official FL Studio VSTi plugins continue to open through the normal VST2/VST3 hosts.
- Playground BPM/metronome controls, automatic tempo detection and their API routes.
- Removed Full Screen from the plugin container.

### Fixed

- Waves plugins whose window is a web view (for example Sync Vx) no longer open black in VEXT's frame. Their window is no longer cloaked before the plugin attaches (it was only hidden after that), and the render diagnostic no longer claims such a plugin "paints black" (a screen capture is needed to see Chromium surfaces).

- Fixed the header plugin chip not restoring a minimized plugin ('current webview is not a WebviewWindow').
- Waves plugins offered only by the ARA shell (e.g. Sync Vx) now open; stale "channel layout" failures from the old host no longer block Doppler, Enigma and GTR Solo Tool Rack Mono/Stereo.
- Plugin editors are now told their size after opening and repainted after reveal and after restoring from minimize (helps editors that opened black, e.g. Sync Vx).

### Added

- FL Studio connection status, setup, exact preset loading and native preset drag
  are available from the floating library bubble. Loads confirm the FL destination;
  drag uses the uniquely matched Installed preset without requiring the controller.
- Actions > Metadata has Vendor, Type, Categories, Links and Pictures sections,
  each with filters, search, sorting, range/keyboard selection and scoped actions.
  Re-scan, Re-analyze, Re-investigate and Re-capture work on one plugin, selected
  plugins, everything listed or the whole section, with exact eligibility and
  AI-call previews. Background jobs can be stopped; interrupted jobs offer Resume.
- Replaced and removed plugin pictures keep five backups per plugin with Undo;
  these backups can be cleared from Configuration > Storage. Waves pictures copied
  from a bundle are marked Carried over and can be reviewed, removed or re-captured.
  New scans leave each Waves plugin's picture empty until captured or chosen.
  Mono/Stereo variants of the same plugin can share one capture; different plugins
  in the bundle keep separate pictures. Stale VEXT thumbnails in FL are refreshed
  only when requested.
- Every Waves variant shows its bundle size; library and dashboard totals count
  each bundle once. Metadata counts no longer count ambiguous vendors twice.
- Optional FL Database tools replace FL Studio Sync. Organization uses Installed
  Generators/Effects, preserves Vendor/Category folders and matches thumbnails
  through `.nfo` `ps_file_filename_0`. New is never consumed. Missing-catalog lists
  are informational, without dashboard warnings.
- Adding, editing or enabling a scan path in Configuration starts an automatic scan
  right away (when automatic scanning is on). The VST and VST2 format folders default to
  `Program Files\Steinberg\VstPlugins` (64-bit) and `Program Files (x86)\Steinberg\VstPlugins`
  (32-bit); folders shared by several rows are read once.
- Waves plugins stay current by themselves, with no refresh button: a background thread
  fingerprints what decides which plugins the Waves shell offers (Waves Central's license file,
  the installed bundles, the shell file) and, when that changes, lists the shell again in a
  worker process (about 20 seconds, off every request and scan). A scan runs only when the
  plugins offered differ, so licensing, deactivating or installing a Waves plugin shows up in
  the library within about a minute.
- The backend starts about 2.5 seconds faster (about 1.5 s to its first answer instead of
  3.9 s): it ships unpacked (`vext-backend.exe` with an `_internal` folder beside it) instead of
  as a one-file executable that unpacked 72 MB on every start. Plugin host workers start from
  the same executable and benefit too.
- Startup work the first screen doesn't need (location tracking, picture recovery, AI agent
  checks, old-setting clean-up) runs on a background thread, the folder watcher waits 3 seconds
  before its first pass, and the database waits up to 30 seconds for a lock instead of 5, since
  several background threads share it.
- Waves plugins are listed one by one like FL Studio and every other DAW lists them: each
  plugin a WaveShell offers ("C1 comp Mono", "C1 comp Stereo", "Q3 Stereo", ...) is its own
  row with its own picture, instead of one row per bundle ("C1"). Existing bundle copies
  are marked for review; new variants start without a picture. The shell is listed once
  (about 20 seconds, cached); a bundle whose shell isn't listed yet, or that the shell doesn't
  offer, stays one row. FL Database matches FL's Waves records to these rows by shell version
  and name ("Mono/Stereo" is "Mono-Stereo" in FL's names).
- Several AI investigations can run at once (up to 6), for different lists or different
  plugins of one list, each with its own Stop. A plugin already queued or running in another
  investigation of the same kind is left out of a new one.
- Metadata lists can select plugins: tick rows, or "Select listed", then "Investigate selected"
  (also for ones already tried).
- AAX plugins that Avid ships with Pro Tools (ChannelStrip, DownMixer, ...) are named by
  their file instead of all being listed as "Pro Tools".
- Support libraries are no longer cataloged as plugins: a VST2 `.dll` with no VST2 entry
  point (iZotope's `iZRelay.dll`, "Relay (Core)", which `Relay.dll` loads) is skipped.
- Configuration > MIDI redesigned: the styles were scoped to the Audio pane only, so the
  MIDI and Performance panes were unstyled. Inputs are selectable cards and the keyboard
  options sit in their own rows.
- AAX library visibility follows the detected Pro Tools installation automatically.
  Its files and metadata are retained, without a cleanup warning.
- Signal now generates continuous audio in native blocks, directly or through an effect.
  Knob changes preserve playback and phase; Record and Analyzer use the live stream.
  Creating a finite WAV is a separate action. Source power icons are centered.
- Signal designer: animated waveform cards, source power and phase-invert buttons,
  larger scaled knobs, a live unison voice diagram, noise spectrum/stereo cards,
  and an impulse timing/polarity preview. Keyboard editing and reduced motion are supported.
- Fruity Dance follows Playground playback and BPM in its native character window.
  The character is owned by the plugin editor and hidden with it without activating
  another window. Picture capture includes the settings editor only.
- FL Slayer's editor now opens. Its 32-bit engine runs in FL Studio's installed plugin bridge (ilbridge.exe), the only child process the native editor worker may start; it ends with the worker.
- FL Slayer now plays audio and MIDI through its bridge. Its pinned wrapper ignored the generic time-signature call, leaving the bridged engine's signature at zero and causing the remote bridge process to divide by zero and disconnect; VEXT now drives the wrapper's own signature setter instead, and primes one silent block on resume so the first note is not lost. Wasp and Wasp XT stay unavailable: their x64 files are notices without an engine.
- FLEX's editor now opens. It needed one more host call intercepted (PathFileExistsW) so its shared-codec check doesn't show an invisible hard-error dialog.
- FLEX's Library and Play tabs now show all eight installed factory packs (Core Synths, Core 808s, Arksun Cityscape, General Midi Library, Melodic Techno, Mobile Synth Pluck, Mobile Tuned 808 Bass, Olbaid Compendium) with real preset names and macro-knob labels, copied read-only from the FL Studio installation.
- FLEX now plays audio and MIDI. Its channel volume started at zero until a native event supplied it; VEXT now sends that event on activation. Factory presets load in the background, so the very first note can be silent until loading finishes.
- FLEX no longer closes when opening an installed factory pack or the Store. Five of the eight installed packs weren't recognized by the adapter's pack resolver; the Store page looked up optional cached demo audio through a path selector the adapter didn't know and treated as fatal. Demo playback/download, installing, purchasing and account services remain unavailable.
- FLEX no longer closes partway through some presets that build in another installed FL effect (for example Maximus, Fruity WaveShaper, Fruity Love Philter, EQUO, Fruity Flangus, Fruity Convolver). VEXT now resolves any such dependency by its real installed name rather than one hardcoded case, and stops re-copying the same already-prepared effect data on every request, which could otherwise run out of room after enough preset changes in one session and fail a later, previously-working preset.
- FLEX now also shows some of the FLEX packs you already downloaded to this PC (Documents\Image-Line\FLEX\Packs), alongside the installed factory packs: VEXT validates each pack once against a pinned checksum, keeps its own read-only copy, and checks for added, updated or removed packs whenever it starts, when those folders change and when you press Re-index now in FL Database, which shows each step. Not every downloaded pack is included — some require an Image-Line account to use even though the file is already on disk, and VEXT never fakes an account to unlock them, so those stay unavailable. Nothing is downloaded and FL Studio's folders are never modified.

### Fixed

- Waves plugins now open through the WaveShell that actually offers them (e.g. AudioTrack, VEQ3, VComp via the 17.1 shell) instead of always the newest one.

- Waves plugins that only take a mono input (Doppler Mono/Stereo, Enigma Mono/Stereo and similar) now open: VEXT's VST3 host tries stereo, the plugin's own channel counts and default arrangement, then mono-in/stereo-out, mono-in/mono-out and stereo-in/mono-out, feeds a mono input the L/R mean, duplicates a mono output to both channels and logs the arrangement it chose.

- Configuration > DAWs > VEXT MIDI port: "Install / repair MIDI port" now installs the port when it is not installed (it used to run a repair that did nothing), the button reads "Install MIDI port" or "Repair MIDI port" from the verified driver state, and a success message appears only after the port is confirmed installed or removed.

- VEXT MIDI port install no longer fails with "manifest.json is not valid JSON": the payload manifest is written as UTF-8 without a BOM, and the installer also accepts a leading BOM.

- VEXT MIDI port is installed under `%ProgramData%\VEXTMIDI` instead of `Program Files\VEXT MIDI`: Windows does not load a MIDI driver registered from a path with a space, so the port never appeared. The installer refuses any registered path with a space or quote, its folders get an exact admin-only ACL with an Administrators owner, and an older Program Files install must be removed with uninstall before installing again.
- The green "FL" badge is gone from library rows: FL integration lives in the FL Database tab.
- The "Clear" button of the filter dropdowns sits at the top, beside the search box, instead of
  at the bottom of a long list.
- Plugin relocations preserve catalog identity, pictures and picture provenance.
  Old path-keyed pictures can be recovered. Folder analysis covers external moves,
  offline removals, FL database records and thumbnails, with short debouncing and
  a periodic fallback. New organization previews are required after folder changes.
- Automatic plugin detection catches installs completed while VEXT was closed or
  restarting, and installs a concurrent scan missed before it finished.
- Autogun's **Enter preset number** opens a text dialog instead of stopping its plugin worker.
  Cancel leaves the current preset number unchanged. Native modal-idle callbacks no longer flood the log.

## [0.9.0-beta.1] - 2026-11-08

First beta testing candidate. VEXT began as a private tool and is free software under GPL-3.0-or-later.
The stable 1.0.0 release has not been announced. Experimental FL native support is bounded by
[compatibility](docs/FL_NATIVE_COMPATIBILITY.md) and [scope](docs/FL_NATIVE_SCOPE.md).

### Changed

- Keep development briefs and assistant instructions private; public documentation lists supported behavior and limitations. External code contributions are not accepted.

- Prepare version 0.9.0-beta.1 for testing; organize build, release, branding and test helpers under `tools/`.
- Publish maintained FL native compatibility and scope documentation in `docs/` and include it with testing builds.

### Added

- VEXT watches the plugin folders and scans by itself after an install, update or uninstall (Configuration ›
  General, on by default). New plugins appear in Scan › Plug-ins with a toast.
- Pro Tools in Configuration › DAWs: detected automatically, or set its folder.
- **Experimental FL native plugins** in Playground: opens validated installed x64 native plugins
  directly in the shared plugin container, with isolated settings, manual capture and explicit unavailable reasons.
  The confirmed Picture-page Capture all action can capture these editors one at a time in isolated editor-only workers.
  Validated stereo effects support file and browser audio, recording, bypass and Analyzer routing.
  Vocodex supports stereo L-R encoding with a setup reminder; additional sidechain buses are
  unavailable. Convolver impulse loading and wet processing are verified. Fruity Scratcher loads a WAV
  onto its deck.
  Transmitter and Transporter support stereo processing; Transmitter reminds the user to
  raise its initially muted transient or sustain level. Effector's FILTER controls and native
  bypass are verified with processing enabled.
  Thirty-seven validated native instruments support MIDI notes, sustain, audio and Analyzer routing.
  Morphine requires the user to load a preset; PLUCKED! can use Gate for prompt note release.
  SoundFont Player loads user-selected soundfonts, DirectWave user-selected programs and FPC
  user-selected pad samples; Drumaxx supports user-mapped pad keys. Wave Traveller, Fruity Slicer,
  Fruity Slicer 2 and Fruity Granulizer load WAV files through their own editors.
  Slicex loads and plays user-selected audio slices; piano-roll export is unavailable.
  Loading/mapping hints remain visible during playback. Wasp and Wasp XT report that
  their 32-bit native engines are unsupported. Kepler, Kepler Exo and Transistor Bass clear cached
  audio on reset while preserving new notes and the requested transport clock. SoundFont Player
  uses the same bounded reset handling; DirectWave drains until its released voices are silent.
  Native loaders can suspend output safely.
  Newtime and Newtone can audition clips loaded in their own editors through an explicit Monitor
  control, with gain, mute and Analyzer support. MIDI, browser/file input routing and editor export
  remain unavailable or unverified. Choose the audio rate before loading a clip.
  Other native plugins remain editor-only, with capture available and processing controls disabled.
  Plugin-specific limitation notices distinguish release scope, pending integration and unverified
  features, and remain visible in Playground during playback and in the plugin window tooltip.
  Patcher keeps its plugin menus isolated and excludes unverified preset graphs.
  Patcher's two editors and all three FL Studio Mobile editors have verified
  container startup and capture. Mobile uses only selected installed UI/DSP resources in
  its disposable workspace. FL Studio Mobile, Mobile Rack and Mobile Rack FX play through VEXT
  once a synth track or module is added. Nested hosting remains unavailable with a visible hint. VFX Script reports its unsupported embedded runtime and script-context
  services before loading, preventing its startup/Compile stalls.
  VFX Color Mapper, Envelope, Key Mapper, Keyboard Splitter and Level Scaler have verified
  editor controls and capture, with a reminder that note/controller routing is unavailable.
  Dashboard opens with enough room for its toolbar and control properties. Control Surface,
  Dashboard, X-Y Controller, VFX Sequencer and MIDI Out show their unavailable output routing.
- **Playground tempo**: editable BPM and Auto beside the title, with local detection for loaded,
  recorded and live browser audio, manual override and a 100 BPM fallback. Native plugins receive
  tempo and play/pause/seek information; Big Clock can follow playback without an audio stream.
  Native instruments receive a bounded voice limit; the host releases a voice before killing it on note replacement or All Sounds Off.
  DrumSynth Live supports panning and its main stereo output.
  Native wavetable and buffer tables are stable before plugin construction. Native keyboard previews,
  Gross Beat initialization and main audio buffers are repaired;
  Edison sample loading and WAV export are verified in isolation. A per-plugin compatibility
  ledger records verified behavior and outstanding reports. Voltage Controller is blocked before loading.
- **Virtual MIDI**: creates the `VEXT` port at startup when the installed virtual MIDI driver is
  available, with ownership status, output availability and external setup guidance.
- **Catalog**: scans FL Studio native plugins, VST3, VST2, CLAP, Waves and AAX folders (read-only), with stable
  plugin IDs across rescans, vendor resolution and canonical vendor names, categories, types, descriptions,
  store / KVR / Equipboard links, and a full-drive scan for plugins installed somewhere unexpected.
- **Cleanup**: duplicate detection across formats and install locations (CLAP > VST3 > VST2, 64-bit first),
  corrupted-file and AAX review, an Organize tab that files plugins into `<Vendor>\` folders. Every action is
  propose, review, explicit apply; "delete" moves to a quarantine you can restore from. Optional elevation for
  Windows-protected folders, and per-folder access.
- **FL Studio Sync**: mirrors the catalog into FL Studio's plugin browser tree: categories, pictures as
  thumbnails, `.fst` links, new-only or complete sync, and a Check & fix view (fix picture, resize, remove,
  ignore, add).
- **Plugin hosting** for VST3, VST2, CLAP and Waves, including **32-bit plugins** in their own host process.
  Plugin frame with a control bar and Bypass, Capture menu, IN / OUT and Auto-Balance, crash isolation, a
  memory limit and a gapless audio buffer with delay compensation.
- **Playground** with three tabs: **Browser** (a plugin's editor and an in-app browser with audio capture),
  **Signal** (test signals through a plugin: one oscillator with unison, noise and impulses, a master
  volume, a full-height scope, and Record, which turns what comes out of the plugin into the Audio tab's
  file) and **Audio** (waveform editor, record, play selection, loop, mute / compare, fades, Capture).
  Alt + double-click resets a knob. The Signal values and the Audio tab's file and recordings are cleared
  when VEXT closes.
- **Analyzer**: live Spectrum, Spectrogram, Correlation, Imager, meters, a timeline and a settings window.
- **Plugin pictures**: found automatically, chosen from candidates, from a link or from an in-app image
  search; crop in VEXT; learned vendor patterns. Automatic capture runs two plugins at a time (never two
  of one vendor) in pre-started workers, fastest-loading first, uses a VST3 bundle's own editor snapshot
  without opening the plugin, and starts editors that only draw on screen there at once.
- **Database › Metadata**: researched data (links, descriptions, your edits, other vendors, categories,
  pictures) is kept when a plugin is uninstalled and given back when it returns, at the same path or moved
  (same name and format). Vendors and the categories you made are kept the same way. The Metadata pane lists all
  metadata, installed or not, with filters (installed, no plugin, images without plugin, leftovers), search,
  order, select all and **Clear selected (N)**; Vendors and Categories show kept entries as "No plugin" rows.
- **Configuration**: audio devices (WASAPI, ASIO) and MIDI input, Automatic switches, a Storage page that
  measures and clears caches and backups, a Log section and failure reports.
- **Desktop app**: Tauri 2 shell with the Python backend as a local sidecar (loopback only, per-launch token);
  view modes per section; light and dark themes with the official palette.
- **Self-contained installer** (per-user): brings WebView2 and Microsoft's Visual C++ runtimes if the PC lacks
  them, and an in-app **Repair** for the runtimes. A portable folder with the same files.
- **FL Studio launch**: load an exact FL preset from a plugin, using a VEXT controller script and a
  configurable MIDI output (`VEXT` or an external cable). FL Studio Sync installs the controller and tests the connection; its light shows
  FL closed, running or connected, and click-to-load stays off until the controller sends a fresh, authenticated
  heartbeat. Drag Browse and Playground cards into FL's Channel Rack or mixer slots; several matching presets
  ask which one. Missing or quarantined plugins cannot load, and the FL command port is kept out of the
  Playground and toolbar MIDI inputs.
- **Bubble mode**: a global header button turns VEXT into an always-on-top bubble, independent of FL setup.
  Its browser header restores the full app with the current page and Playground session preserved,
  including after opening the Playground's embedded browser. VEXT
  starts in the full interface. Hover or click the bubble to open the
  VEXT's plugin catalog inside the bubble with category and maker filters, type scope,
  search, and Cards, List or Compact views. The header shows Connected, Waiting or FL closed;
  setup controls manage the MIDI port and controller. Click a plugin to load its matched
  Installed FL preset after destination confirmation, or drag the exact preset into FL.
- FL controller errors and tracebacks appear in the Log, with the preset and build context, an error badge and
  duplicate suppression.
- **Branches, builds and releases**: pull-request CI, rebase-only merges and protected linear history on `main`.
  Every `main` push builds the Windows installer and portable download, retained with checksums and source
  provenance for 90 days; release automation prepares drafts for manual publication.
- Optional Authenticode signing in the build (`VEXT_SIGN_*` variables), a version check, third-party notices
  and `tools\release\publish_release.ps1`.

### Changed

- Scan › Plug-ins shows one row per plugin, with a badge for each copy (VST, VST2, VST3, AAX, CLAP, x86 for
  32-bit). Click a badge for that copy's details. Copies are matched more reliably: format and bitness tags and
  the vendor's name in front of the plugin name no longer keep them apart.
- Suggestions to clean up obsolete formats and older copies are now optional and off by default
  (Configuration › General, Cleanup suggestions).
- AAX plugins are suggested for removal only when Pro Tools isn't installed, and a VST3 or CLAP copy no longer
  counts as replacing an AAX one.
- "Mark as FL Cloud" is now "Mark as Unorganizable" (details, ⋯ menu, badge, dashboard): same pin, no longer
  tied to FL Cloud by name.
- FL Studio Sync's "Left at the root" list has an Unorganizable tick for plugins VEXT knows; Apply marks them
  as part of the run.
- The FL Cloud, FL Synced and FL Native tag filters are gone from Scan › Plug-ins (FL Native is already a format).
- Licensed under GPL-3.0-or-later (earlier private commits were MIT). The builds bundle `pedalboard`
  (GPL-3.0). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- The backend runs natively on Windows; Docker is gone.
- Configuration > DAWs shows each DAW as a collapsible panel with its own logo; the FL controller setup (MIDI
  output, install, connection test) lives in the FL Studio panel. The FL connection light is in FL Studio Sync.
- Plugins have no "Load in FL Studio" action; sending to FL is done from the bubble or by dragging a card.
- Database: the Plugin types pane is gone (the two types are fixed), and Categories / Vendors sort by clicking a
  column header (no order selector).

### Fixed

- Native instruments played an octave low (3x Osc and FL Keys were correct): MIDI A4 now
  sounds at 440 Hz, and samplers and slicers play at the pitch of their source.

- DirectWave can open factory programs: its loader no longer crashes when a host path
  is unavailable, and samples next to the program load as usual.

- Newtone can load and edit audio without a processing stream: its editor receives valid
  static rate, tempo and time-signature metadata, preventing a clock-period division by zero.
  Newtime and Newtone remain editor-only and show that playback is unavailable.

- Native controller editors keep their controls inside the plugin frame. Internal controller
  notifications no longer terminate the editor when outputs are disconnected; Formula, Peak,
  Envelope, Keyboard and X-Y-Z Controller show that controller output is unavailable.

- Category tags wiped by a rescan; metadata orphaned when files move outside VEXT.
- Every plugin crashing in the packaged app because of a stale bundled `MSVCP140.dll`; the build now fails if
  the bundle carries a private C++ runtime.
- Xfer plugins (OTT, DJMFilter) that would not open; the JUCE 7/8 click crash in plugin editors.
- A blank first load while the backend was still starting.
- FL click-to-load is robust against FL's own behavior: it hands focus to FL and stops if Windows refuses,
  selects the Plugins Browser tab, walks the folders without collapsing them, checks the running controller's
  revision, keeps its exchange files inside the controller folder, and works in FL's embedded Python.
- "Could not find the WebView2 Runtime" on PCs that have WebView2's files but not its registry entry
  (Windows Sandbox, some company images): VEXT now points WebView2 at the files it finds.

[Unreleased]: https://github.com/SoDianel/vext/compare/v0.9.0-beta.1...HEAD
[0.9.0-beta.1]: https://github.com/SoDianel/vext/releases/tag/v0.9.0-beta.1
