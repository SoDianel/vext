# VEXT virtual MIDI: implementation design

## Scope and verdict

Build VEXT's own legacy WinMM user-mode driver. It uses only documented WinMM driver entry points and a private VEXT protocol; it does not clone, redistribute, or interoperate with teVirtualMIDI/Cymatics. The port is named `VEXT`, exists as one static WinMM input and one static WinMM output, and is enabled only after explicit user consent.

```mermaid
flowchart LR
  FL[FL Studio / WinMM client] -->|midiOut/midiIn| D64[driver DLL x64]
  C32[32-bit WinMM client] --> D32[driver DLL x86]
  D64 --> IPC[private shared memory + events]
  D32 --> IPC
  IPC <--> H[VEXT host library]
  H --> P[Python backend / Tauri shell]
  I[elevated installer] --> R[Drivers32 both views + app-local DLLs]
```

## End-to-end flows

### Install and enumeration

```mermaid
sequenceDiagram
  participant U as User
  participant V as VEXT
  participant E as Elevated helper
  participant R as Registry/files
  participant W as WinMM client
  U->>V: Select Enable VEXT MIDI
  V->>U: Explain static WinMM driver, UAC, rollback
  U->>E: Consent/UAC
  E->>R: Stage signed/approved x86+x64 DLLs and Drivers32 values
  E-->>V: Installed, or rollback + diagnostic
  V->>V: Start host only after explicit enable
  W->>R: WinMM enumeration
  W->>D: Load matching x86/x64 DLL on first query
  D-->>W: GETNUMDEVS=1, GETDEVCAPS name=VEXT
```

### Client open and bidirectional traffic

```mermaid
sequenceDiagram
  participant C as WinMM client
  participant D as VEXT DLL in client
  participant Q as Shared rings/events
  participant H as VEXT host
  C->>D: MODM_OPEN / MIDM_OPEN
  D->>Q: Attach client slot, increment generation
  D-->>C: success
  C->>D: MODM_LONGDATA(SysEx) or MODM_DATA(short)
  D->>Q: Validate length, copy immutable packet, signal host
  Q->>H: Host consumes, authorization/rate/mute policy
  H->>Q: Packet for output fan-out
  Q->>D: Signal client output event
  D-->>C: MIDI input callback / queued MIDM_DATA or completion
```

The direction names must be documented carefully: a WinMM output client sends into VEXT; a WinMM input client receives packets emitted by VEXT. A client may open input, output, or both. Multi-client operation is an explicit host policy: allocate bounded client slots (initially 8), fan out host-to-input packets to all eligible readers, and serialize output writers. On overflow, drop the offending packet, increment diagnostics, and mute only the offending client/direction unless a global fault is detected.

### Failure, lifecycle, and updates

```mermaid
flowchart TD
  A[VEXT not running] --> B[driver still enumerates]
  B --> C[open succeeds only if IPC host handshake is available]
  C -->|not available| E[return MMSYSERR_NOTENABLED/GENERIC error; no hang]
  H[VEXT crash] --> I[heartbeat/epoch expires]
  I --> J[driver drains/invalidates slots; clients receive close/error]
  K[Update] --> L[stop host, close client sessions]
  L --> M[stage new version beside old]
  M --> N[atomic helper transaction in both registry views]
  N --> O[restart clients; old DLL remains until no loaded instance]
  P[Uninstall] --> Q[explicit consent + backup values]
  Q --> R[remove VEXT values, restore prior values, retain rollback log]
  S[Windows upgrade] --> T[verify files/registry and repair only with consent]
```

The port should remain enumerable when VEXT is stopped so other apps do not see device churn, but open/traffic must fail fast with a bounded timeout. VEXT startup and shutdown must never make a client hang. A crash is detected by a shared heartbeat and process/session epoch; stale mappings are rejected after restart. During update, never overwrite an in-use DLL: versioned app-local files plus a helper transaction and client restart are safer.

## Components and proposed Rust layout

```text
desktop/vextmidi/
  Cargo.toml                 # isolated workspace, not referenced by desktop/src-tauri
  driver/                    # cdylib, panic=abort, x86 + x64 builds
    src/lib.rs               # DriverProc, modMessage, midMessage exports
    src/winmm.rs             # documented constants/structures/message dispatch
    src/ipc.rs               # private mapped-section/ring protocol
  host/                      # Rust library used by Python/Tauri host
    src/lib.rs               # lifecycle, fan-out, policy, diagnostics
    tests/protocol.rs
  harness/                   # Windows-only LoadLibrary/GetProcAddress tests
  installer/                 # elevated helper; no automatic elevation
    src/main.rs              # both registry views, staged copy, rollback
```

The driver should be a small `cdylib` with a stable C ABI and explicit `#[no_mangle]` exports. Build x64 and x86 with panic abort and a static CRT policy chosen and documented; avoid Rust unwinding across the ABI. **CORRECTED (coordinator, 2026-11-25):** the DLL must NOT live in VEXT's own (per-user / portable, user-writable) folder. A DLL registered under HKLM `Drivers32` is loaded into every WinMM client process, including elevated ones; if a standard user (or malware running as that user) can overwrite it, that is a local privilege-escalation / code-injection path. The elevated installer therefore copies the DLLs into an admin-only-writable machine directory (`%ProgramData%\VEXTMIDI\<version>\`, ACL: owner Administrators, Administrators/SYSTEM full control, Users read+execute) and registers that path; see "Installer, uninstaller and the fixed port" below. **CORRECTED (T-034, 2026-11-26): the root has NO space.** WinMM does not load a `Drivers32` driver whose registered path contains a space: a fresh process enumerating WinMM never loaded a `C:\Program Files\VEXT MIDI\...\vextmidi64.dll` entry, quoted or unquoted, while the same DLL at a space-free path was loaded and exposed the port (Windows 11, build 10.0.26300). So `%ProgramFiles%` is no longer used, and the installer refuses any registered path that contains whitespace or a quote. The installer must validate architecture, ACLs, hash, and registry view before committing.

## Private IPC protocol

Use one named mapped section per user/session, with a random install/session suffix and a restrictive SDDL granting only the interactive user SID and VEXT service identity. Create named auto-reset events for `host_to_driver`, `driver_to_host`, and `shutdown`; never rely on inherited arbitrary handles. The driver opens the section/events, validates a magic/version/total-size/epoch, and rejects stale or malformed objects.

Suggested fixed header (little-endian, packed only at serialization boundaries): magic `VEXTMIDI\0` (8), protocol version u32, header size u32, total size u32, epoch u64, heartbeat counter u64, ring offsets/sizes u32 pairs, max message u32 (65535), flags u32, and atomic indices. Each SPSC ring is a byte region of fixed-size records: `{len:u32, kind:u16, flags:u16, sequence:u64, payload[len], crc32:u32}` rounded to 8-byte alignment. A record is committed by writing payload/CRC then publishing the atomic producer index with release ordering; consumer reads index acquire, checks bounds/CRC, then advances. No pointers cross the mapping. Use a bounded ring and fail closed on a full queue.

The host owns rate limiting (2000 messages/s and 262144 bytes/s), request authorization (one exact request ID, 30-second TTL, max 32 pending), mute/fault counters, and SysEx max 60000 logical bytes (transport max 65535). `F0 7D VEXT 01 + 32 lowercase hex + ASCII JSON + F7` and tick version 2 are carried unchanged. The driver validates MIDI framing and max length but does not interpret VEXT JSON or secrets. This preserves current `Cable` behavior while moving the native transport under VEXT's control.

## Host integration and behavior

Expose a small Rust host API callable through a C ABI/ctypes or a Tauri command: `install_status`, `start`, `stop`, `send_packet`, `poll_packet`, `authorize(request_id)`, `revoke(request_id)`, and counters. Python should replace the current `native()`/`Cable` adapter behind the same `virtual_midi_service` surface; Tauri can consume status without owning the mapped section. `/virtual-midi/start` remains explicit. If the host is unavailable, `start()` reports `unavailable` and backend startup continues as today.

## Test plan

Without installing anything, build the DLL into a temporary directory and have a Windows harness call `LoadLibraryW`, `GetProcAddress`, then `modMessage`/`midMessage` directly. Test capability structures, short-message packing, SysEx headers/completion, malformed lengths, duplicate opens, reset/close, heartbeat timeout, ring full, stale epoch, and x86/x64 ABI fixtures. Test host rings with multiple producer/consumer threads, fuzz record lengths/indices/CRC, authorization expiry/replay, rate limits, and crash recovery.

On a disposable test profile (never the developer machine by default), the acceptance suite should install with UAC, verify both registry views, enumerate through Python ctypes, open/send/receive from 64-bit and 32-bit WinMM harnesses, and run FL Studio. Repeat on Windows 10 and 11 with MIDI Services enabled/disabled where supported. Test uninstall rollback and upgrade with a client that has the old DLL loaded. Separately test DirectMusic, KS, WinRT/MIDI Services SDK and protected/signature-enforcing clients; absence there is an explicit support boundary unless a future adapter is added.

## Risks and mitigations

1. DLL runs in every WinMM client: keep the shim tiny, bounds-check all inputs, use timeouts/no blocking under loader lock, panic abort, and fuzz the dispatch layer.
2. 32-bit/64-bit registry and ABI split: ship/test two binaries and write both registry views transactionally.
3. AV heuristics or policy reject an unsigned DLL: sign VEXT binaries with the product certificate where available, keep files app-local, publish hashes, and provide a diagnostic; this is not a kernel-signing claim.
4. Static enumeration and updates: require DAW restart, keep versioned files, and never replace a loaded image.
5. Windows MIDI Services and non-WinMM clients may differ: declare WinMM/FL as baseline, run compatibility tests on both OS versions, and consider a separate MIDI Services adapter later.

Additional risks are user/session ACL mistakes, event loss, ring starvation, SysEx size differences in clients, duplicate port names, and host crash recovery. Every failure path must be bounded and observable.

## Phased plan and gates

Phase 0: document WinMM constants and build a no-install harness. Gate: direct dispatch tests pass on x64 and x86.

Phase 1: implement private rings/events and host policy behind test-only names. Gate: fuzz/soak tests, crash/epoch recovery, and current VEXT authorization/rate-limit tests pass.

Phase 2: implement the DLL's documented WinMM surface and host integration. Gate: a test harness enumerates `VEXT`, sends short and 60000-byte SysEx messages, and verifies completion and fan-out without installation.

Phase 3: implement the consented elevated installer/rollback. Gate: both registry views, clean uninstall, upgrade with loaded DLL, ACL verification, and no writes outside the VEXT install scope.

Phase 4: Windows 10/11 and FL acceptance. Gate: FL sees exactly one `VEXT` input/output after restart, controller requests succeed, VEXT-off fails fast, and no regressions in ordinary backend startup. Non-WinMM support is a separate, explicitly accepted milestone.

## Verified versus assumed

Verified on this machine: the Cymatics user-mode precedent, its WinMM names, the supplied binary hashes/observations, current VEXT name/protocol/limits/lifecycle, and read-only WinMM enumeration shown in the analysis document. Design choices and all behavior of the new Rust code are assumptions until the phased tests pass. Windows 10, FL Studio with the new driver, Windows MIDI Services SDK visibility, protected clients, and production signing/AV acceptance remain unverified.

## Installer, uninstaller and the fixed port (coordinator update 2026-11-25)

Because the port is **static** (declared by the driver DLL, present for as long as the driver is registered, and only seen by a WinMM client when it (re)starts), install, update, repair and uninstall are first-class features, not an afterthought. Requirements derived from that:

### F1. What "fixed port" means for the product
- One input + one output, both named `VEXT` (<= 31 UTF-16 units), reported by the DLL for as long as it is registered. Adding another port later means shipping a new driver version (new DLL version + re-registration), never a runtime call. The driver exposes a `ports` table (const, 1 entry now) so a later release can add entries without redesign, and the installer manifest records the port-table version.
- The port exists whether or not VEXT is running. VEXT stopped => `open` fails fast (bounded, no hang): an error return within 250 ms.
- The user must be told, before consenting: "the VEXT MIDI port appears in other apps after they restart; apps that are open now will not see it".

### F2. Separate elevated helper, never implicit
- `vextmidi-setup.exe` (Rust, `requireAdministrator` manifest, console + JSON output, no GUI of its own) is the ONLY component that writes HKLM or the install folder (`%ProgramData%\VEXTMIDI`). VEXT itself and VEXT's per-user setup stay non-elevated. VEXT's Configuration > MIDI screen shows state, explains the effect (F1), and starts the helper with a UAC prompt only after the user presses "Install VEXT MIDI port". Commands: `status --json`, `install --payload <dir> [--json]`, `uninstall [--json]`, `repair [--json]`, `--dry-run` on all of them. Exit codes documented; every command is idempotent.
- The helper copies itself to `%ProgramData%\VEXTMIDI\vextmidi-setup.exe` so it can uninstall even when VEXT is gone, and registers an entry under `HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\VEXT MIDI` (DisplayName "VEXT virtual MIDI port", UninstallString = `"...\vextmidi-setup.exe" uninstall`, Publisher, DisplayVersion) so Windows Settings > Apps can remove it. A copy of the version/hash manifest goes in `HKLM\SOFTWARE\VEXT\MIDI` (values `InstallDir`, `Version`, `Slot64`, `Slot32`, `Sha256_64`, `Sha256_32`, `Installed`). VEXT's own installer/uninstaller (per-user) must, on uninstall, detect the driver and OFFER to remove it (launching the helper elevated, with consent); declining leaves a working driver and says so. The portable zip never installs the driver silently.

### F3. Layout and ACLs
```
%ProgramData%\VEXTMIDI\
  vextmidi-setup.exe
  manifest.json               # version, port table version, sha256 of every file
  1.0.0\vextmidi64.dll        # x64 driver
  1.0.0\vextmidi32.dll        # x86 driver (32-bit clients; registered in the WOW6432Node view)
```
Versioned folders side by side; a loaded DLL is never overwritten. ACL set explicitly on the directory (Administrators + SYSTEM full; Users read/execute; no write for Users/Authenticated Users), verified after copy. (T-034 rules:)
- Every install folder and file gets a PROTECTED DACL (inheritance off, because ProgramData's default ACEs let Users create files and folders) and the owner Administrators. `verify` is exact: the owner must be Administrators or SYSTEM and the DACL must hold exactly the three ACEs of the installer SDDL. An inherited ACE, a deny ACE or any extra write-capable ACE fails verification, and so does a missing one.
- Before install, an existing install folder or version folder that is not owned by Administrators or SYSTEM is refused with `state_conflict`: a standard user who owns a folder could replace the driver later.
- Hard guard before anything is registered (dry-run too): both Drivers32 values must be absolute and free of whitespace and quote characters (`path_contains_whitespace`, exit 8). The install root must be on a local fixed drive (`unsafe_install_path`, exit 8, checked by `real::production_layout`).
- Not verified by the verifier: the parent `ProgramData` folder, whose default ACEs are not ours to change.
- Migration (T-034): an install made under `%ProgramFiles%\VEXT MIDI` by an earlier build is NOT moved. The recorded `InstallDir` in `HKLM\SOFTWARE\VEXT\MIDI` decides where `uninstall` and `repair` work, so an old-root install is removed from where it lives. A new `install` refuses while an old-root install is registered (`state_conflict`: "run uninstall first, then install again"). The user runs `uninstall` once (the old or the new helper), then `install`. DLLs are signed with VEXT's normal code-signing certificate when one exists (not a kernel certificate); hashes are in the manifest regardless.

### Packaging
Release artifacts carry `vextmidi\vextmidi-setup.exe`, `vextmidi\vextmidi_host.dll`, and `vextmidi\payload\` containing both architecture-specific DLLs plus `MANIFEST.json`. The release and portable builders only ship these files; they never invoke the helper or register the driver. `MANIFEST.json` is UTF-8 without BOM (the build script checks this); the installer also tolerates a leading BOM.

### F4. Registry slot algorithm (`Drivers32`, both views)
WinMM reads `midi`, `midi1`, `midi2`, ... from `HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Drivers32` (64-bit view) and `HKLM\SOFTWARE\WOW6432Node\Microsoft\Windows NT\CurrentVersion\Drivers32` (32-bit view). On this machine: `midi`=wdmaud.drv, `midi1`=wdmaud2.drv, `midi2`=CymaticsPinchMidi.dll in the 64-bit view; only `midi`, `midi1` (plus `midimapper`) in the 32-bit view.
- Install picks the first FREE slot name in each view independently (so `Slot64` and `Slot32` may differ), never reuses or renumbers somebody else's entry (renumbering would shift other drivers' device indices and break apps), records both slots in the manifest, and refuses with a clear message if no slot is free (document the highest slot WinMM honours after the Phase 0 test; assume `midi1`..`midi9` until measured).
- Value = absolute path of the versioned DLL. Whether WinMM accepts an absolute path (vs a bare file name resolved from System32, as Cymatics does) is a Phase 0 test; fallback = a thin loader stub copied to System32 (the installer then also owns that file) that forwards to the protected-directory DLL. Decide by test, not by assumption.
- Uninstall removes ONLY the slots recorded in the manifest, and only if the value still equals the path VEXT wrote (otherwise leave it, report `foreign_entry`). It never "compacts" slots.

### F5. Install transaction (all-or-nothing, resumable)
1. Preflight: elevated? OS build; both DLLs present in payload and hashes match the manifest; target dir free/consistent; WinMM slot found in each view; previous install state read (`status`). `--dry-run` prints the plan and stops.
2. Write a journal file `%ProgramData%\VEXTMIDI\install.journal` (each step + its undo) BEFORE changing anything.
3. Stage files into a new versioned folder, set ACLs, verify hashes from disk.
4. Write registry values (64-bit view then 32-bit view, using `KEY_WOW64_64KEY`/`KEY_WOW64_32KEY` explicitly), write the `HKLM\SOFTWARE\VEXT\MIDI` manifest, then the Uninstall entry last.
5. Verify: re-read both views, confirm values and files; enumerate the port with a short-lived child process using `midiOutGetNumDevs`/`midiInGetDevCaps` (read-only) and report whether `VEXT` is visible now (it will be for new processes).
6. On any failure: replay the journal backwards, leave the machine as before, return a structured error. A crash mid-install is recovered by the next `repair` (journal present => finish or roll back).
- Result JSON includes `restart_apps_required: true` and, via the Windows Restart Manager API (`RmStartSession`/`RmRegisterResources`/`RmGetList`), the running processes that currently have an older VEXT driver DLL loaded.

### F6. Uninstall and orphan handling
- `uninstall`: (a) read manifest + journal; (b) unregister: delete the recorded `Drivers32` values in both views FIRST (new processes stop loading the driver immediately); (c) remove the Uninstall entry and `HKLM\SOFTWARE\VEXT\MIDI`; (d) delete the versioned folders; files still loaded by a running client (e.g. FL Studio) cannot be deleted: list those processes (Restart Manager) in the result ("close FL Studio to finish"), schedule the remaining files and the folder for deletion at next reboot (`MoveFileExW(..., MOVEFILE_DELAY_UNTIL_REBOOT)`), and return `pending_cleanup`; (e) the helper deletes itself last (same mechanism).
- Orphan states handled by `status`/`repair`: registry value present but DLL missing (VEXT deleted manually) => `broken_missing_file` (repair reinstalls from a payload, or `uninstall --force` clears the entry); DLL present, registry gone (Windows reset / third-party cleaner) => `unregistered`; hash mismatch => `tampered` (refuse to keep it registered; offer repair); slot now occupied by someone else => `slot_conflict`.
- The driver DLL itself must never crash or stall a client when VEXT is absent: loading with no host must be cheap and silent.

### F7. Upgrade
New version installs beside the old one, registry value switched per view atomically, manifest updated; old versions are removed when no process has them loaded (Restart Manager), otherwise at next reboot; clients pick the new DLL when they restart. Downgrade refused unless `--force`. A port-table version bump (a new fixed port) is flagged in the consent text.

### F8. Windows servicing and other-user sessions
The registration is machine-wide (HKLM): every user on the PC sees the port after the install; the host IPC objects are per-user-session (section/event names include the session id and the user's SID); a user who is not running VEXT gets "port present, no host". `status` reports whether registration survived the last Windows feature update (re-check at VEXT start; offer `repair` with consent). Windows 10 and 11, x64 host only; 32-bit clients supported through the x86 DLL.

### F9. Test requirements specific to the installer (no real HKLM in automated tests)
Registry and filesystem sit behind traits (`Registry`, `Files`, `ProcessList`) with in-memory fakes; the real implementations are exercised only by `#[ignore]` tests against a scratch hive `HKCU\Software\VEXT\MidiInstallerTest` and a temp directory, never HKLM or Program Files. Required cases: slot selection with gaps/foreign entries/full table in each view independently; install + rollback at EVERY step (fault injection); idempotent re-install; uninstall with a foreign entry; uninstall with a loaded file (fake process list) => pending_cleanup; crash with journal => repair; upgrade with a loaded old DLL; tampered hash; dry-run changes nothing (assert the fakes untouched). The final real-system verification is a human step on a disposable profile.

See `docs/VIRTUAL_MIDI_WORKPACKAGES.md` for the work packages.
