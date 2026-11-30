# FL plugin database

VEXT checks FL's configured `Plugin database/Installed` folder automatically after startup in a separate background process. An indexing notice appears in the main window while the check runs.

The generated tree is separate from FL's Effects and Generators favorites:

```text
Plugin database/
  Installed/                 # FL scan records, unchanged
  Effects/                   # FL favorites organization
  Generators/
  VEXT/
    Effects/
      01 Alp-Com/            # up to 30 presets, sorted by plugin name
      02 Com-Ech/
    Generators/
    .vext-index.json
```

The index copies `.fst` presets with their binary identity metadata. It excludes temporary `New` records and records without presets, keeps same-named plugins as separate entries, and does not require plugins to be in the VEXT catalog. SHA-256 checksums detect changes to Installed metadata/presets and missing or modified index output. Unchanged indexes are left in place. Re-index now forces a rebuild.

Rebuilds are staged beside the destination before replacing the previous managed index. A failed replacement restores the previous folder. Existing VEXT folders without the ownership marker are left alone and reported in the status card. If FL changes its scan during indexing, the previous index is retained and the user can retry after scanning finishes.

Re-index now rebuilds the alphabetical plugin index. The retired FL Native runtime and FLEX pack cache are no longer started, validated or rebuilt. Existing user cache files and installed or downloaded FL Studio content are left in place.

FL Database includes compact metrics; plugin lists appear only in searchable detail dialogs with type/format and vendor filters. The organization wizard selects Effects/Generators, vendor/categories, optional thumbnails with size examples, and reviews the choices before applying. Category organization can repeat a plugin across folders. Thumbnail coverage is measured against selected Installed entries; missing images link to Actions > Pictures.

Install or update the controller script in Configuration > DAWs. FL Database detects its status and links there when setup is needed. File organization and alphabetical indexing do not depend on an active MIDI connection.

Validation uses temporary FL records (`tools/tests/test_fl_index.py` and `tools/tests/test_fl_database.py`); these tests do not modify the installed FL database.

The controller uses a single self-contained `device_VEXT.py` and an append-only `script.log` under FL's `Settings/Hardware/VEXT`. The installer embeds the controller location and a per-user authentication key in that script. Signed requests use the existing log as a local fallback; MIDI commands and navigation ticks also remain supported. Signed log entries carry acknowledgements, heartbeats, and diagnostics. FL uses only sequential text reads and append writes, which its Python sandbox supports. Delivery retries use the same request ID until acknowledgement; IDs execute once per controller session, and requests from before a controller restart are rejected. No request, response, heartbeat, or configuration JSON files are needed in Hardware/VEXT. Legacy VEXT files are archived under `%APPDATA%/com.vext.app/fl-bridge/controller-backups` when the controller is installed or updated.

The bubble requires an acknowledged controller ping in the current FL controller session before showing Connected, and refreshes that proof periodically. Heartbeats alone do not establish a working MIDI route. The MIDI output remains open for the backend session, including between pings and loads, while ticks advance browser navigation; FL callbacks are guarded against re-entry. Effects are aimed through channel routing, restored afterward, and report the observed destination slot. After a controller update, reload VEXT in FL MIDI settings or restart FL Studio.


Loading and dragging use the managed alphabetical copy. The index manifest maps each exact Installed preset key to its VEXT section, group and file, including checksums for its source preset and metadata. The bubble keeps Installed keys as stable identities, displays the VEXT browser path, and resolves that key again to the indexed file at load/drag time. The controller descends directly through VEXT → Effects/Generators → alphabetical group and searches only that group's leaves. An indexed copy that is missing or has changed requires re-indexing. The diagnostic `--fl-controller-locate <database> <Installed key>` verifies browser selection without opening a plugin.
