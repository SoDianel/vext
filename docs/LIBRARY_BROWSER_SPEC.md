# VEXT library browser repair and sidebar redesign

## Follow-up: stop MIDI feedback into FL

The user reports FL Studio lagging as if it receives continuous MIDI. The
managed virtual cable currently relays every incoming message; a configured FL
output can therefore be fed straight back to FL's input. The running backend
reported 75,535 received and 75,535 forwarded messages, although its counters
were stable during a two-second sample. Treat this as a plausible feedback path,
not proof of the exact live source.

- Keep automatic creation of the VEXT virtual port, but forward only an exact
  VEXT command that the backend explicitly authorized for the current request.
  Consume each authorization before forwarding, so echoes cannot repeat it.
- Ignore channel MIDI, clock, unrelated SysEx, malformed commands, unauthorized
  commands and replayed commands without putting normal FL traffic into the
  relay's fault state. Bound/expire pending authorizations and retain diagnostics.
- Keep external MIDI outputs working unchanged. A successful VEXT ping or load
  must still transmit its existing 40-byte SysEx to FL's controller exactly once.
  Cancel authorizations when a send fails; do not auto-install a controller.
- Test flood/replay behavior and request handoff using disposable fake drivers;
  where available, test the installed MIDI driver with a uniquely named temporary
  port rather than using or changing the user's active VEXT/FL session.
- Preserve existing source, main branch and local work. Build separate updated
  artifacts without stopping the user's currently open VEXT or FL project.

## Follow-up: actual FL `.fst` library and native drag

The user clarified that bubble-mode FL drag is for a running, focused FL Studio
and must browse installed `.fst` files, including those with no VEXT match.
The prior implementation incorrectly showed only the VEXT catalog and performed
two inventory-wide lookups during a drag; native OLE itself was not exercised.

- The bubble lists actual `.fst` files in FL's Installed Effects/Generators
  directories, including files without matching VEXT records. Use VEXT metadata
  and pictures when identity is known; keep unmatched presets usable with a
  neutral maker/category/thumbnail. Never guess a VEXT identity from a name.
- Each card retains its precise, root-validated `.fst` key. Clicking requests
  that preset via the existing FL controller flow; dragging uses Windows native
  OLE file drop containing that precise `.fst`, not the VST/CLAP binary.
- FL must be running and the current working context for the native action.
  Keep the FL controller optional for file dragging. Show a clear status when FL
  is closed or not the active target, rather than silently treating the drag as
  successful. Avoid modifying the user's open FL project during verification.
- Build the inventory asynchronously while browsing; never rescan all installed
  records during an active pointer gesture. Revalidate the chosen file, current
  identity, quarantine status and containment on the native handoff. Preserve
  pointer capture, click suppression, cancellation and the bubble sidebar/views.
- Add isolated matched/unmatched `.fst` coverage and a real Windows native
  `.fst` drag payload test, in addition to browser interaction regressions.
  Build updated artifacts without forcibly closing the user's open FL project
  or their currently running VEXT instance. State any real-FL test boundary.

## Follow-up: automatic MIDI startup and main branch

The user expects VEXT to create its virtual MIDI port when the application
starts, and requested carrying all local work to `main`. This supersedes the
earlier interpretation that the virtual MIDI service should start only through
bubble setup. FL load/drag controls still belong in bubble mode.

- Start the existing `virtual_midi_service` before the MIDI input monitor so an
  owned VEXT port is reserved immediately and cannot feed the monitor.
- Preserve `VEXT_VIRTUAL_MIDI=0/off/false`, service idempotence, and graceful
  application startup when the installed driver is missing or fails. Keep the
  existing shutdown cleanup and explicit bubble status/start controls.
- Inspecting GET routes must remain read-only; startup creates the port, without
  installing the FL controller or loading plugins.
- Update the obsolete no-startup test to verify startup order, failure handling,
  disabled service behavior, ownership/reservation, and shutdown cleanup.
- Preserve all existing local work while switching to `main`; do not discard,
  auto-commit, push, or merge unrelated remote changes.
- Continue the requested Luna implementation, Terra verification/build workflow
  on `main`. Confirm fresh packaged startup behavior and artifacts.

## Follow-up: restore FL integration in bubble mode (November 11)

The user clarified that FL integration belongs in **bubble mode**. Restore the
connection indicator, click-to-load into FL, and native preset drag-and-drop
there, while keeping this spec's new sidebar and corrected cards. The original
working tree had removed the bridge before the redesign began; rebuilding that
tree carried those removals into the delivered app. Preserving catalog-only
selection in the bubble is superseded by this clarification.

- Keep main VEXT catalog/detail/playground behavior and the optional FL Database
  organizer. Do not revert unrelated metadata, scanning, hosting, or database work.
- Restore missing local bridge/controller backend modules and desktop native
  `fl_drag_preset`/`fl_focus` commands and narrowly scoped main/bubble permissions
  as needed. Reuse reviewed HEAD versions as source material, adapting APIs to
  the current Installed-record matching and Waves/location identity logic.
  Do not perform a wholesale git checkout or revert of shared files.
- Bubble shows FL connection state and useful disconnected/setup guidance.
  Provide reachable connection setup controls in bubble mode (port selection,
  controller install/update and connection test), reusing existing controller
  protocol. GETs must remain read-only; controller install is an explicit UI
  action. Do not silently install scripts or load plugins during verification.
- Bubble cards load the exact matched FL `.fst` on click/keyboard activation;
  show the existing destination confirmation/session skip option and surface
  pending/success/failure status honestly. Never guess an ambiguous preset.
- Pointer drag from a card in any view invokes the native OLE file drag with
  the exact validated preset path. It works without the live controller when
  FL can accept a file drop. Distinguish dragging from click-to-load, suppress
  the release click, and check that the left button remains held after async
  resolution. Button-based cards must not be excluded by generic button guards.
- Keep bubble expanded while dragging, resolving a drag, selecting a preset,
  or confirming a load. Refresh must not replace the active drag/pending card
  or disrupt confirmation/chooser state. Preserve bubble's own dragging.
- Show load/drag guidance in bubble footer; use neutral offline cards with
  drag affordance when loading requires a connection. Missing/corrupt/
  quarantined/unsupported plugins or absent presets produce actionable errors.
- Validate backend preset authorization, traversal rejection, ambiguous presets,
  read-only status and explicit load/install actions using disposable fixtures.
  Adapt retired `test_no_fl_bridge.py` assumptions to bubble-only integration;
  avoid starting/reserving a bridge at ordinary application startup if not used.
- Add meaningful bubble interaction regressions covering actual button card
  drag threshold, async pointer release, native drag hold, click suppression,
  reconnect/load confirmation, keyboard activation, and all three view modes.
  Native command registration/capabilities and packaged assets must be checked.
  Keep the sidebar and lifecycle regressions passing, and inspect the updated
  bubble UI with connection/confirmation in both themes. Use project browser
  tooling and/or the Orca browser skill per applicable instructions.
- Continue requested workflow: Luna implements; Terra independently verifies
  and fixes issues, then runs a fresh release build. Report actual verification
  limits if no real FL drag/drop/load is exercised. No publishing or installation.

## Goal and reference

Repair the floating VEXT library shown in the supplied screenshots. Take the
PlugIndex reference's compact hierarchy, quiet row styling, section headings,
maker initials, and aligned counts as the visual direction. Keep VEXT's existing
theme and library selection behavior. This is a local library UI change.

## Current defects

- Global `button { height: 28px; ... }` in `app/static/style.css` applies to
  `.fln-card`, collapsing pictures, names, and vendor text into a badge strip.
- `library-bubble.js` renders unclassified group buttons, while its stylesheet
  expects `.fln-group`, `.fln-group-name`, `.fln-group-count`, and a selection
  class. The buttons consequently flow inline into confusing partial columns.
- A Category/Vendor switch hides half the browse hierarchy. The reference uses
  visible, labeled sections instead.

## Sidebar layout

1. Retain the All / Effects / Instruments type control at the top. All is the
   default; Instruments maps to the API's `synth` type.
2. Replace the Category/Vendor mode switch with two simultaneously available
   sections: CATEGORY and MAKER. Each has an accessible collapse button and a
   chevron reflecting expanded state. Initially both are expanded.
3. Place a full-width All plugins row above the sections. It clears category
   and maker selections while retaining the type and global search.
4. Category and maker entries are always a single vertical list, including at
   narrow supported widths. Each row has a small mark, a left-aligned label,
   and a right-aligned tabular count. Never wrap multiple buttons beside each
   other. Long labels truncate with a full-label tooltip; counts stay visible.
5. Category marks may use simple inline symbols or SVGs; makers use two-letter
   initials in a small neutral square. Use a subtle filled selected row and
   clear hover and keyboard focus states, without individual outlined pills.
6. Include a labeled Search makers input inside the Maker section. It filters
   maker navigation only, not the displayed plugins, and shows a helpful empty
   message when no maker matches. Alphabetical ordering is sufficient.
7. Use a sidebar around 220px wide (roughly 190px at narrower widths), with
   independent scrolling from the result pane. Both sections remain reachable
   when the catalog is long or one section is collapsed. No horizontal scroll.
8. Keep the VEXT library footer note and existing toolbar/restore/close controls.
   Do not add the reference's Yours, Deck, Chain, or Library health features.

## Filtering and state

- Global search continues matching plugin name, vendor, format, and category.
- Select one category and one maker independently; combine them with AND, plus
  type and global search. Clicking the active row again may clear that facet.
- Show meaningful section counts: category counts reflect type/global search
  and selected maker, maker counts reflect type/global search and selected
  category. Count a plugin at most once within a given category.
- Preserve the selected facets when an intersection is empty; show an explicit
  No matching plugins state and Clear filters. Do not silently switch filters.
- All plugins count reflects type/global search before category/maker filters.
- Result heading identifies active category/maker; header count matches results.
- Clear filters resets type, both facets, global search, and maker search.
- Keep focus and sidebar scroll stable through filtering and the five-second
  refresh. Maker typing must support multiple characters without losing focus.
- Collapse state survives repaint/refresh within the open page. No new storage
  or backend endpoints are required.

## Plugin result rendering

- Cards explicitly override inherited control height, alignment, wrapping, and
  shrink behavior as needed. At normal panel width (about 866px), each card has
  a visible 4:3 thumbnail area, plugin name, vendor, and type/format badges.
- Use actual catalog images when available; missing and failed images get a
  visible neutral VEXT placeholder without collapsing the thumbnail area.
- Names and vendors are readable and truncate cleanly with descriptive tooltips.
- Preserve Cards, List, and Compact modes. List rows have thumbnails and readable
  text; Compact rows omit thumbnails. All three modes fit their result viewport.
- Support light/dark themes, native keyboard button activation, visible focus,
  and existing reduced-motion behavior.
- Keep `library:select` and `bubble_restore` IPC behavior and Escape/close/hover/
  drag lifecycle intact. Do not alter the main catalog or launch plugins in tests.

## Implementation scope

Primary files: `app/static/bubble.html`, `app/static/css/library-bubble.css`, and
`app/static/js/library-bubble.js`. Keep changes scoped to the library. Avoid
global button changes. Preserve all unrelated work already in this dirty tree.

## Acceptance and verification

Luna implements this spec first. Terra independently reviews the result, fixes
defects it finds, verifies behavior, then builds the release.

- Run existing `node tools/tests/test_bubble_ui.mjs` and
  `node tools/tests/test_bubble_mode_ui.mjs` lifecycle regressions.
- Add a focused browser regression with disposable fixture data. Use the actual
  production HTML/CSS/JS with the global stylesheet loaded, so it catches the
  inherited-height defect and partial-column regression. Follow the existing
  Chromium/CDP test conventions if helpful; do not touch real user inventory.
- Verify cards have visible image/name/vendor/badges; list and compact layouts;
  one-column sidebar rows and aligned counts; category+maker/type/search filters;
  no results; maker search; collapse; refresh/focus stability; missing/failed
  images; long labels; and selection IPC using a stub.
- Inspect screenshots at approximately 866x583 and a narrower 650x500 viewport
  in dark and light themes. Save review artifacts under `.scratch/library-ui/`.
- Run the applicable checks, then `tools/build/build_release.ps1` to create the
  installer and portable artifacts under `release/`. Report exact output paths
  and any build blocker honestly. No publishing, installation, or commits needed.
