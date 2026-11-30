# Build and release tools

Run commands from the repository root. Helpers are grouped by purpose:

| Folder | Purpose |
|---|---|
| `build/` | Backend/desktop builds, runtime downloads, bundle validation |
| `release/` | Versioning, signing, third-party notices, draft release preparation |
| `branding/` | Logo and icon generation |
| `tests/` | Python and JavaScript checks with disposable fixtures |
| `sandbox/` | Windows Sandbox installer and clean-PC checks |
| `sonarqube/` | Local static analysis (Docker): bring-up, token setup, running a scan |

Keep generated output in the ignored root `build/`, `dist/`, `release/` or `.scratch/`;
the source directories `tools/build/` and `tools/release/` remain tracked.
Tests resolve the repository from their own location and use disposable data.
Run one Python test file per process.

| Tool | What it does | Run alone |
|---|---|---|
| `build/build_release.ps1` | Builds the sidecar, 32-bit host, Tauri installer, portable folder/ZIP, provenance and checksums. Local testing builds record dirty source; publication rejects it. | `.\tools\build\build_release.ps1` |
| `build/build_sidecar.ps1` | Rebuilds the development backend and 32-bit host after backend changes. | `.\tools\build\build_sidecar.ps1` |
| `branding/update_logo.ps1` | Refreshes icons and frontend logos from the maintained exports, using `branding/make_logo_svg.py` when the private master is available. | `.\tools\branding\update_logo.ps1` |
| `build/fetch_redist.ps1` | Downloads what VEXT's installer carries from Microsoft: the Visual C++ runtimes (14.x newest channel x64 and x86 + 2013 / 2012 / 2010 x64) into `desktop\src-tauri\redist\`, and the WebView2 offline installer into `desktop\src-tauri\webview2\` (both git-ignored). Every file must be validly signed by Microsoft or it's deleted and the build stops. Copies `desktop\src-tauri\installer\install-runtimes.ps1` next to the runtimes. | `.\tools\build\fetch_redist.ps1` (`-Refresh` downloads again: do it before each release, the 14.x runtime moves) |
| `build/check_bundle.py` | Fails if the PyInstaller backend (`dist\vext-backend\`, unpacked) carries its own copy of the C++ runtime (`msvcp140.dll`, `vcruntime140*.dll`, …). A private copy shadows Windows' and once crashed every plugin; `vext-backend.spec` strips them. Takes a one-folder bundle (`dist\vext-backend`, `dist\host32`) or a single exe. | `.venv-native\Scripts\python.exe tools\build\check_bundle.py dist\vext-backend` |
| `build/setup_x86_host.ps1` | Unpacks Python's official 32-bit build (NuGet `pythonx86`, signature-checked) into `.python-x86\` and installs `requirements-x86.txt`: the interpreter of the 32-bit plugin host (see `build/build_host32.ps1`). A dev backend uses it as soon as it exists. | `.\tools\build\setup_x86_host.ps1` (`-Refresh` starts over) |
| `build/build_host32.ps1` | Builds the 32-bit plugin host (`vext-host32.spec`, one folder) with that Python, checks it with `build/check_bundle.py`, and copies it to `desktop\src-tauri\host32\` (an installer resource, git-ignored). | `.\tools\build\build_host32.ps1` |
| `sandbox\` | The clean-PC test: installs `release\VEXT-*-setup.exe` in Windows Sandbox (fresh Windows, no runtimes, no internet), checks the runtimes, the app's own runtime check, that a second install has nothing to do, and that Xfer OTT loads. See `sandbox\README.md`. | `.\tools\sandbox\run.ps1` → `tools\sandbox\results\result.json` (PASS / FAIL) |
| `sonarqube\setup.ps1` | First-time (idempotent) bring-up of a local SonarQube Community Edition (Docker Compose: SonarQube + Postgres, named `vext-sonarqube*` so it doesn't collide with other stacks). Resets the default admin password, creates the `vext` project, saves a scanner token to `tools\sonarqube\.env` (git-ignored). | `.\tools\sonarqube\setup.ps1` |
| `sonarqube\run_scan.ps1` | Runs a full scan of the repo with the dockerized `sonar-scanner-cli` (no local Java/scanner install needed), using `sonar-project.properties` at the repo root. | `.\tools\sonarqube\run_scan.ps1` → `http://localhost:9000/dashboard?id=vext` |

The testing series starts at `0.9.0-beta.1`; `release/bump_version.ps1` accepts stable and
alpha/beta/rc versions. Publication still requires clean source and exact-installer Sandbox validation.

`release/check_version.ps1` validates Tauri, npm and Cargo manifests and locks; `-Tag vX.Y.Z` also checks the
release notes. `bump_version.ps1 -Version X.Y.Z` updates them together (`-DryRun` previews).
`release/publish_release.ps1` verifies checksums and clean source provenance, packages the portable ZIP once, and
creates a draft pinned to the build commit. `-ReleaseDir` accepts a downloaded CI artifact; `-SkipGitHub`
prepares locally. It never replaces an existing release. See LOCAL_SETUP.md for the branch/rebase policy,
90-day build artifacts, and testing the exact downloaded installer before publication.

Installer integration:

- `desktop\src-tauri\installer\installer-hooks.nsh` — the setup's post-install step:
  checks WebView2 (registry or files) and the runtimes (registry / DLLs), and runs
  `install-runtimes.ps1` elevated only when something is missing (one permission prompt).
- `desktop\src-tauri\installer\install-runtimes.ps1` — installs / repairs them
  (`-Repair`, `-WebView2 <installer>`, `-DryRun` to see what it would do, `-Log <file>`).
  The app's **Repair** button (`app/runtime_check.py`) runs it too.
- `branding/update_logo.ps1` + `branding/make_logo_svg.py` (in `tools/branding/`) — regenerate the app icons and the
  in-app logo from `sources\`; `build/build_release.ps1` runs it first.

FL-NATIVE and AAX are catalog-only and unavailable for hosting or capture.
The official FL Studio VSTi remains supported through ordinary VST2/VST3 hosting.
The experimental FL Native runtime and FLEX pack cache feature have been removed;
existing user caches, downloaded packs and FL Studio data are preserved.
See [format compatibility](../docs/FL_NATIVE_COMPATIBILITY.md).

`test_signal_stream.py` checks continuous DSP, phase/block continuity, noise spectra,
sample-accurate impulses and device reuse with a simulated output. `test_signal_live.py`
checks the native source coordinator and API without opening an audio device.
`node tools/tests/test_signal_player.js` and `node tools/tests/test_signal_playground.js`
check coalesced parameter updates, cancellation, transport and explicit WAV export.
`node tools/tests/test_playground_transport.js` checks paused and idle page seeks, seek bounds,
comparison alignment and plugin clock ownership without a browser or audio device.
`test_fl_database.py` checks Installed-only organization, binary-field thumbnail
matching, ambiguity, Vendor/Category moves, image backups and stale preview rejection.
`test_catalog_locations.py` checks internal/external moves, artwork recovery and the
automatic AAX filter. `test_no_fl_bridge.py` checks removal of DAW connection routes
and MIDI port reservation. Their fixtures never load a plugin or open an audio device.


### Metadata workflow checks

Run `node tools/tests/test_metadata_ui.mjs` for the real-page Metadata checks.
It starts the production routes with disposable catalog data and fake AI/capture
workers, drives headless Chromium over CDP, and writes screenshots under
`.scratch/metadata-ui`. It does not open installed plugins or use an AI service.
Set `VEXT_TEST_CHROME` to a headless Chromium executable if the default local
Playwright installation is elsewhere. The fixture uses `.venv-native` for Python.

Run each Metadata Python test file in its own process because they set different
`VEXT_ROOT` folders: `test_metadata_sections.py`, `test_metadata_jobs.py`,
`test_ai_batches.py`, `test_rescan.py`, `test_picture_writes.py` and
`test_fl_database.py` use pytest. `test_capture_job.py` is a standalone script.
