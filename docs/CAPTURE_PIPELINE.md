# Background plugin capture

Capture editors live in isolated worker processes, not the backend or the
desktop webview. They do not open audio streams or MIDI ports. Editors are
DWM-cloaked while they paint. If an editor stays blank, the existing fallback
allows it to draw at the bottom of the window stack.

Capture windows receive `WS_EX_TOOLWINDOW` and `WS_EX_NOACTIVATE`, with
`WS_EX_APPWINDOW` removed before they are shown. The capture hook also refuses
activation requests. These rules remain in force during the drawing fallback.
Worker processes use VEXT's application identity instead of Python's default.
Interactive Playground ownership and reveal behavior stay separate.

## Parallelism

`app/capture_capacity.py` chooses a limit for each job from:

- Half the logical CPU count, with a hard maximum of eight lanes.
- Available physical RAM, leaving 1 GB for VEXT, spare workers and other work.
- At least the configured per-plugin memory limit as the budget for each lane.

The job pauses new starts while another capture is running and available RAM
falls below the reserve. One vendor is captured at a time to avoid concurrent
license-service initialization. Snapshots and Waves layout sharing still avoid
editor opens. FL-NATIVE and AAX entries are catalog-only and cannot be captured;
the official FL Studio VSTi uses ordinary VST2/VST3 capture.
The selected capacity is saved in job options; timing logs include the actual
lane limit and the number of WaveShell reuses.

## Waves

The first VST3 WaveShell capture creates a job-owned capture server. It loads
the DLL, calls its initialization entry point, obtains the factory and reads
class information once. Subsequent requests select the exact requested class
and create its component/controller directly. They skip Pedalboard's per-open
shell scan and all audio setup. The editor is embedded in VEXT's native worker
window and captured by the same drawing/stability checks as other editors.

One anchor instance keeps Waves' shared engine alive while later instances are
closed. Connection-point references are released after each editor. At most
two shell versions are retained; all servers close at job completion or Stop.
A crash, memory failure, timeout or failed capture retires the server. A later
request starts a clean process. Controller incompatibilities can fall back to
the established full-host capture path. VST2 WaveShells keep that existing path.

Loading is lazy at the first Waves capture, so app startup does not wait for
WaveShell initialization or licensing. It is reused for the rest of the batch.

## Local measurements (2026-11-17)

Measured on an i7-8700 (6 cores, 12 logical CPUs), 16 GB RAM. Installed plugins
were read from the catalog, but all results, temporary pictures, host status
and caches were written to an isolated scratch root. No library pictures were
replaced and no audio device was opened.

| Capture | Previous path | Retained factory |
| --- | ---: | ---: |
| C1 comp Stereo, including first shell initialization | 35.41 s | 10.18 s |
| L1 limiter Stereo | 22.68 s | 2.33 s |
| Renaissance Axx Stereo | 22.89 s | 2.47 s |

For the last two, plugin loading alone fell to 0.05–0.16 s; most remaining time
was the editor's drawing/stability wait. These are sample timings, not a
guarantee for every plugin or licensing configuration.

Six effects from six vendors completed in 12.29 s with two workers and 9.13 s
with six. All six succeeded, and the process-window monitor found no eligible
taskbar windows. Free RAM became tight in this test, so the production budget
uses the full configured worker memory limit rather than forcing six lanes.

Checks: `test_capture_optimizations.py`, `test_capture_job.py`,
and `test_picture_capture.py`. The first includes
a real Windows window test for taskbar styles, cloak fallback and focus, with
synthetic windows and no installed plugins.
