"""Backend side of plugin preview: starts the host worker process for the open
plugin (app/host_worker.py), tracks its state, and stores editor screenshots.

Only one plugin is open at a time: opening one closes the others.

Formats: VST3, VST2 and CLAP (VEXT's own ctypes hosts in
app/hosting/), and Waves bundles (through their WaveShell VST3/VST2, see
app/hosting/waves.py). FL-native binaries require FL Studio and cannot open here.

Which plugins can open: host_issue() gives the reason a catalog row can't
(static rules + what the last attempt found); every failed load is recorded
(cache/hosting/host-status.json, keyed by path and file time) and every
successful one clears it. check_start() probes many plugins headlessly in the
background (the worker's --probe mode) to fill that record in advance.

Commands go to the worker with an id; the worker acks each one once applied
(or refused, with the reason), so every call here returns the state *after*
the command took effect. Between acks the worker's events keep the state
current (position every 0.25 s while a file plays, live stats while the
browser's audio plays).

Sources: a local file (play) or the in-app browser (set_source 'browser'). The
browser's audio reaches the worker through app/browser_audio.py, which asks
browser_target() where to send it and is told through add_listener() whenever
that may have changed. The Playground's Audio tab plays its decoded file with
its edits (envelope), a loop, and records what comes out of the plugin
(record(); app/playground_audio.py owns the file and gets the worker's
'record' news through configure(record_tap=...)).

Audio settings and MIDI (AGENTS.md "Audio settings and MIDI"): the web app
gives the settings through configure(); right after loading, a session opens
the MIDI inputs and starts an instrument's sound (unless it crashed the last
time it played: sound_crash()). apply_audio_settings / apply_midi_settings
push a change to what plays now; send_midi / panic / set_sound / test_tone.
"""

import atexit
import ctypes
import datetime
import hashlib
import io
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from ctypes import wintypes
from pathlib import Path

from app import analysis_tap, capture_capacity, host_worker, logbuf
from app.config import IMAGES_DIR, PROJECT_ROOT
from app.hosting import deps, tempo_hint, waves

HOST_WORKER_MODULE = "app.host_worker"
CANNOT_OPEN_PREFIX = "Can't open this plugin: "
GRAPH_WORKER_UNAVAILABLE = 'graph plugin worker is unavailable'


HOSTABLE_FORMATS = {"VST3", "VST2", "CLAP", "WAVES"}
CAPTURE_TARGETS = ("picture", "file", "clipboard")
HOSTING_DIR = PROJECT_ROOT / "cache" / "hosting"  # shell-names.json (worker), host-status.json
STATUS_FILE = HOSTING_DIR / "host-status.json"
# A plugin still loading after this long (and not showing a dialog) is given up on.
# Slowest seen here: Vienna Synchron Player ~95 s, Kontakt 7/8 > 60 s on a first load.
LOAD_TIMEOUT_S = 180
CHECK_TIMEOUT_S = 150
CHECK_JOBS = 2

# host_issue() codes. The first group is found without loading the plugin.
ISSUE_CODES = {
    "format": "can't be hosted outside its app",
    "bitness": "32-bit",
    "missing": "file gone",
    "flagged": "flagged in the catalog",
    "quarantined": "quarantined",
    "no_shell": "Waves shell missing",
    "not_licensed": "not licensed",
    "no_output": "no audio output",
    "bus_layout": "unsupported channel layout",
    "no_editor": "no editor window",
    "damaged": "damaged installation",
    # what a load attempt found (retrying may help after fixing the cause)
    "missing_dll": "a DLL is missing",
    "refused": "refused to start",
    "timeout": "took too long to load",
    "crashed": "crashed while loading",
    "process_failed": "failed to process audio",
    "memory": "needs more memory than the limit",
    "failed": "failed to load",
}
# Issues "Try again" may get past (host_issue's `retry`): the attempt codes, and
# a Waves plugin licensed since its shell was last listed (host_open lists it again).
RETRY_CODES = {"missing_dll", "refused", "timeout", "crashed", "process_failed", "failed", "not_licensed", "memory",
               "no_output", "bus_layout"}
NO_OUTPUT_NOTE = "This plugin has no audio output: you hear the input unchanged."
BITNESS_REASON = ("it is a 32-bit plugin and this copy of VEXT has no 32-bit host "
                  "(reinstall VEXT; in a dev checkout, run tools\\build\\setup_x86_host.ps1)")

_CLOSED = {
    "editor_only": False,
    "state": "closed", "is_instrument": False, "playing": False, "paused": False,
    "bypass": False, "position_s": 0.0, "duration_s": None, "source": None,
    # 'browser' | 'file' | None: what the plugin is listening to.
    "source_kind": None,
    "signal": None,  # continuously generated input and its live measurements
    # File playback: dry = played without the plugin (the Audio tab's recording);
    # loop = [start_s, end_s] while a selection loops; recording = the Audio tab's
    # recording is armed (what comes out of the plugin is written while the file plays).
    "dry": False, "loop": None, "recording": False,
    # The file plays, but the Plugin buffer is refilling (a start, a seek, a new loop): nothing is heard yet,
    # so the position stands still (host_worker Player.buffering).
    "buffering": False,
    # Space presses in the editor (the worker takes them from the plugin: Play / Stop is the
    # page's), counted per session; the page acts on each new one.
    "space_seq": 0,
    # The Audio tab's recording plays along with the file, both into the plugin.
    "mix": False,
    # While the browser's audio plays: {rate, out_rate, block, frames_in, frames_out,
    # underruns, dropped, buffer_ms, latency_ms, peak_in, peak_out, connected}.
    "live": None,
    # The editor window (physical pixels, client area), once it exists.
    "editor_hwnd": None, "editor_width": None, "editor_height": None,
    "message": "", "error": None,
    # How it's hosted, once loaded: 'VST3' | 'VST2' | 'CLAP' (a Waves bundle is
    # 'VST3' through its WaveShell), the plugin picked inside a multi-plugin
    # file or shell (e.g. "C1 comp Stereo"), and how long loading took.
    "format": None, "plugin_name": None, "load_s": None,
    # While loading: the plugin opened a window (license / registration dialog)
    # that the user has to answer; `message` quotes its title.
    "dialog": False,
    # Why it couldn't be opened ({code, reason}, see ISSUE_CODES), else None.
    "host_issue": None,
    # MIDI reaches it (instruments, and effects with a note input), or leaves it (MIDI out).
    "accepts_midi": False,
    "midi_out_capable": False,
    # The output stream that plays now (any source): {driver, device, device_name,
    # hostapi, rate, block, safe, buffer, target_ms, buffer_ms, latency_ms, xruns, peak_out,
    # ahead_ms, starves, load_pct, render_peak_ms}. The last five come from the Plugin buffer
    # (host_worker._RenderQueue): ms queued ahead of the device, its target, starves so far,
    # the plugin's load (% of real time), and its slowest render. Else None.
    "audio": None,
    # MIDI: {inputs: {open, failed: [{id, error}], available}, count, last, held}.
    "midi": None,
    # An instrument whose sound is off (it crashed the last time VEXT played it):
    # the reason; start_instrument() turns it on. None otherwise.
    "sound_off": None,
    # The editor is still off the screen, waiting for the desktop shell's frame
    # to place and reveal it (opened with framed=True; see host_worker._Hold).
    "editor_hidden": False,
    # The worker's memory: {limit_gb, peak_mb} (peak: most committed so far).
    "memory": None,
    # It has no audio output (an analyzer): it's fed the audio and the input is heard
    # (no_output_note says so). Bypass then stops feeding it.
    "no_output": False, "no_output_note": None,
    # The frame's IN / OUT knobs and Auto-Balance: {in_db, out_db, auto_balance, balance_db
    # (what Auto-Balance applies now), reduction_db (its limiter)}; kept per plugin (gains.json).
    "gain": None,
    # The host tempo (BPM) the plugin is given (kept per plugin: _tempo_memory), and whether the plugin says it
    # follows it: {level: declared | likely | unknown, reason} (tempo_hint.py).
    "tempo_bpm": tempo_hint.DEFAULT_BPM, "tempo_hint": dict(tempo_hint.UNKNOWN),
}
# The host tempo chosen per plugin id, kept while the plugin is closed (applied again when it opens).
_tempo_memory: dict[int, float] = {}
# source_kind is also 'instrument' while an instrument renders (playable from MIDI).

# What a session's state becomes once its worker is gone (closed or crashed;
# a crash also sets "error"). Nothing plays, and the editor window is gone.
_ENDED = {
    "editor_only": False,
    "state": "closed", "playing": False, "paused": False, "source_kind": None, "live": None, "message": "",
    "editor_hwnd": None, "editor_width": None, "editor_height": None, "audio": None, "recording": False,
}

# Events after which the browser routing may have changed.
_ROUTING_EVENTS = {"loaded", "live_started", "live_stopped", "instrument_started", "instrument_stopped",
                   "stopped", "playing", "closed"}
# Events that carry the output stream, MIDI or instrument state (_Session._audio_event).
_AUDIO_EVENTS = {"loaded", "playing", "live_started", "instrument_started", "position", "live",
                 "instrument", "stopped", "paused", "resumed", "live_stopped", "instrument_stopped", "midi", "midi_inputs"}
_AUDIO_EVENTS.update(('signal_started', 'signal', 'signal_stopped'))
_ROUTING_EVENTS.update(('signal_started', 'signal_stopped'))
SOUND_CRASHES_FILE = HOSTING_DIR / "sound-crashes.json"
TAP_DIR = PROJECT_ROOT / "cache" / "analysis"  # the workers' analysis rings, tap-<pid>.bin (app/analysis_tap.py)
SOUND_PROVEN_S = 5  # an instrument that played this long no longer counts as crashing

# Where the sessions read the audio and MIDI settings (set by the web app,
# which owns the database): () -> {driver, device, samplerate, blocksize, safe}
# and () -> {inputs: "*" | [ids], channel: 0..16}.
_providers: dict = {"audio": None, "midi": None, "memory": None, "midi_release": None, "midi_tap": None,
                    "record_tap": None, "auto_balance": None}


def configure(audio=None, midi=None, memory=None, midi_release=None, midi_tap=None, record_tap=None,
              auto_balance=None) -> None:
    """`memory`: () -> the Plugin memory limit in GB (one of MEMORY_LIMITS_GB).
    `midi_release`: () -> None, called before a worker opens the MIDI inputs (the
    toolbar's monitor lets go of them); `midi_tap`: (recent) -> None, gets the
    messages a worker received ([[t, device, [bytes]], ...]; app/midi_monitor.py).
    `record_tap`: (news) -> None, the Audio tab's recording: {on, path, rate, frames,
    created, dirty} from the worker's 'record' events, {dirty} while it records,
    {on: False, ended: True} when the worker is gone (app/playground_audio.py).
    `auto_balance`: () -> bool, Configuration's Auto Level Compensation (Auto-Balance on at every open)."""
    if auto_balance is not None:
        _providers["auto_balance"] = auto_balance
    if record_tap is not None:
        _providers["record_tap"] = record_tap
    if midi_release is not None:
        _providers["midi_release"] = midi_release
    if midi_tap is not None:
        _providers["midi_tap"] = midi_tap
    if audio is not None:
        _providers["audio"] = audio
    if midi is not None:
        _providers["midi"] = midi
    if memory is not None:
        _providers["memory"] = memory


def _audio_settings() -> dict:
    if _providers["audio"]:
        return _providers["audio"]()
    return {"driver": "wasapi", "device": "", "samplerate": 48000, "blocksize": 512, "safe": False, "buffer": "auto",
            "priority": "high"}


def _auto_balance_on() -> bool:
    try:
        return bool(_providers["auto_balance"] and _providers["auto_balance"]())
    except Exception:  # noqa: BLE001 - a settings read must never stop a plugin from opening
        return False


def _midi_settings() -> dict:
    if _providers["midi"]:
        return _providers["midi"]()
    return {"inputs": "", "channel": 0, "block_pitchbend": False, "output": ""}


class HostError(Exception):
    pass


def image_path(host_path: str) -> str:
    """Keyed by the plugin's path (not its row id) so it survives rescans."""
    key = hashlib.sha1(host_path.lower().encode("utf-8"), usedforsecurity=False).hexdigest()[:16]
    return str(IMAGES_DIR / f"{key}.png")


# ---------- change listeners (browser audio routing) ----------

_listeners: list = []


def add_listener(fn) -> None:
    """`fn()` is called (from any thread) whenever routing may have changed."""
    _listeners.append(fn)


def _changed() -> None:
    for fn in _listeners:
        try:
            fn()
        except Exception:  # noqa: BLE001 - a listener must never break the host
            pass


_REPO_ROOT = Path(__file__).resolve().parent.parent


def x86_worker() -> list[str] | None:
    """How to start the 32-bit worker, which hosts 32-bit plugins: the same
    host_worker run by a 32-bit Python (no FFmpeg: VST2 only; see
    AGENTS.md "32-bit plugins"). Installed: host32\\vext-host32.exe next to the
    backend (build_host32.ps1); dev: the repo's .python-x86 (tools/build/setup_x86_host.ps1).
    VEXT_HOST32 overrides either. None when this copy of VEXT has none."""
    override = os.environ.get("VEXT_HOST32")
    if override:
        if override.lower().endswith("python.exe"):
            return [override, "-m", HOST_WORKER_MODULE]
        return [override, "--host-worker"]
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).parent / "host32" / "vext-host32.exe"
        return [str(exe), "--host-worker"] if exe.is_file() else None
    py = _REPO_ROOT / ".python-x86" / "python.exe"
    return [str(py), "-m", HOST_WORKER_MODULE] if py.is_file() else None


def worker_arch(path: str) -> str:
    """'x86' when `path` is a 32-bit plugin binary (it needs the 32-bit worker), else 'x64'."""
    if path in ("--standby", "--capture-server", "--signal", "--browser-direct") or os.path.isdir(path):
        return "x64"  # bundles: a 32-bit-only VST3 bundle isn't hosted (host_issue)
    return "x86" if deps.architecture(path) == "x86" else "x64"


def worker_command(path: str, args: list[str]) -> list[str]:
    """How to start the host worker: the frozen sidecar runs itself with
    --host-worker (sidecar_main.py); a dev backend runs the module. A 32-bit
    plugin gets the 32-bit worker (x86_worker)."""
    if worker_arch(path) == "x86":
        base = x86_worker()
        if base is None:
            raise HostError(BITNESS_REASON)
        return [*base, path, *args]
    if getattr(sys, "frozen", False):
        return [sys.executable, "--host-worker", path, *args]
    return [sys.executable, "-m", HOST_WORKER_MODULE, path, *args]


def _worker_env() -> dict[str, str]:
    env = os.environ.copy()
    port = str(_midi_settings().get("output") or "").strip()
    if port:
        env["VEXT_MIDI_OUTPUT"] = port
    else:
        env.pop("VEXT_MIDI_OUTPUT", None)
    return env


def _spawn_worker(path: str, args: list[str], stdin=subprocess.PIPE,
                  limit_gb: int | None = None) -> tuple[subprocess.Popen, "_Job | None"]:
    """Starts a worker (no console window) inside a job object that holds the
    memory limit (`limit_gb` instead of the Configuration one). Returns (process, job)."""
    command = worker_command(path, args)
    # A dev 32-bit worker runs `-m app.host_worker` from another interpreter: from the repo.
    cwd = str(_REPO_ROOT) if "-m" in command[1:3] else None
    proc = subprocess.Popen(
        command, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=_worker_env(),
        text=True, encoding="utf-8", errors="replace", bufsize=1, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    # stderr is drained here, not by callers, so no call site can forget it and
    # deadlock the worker on a full pipe. It goes to the Log and to a per-worker
    # tail that a failure report quotes (_failure_report).
    tag = "standby" if path == "--standby" else os.path.basename(path)
    threading.Thread(target=_drain_stderr, args=(proc, tag), daemon=True).start()
    return proc, _Job.attach(proc, limit_gb)


STDERR_TAIL_LINES = 25
_stderr_tails: dict[int, deque] = {}  # worker pid -> its last stderr lines

# Worker diagnostics that outlive the session (the in-memory tails above do not): only the
# [vst3] / [editor] / [waves] lines, with a timestamp and the plugin's file name, capped in size.
WORKER_LOG_PATH = PROJECT_ROOT / "logs" / "worker-stderr.log"
WORKER_LOG_CAP = 512 * 1024
WORKER_LOG_PREFIXES = ("[vst3]", "[editor]", "[waves]")
_worker_log_lock = threading.Lock()


def append_worker_log(tag: str, line: str, path: Path = WORKER_LOG_PATH, cap: int = WORKER_LOG_CAP) -> None:
    """Best-effort append of one worker stderr line to the rotating log. When the file passes `cap`,
    its oldest half is dropped (cut at a line boundary). Never raises."""
    try:
        if not line.startswith(WORKER_LOG_PREFIXES):
            return
        stamp = datetime.datetime.now().isoformat(timespec="seconds")
        with _worker_log_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8", errors="replace") as f:
                f.write(f"{stamp} [{tag}] {line}\n")
            if path.stat().st_size > cap:
                data = path.read_bytes()
                cut = data.find(b"\n", len(data) // 2)
                path.write_bytes(data[cut + 1:] if cut >= 0 else data[len(data) // 2:])
    except Exception:  # noqa: BLE001  diagnostics must never break a worker
        pass


def _drain_stderr(proc: subprocess.Popen, tag: str) -> None:
    tail = _stderr_tails.setdefault(proc.pid, deque(maxlen=STDERR_TAIL_LINES))
    while len(_stderr_tails) > 64:  # spares that never became a session
        _stderr_tails.pop(next(iter(_stderr_tails)))
    try:
        for line in proc.stderr:
            line = line.rstrip()
            if line:
                tail.append(line)
                append_worker_log(tag, line)
                logbuf.add(f"worker:{tag}", line, "warning")
    except Exception:  # noqa: BLE001  # Best-effort logging must not crash the worker.
        pass


# ---------- failure reports (the Log's detail for a plugin that failed) ----------

# Windows NTSTATUS codes a crashed worker exits with, in plain words.
_EXIT_CODES = {
    0xC0000005: "access violation: native code read or wrote memory it doesn't own",
    0xC0000409: "fail-fast / stack buffer overrun: native code detected corrupted state and stopped itself",
    0xC0000374: "heap corruption: native code damaged its own memory",
    0xC00000FD: "stack overflow: runaway recursion in native code",
    0xC0000135: "a DLL the plugin needs was not found",
    0xC0000139: "a function the plugin needs is missing from one of its DLLs (wrong DLL version)",
    0xC0000142: "a DLL failed to initialize",
    0xC000001D: "illegal instruction: the plugin needs a CPU feature this machine lacks",
    0xC0000094: "integer division by zero in native code",
    0xC0000417: "invalid parameter passed to the C runtime",
    0xC0000420: "assertion failure in native code",
    0xE06D7363: "unhandled C++ exception in the plugin",
    0x80000003: "breakpoint hit (a debug build or an assertion)",
    0xC000013A: "terminated (Ctrl+C or the console closed)",
    1: "stopped by its own error handling (see the worker output below)",
}


def describe_exit(code: int | None) -> str:
    """'0xc0000005 (access violation: ...)' or '' for a clean exit."""
    if not code:
        return ""
    unsigned = code & 0xFFFFFFFF
    text = f"{unsigned:#010x}" if unsigned > 255 else str(unsigned)
    meaning = _EXIT_CODES.get(unsigned)
    return f"{text} ({meaning})" if meaning else text


def _arg(args: list[str], name: str) -> str | None:
    try:
        return args[args.index(name) + 1]
    except (ValueError, IndexError):
        return None


def windows_crash_report(pid: int, attempts: int = 8) -> dict | None:
    """The Application Error event (id 1000) Windows records for a crashed
    process: which module faulted, where. Written by WER a moment after the
    crash, so it retries for a few seconds. None if there isn't one (not a
    native crash, or error reporting is off)."""
    import xml.etree.ElementTree as ET

    query = "*[System[Provider[@Name='Application Error'] and (EventID=1000)]]"
    ns = {"e": "http://schemas.microsoft.com/win/2004/08/events/event"}
    for _ in range(attempts):
        try:
            out = subprocess.run(["wevtutil", "qe", "Application", f"/q:{query}", "/c:15", "/rd:true", "/f:xml"],
                                 capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                                 creationflags=subprocess.CREATE_NO_WINDOW).stdout
            for event in ET.fromstring(f"<r>{out}</r>").findall("e:Event", ns):
                data = [d.text or "" for d in event.findall("e:EventData/e:Data", ns)]
                # Fields: app, app version, app time, module, module version, module time,
                # exception code, offset, pid (hex), start time, app path, module path, report id.
                if len(data) >= 13 and data[8] and int(data[8], 16) == pid:
                    return {"module": data[3], "module_version": data[4], "exception": data[6],
                            "offset": data[7], "module_path": data[11], "report_id": data[12]}
        except (OSError, subprocess.SubprocessError, ET.ParseError, ValueError):
            pass
        time.sleep(1)
    return None


def _crash_hint(report: dict, plugin_path: str) -> str:
    module_path = report.get("module_path", "").lower()
    if module_path.startswith(plugin_path.lower()):
        return ("The crash is inside the plugin's own code: VEXT can't fix that. A plugin update, or "
                "reinstalling it, is the usual remedy.")
    if "_mei" in module_path or "\\python" in module_path:
        return ("The crash is in a runtime library bundled with VEXT itself, not in the plugin: likely a VEXT "
                "packaging problem (see vext-backend.spec).")
    if "\\windows\\" in module_path:
        return "The crash is in a Windows system library, usually a symptom of the plugin passing it bad data."
    return "The crash is in a library the plugin loaded (often one of its own dependencies)."


# ---------- memory limit (one job object per worker) ----------
# Configuration's "Plugin memory limit" (plugin_memory_limit_gb, default 1 GB, up
# to 16): the most memory one worker (its plugin) may commit. A Windows job
# object enforces it: past it, the plugin's allocations fail (it usually
# crashes or refuses to load), and the job reports the limit was hit, so the
# open fails with "needed more than N GB" instead of a generic crash. The jobs
# also end their workers if the backend dies (KILL_ON_JOB_CLOSE): no orphans.

MEMORY_LIMITS_GB = (1, 2, 4, 8, 12, 16)
DEFAULT_MEMORY_LIMIT_GB = 1

_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x100
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JobObjectAssociateCompletionPortInformation, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 7, 9
_JOB_OBJECT_MSG_PROCESS_MEMORY_LIMIT = 9


class _IoCounters(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ("r_ops", "w_ops", "o_ops", "r_bytes", "w_bytes", "o_bytes")]


class _JobObjectBasicLimitInformation(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _JobObjectExtendedLimitInformation(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _JobObjectBasicLimitInformation), ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _JobObjectAssociateCompletionPort(ctypes.Structure):
    _fields_ = [("CompletionKey", ctypes.c_void_p), ("CompletionPort", wintypes.HANDLE)]


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
_k32.CreateJobObjectW.restype = wintypes.HANDLE
_k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
_k32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                           ctypes.POINTER(wintypes.DWORD)]
_k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_k32.CreateIoCompletionPort.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.c_size_t, wintypes.DWORD]
_k32.CreateIoCompletionPort.restype = wintypes.HANDLE
_k32.GetQueuedCompletionStatus.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
                                           ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_void_p),
                                           wintypes.DWORD]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]


def memory_limit_gb() -> int:
    gb = _providers.get("memory")() if _providers.get("memory") else DEFAULT_MEMORY_LIMIT_GB
    return gb if gb in MEMORY_LIMITS_GB else DEFAULT_MEMORY_LIMIT_GB


class _Job:
    """The job object around one worker process."""

    _port = None
    _port_lock = threading.Lock()
    _by_key: dict = {}  # completion key -> _Job
    _keys = itertools.count(1)

    def __init__(self, handle):
        self.handle = handle
        self.key = next(_Job._keys)
        self.limit_gb: int | None = None
        self.hit = False  # the worker's memory limit was hit
        _Job._by_key[self.key] = self

    @classmethod
    def attach(cls, proc: subprocess.Popen, limit_gb: int | None = None) -> "_Job | None":
        """A job for `proc` with the current memory limit (or `limit_gb`); None if Windows
        refused (the worker then runs without one)."""
        handle = _k32.CreateJobObjectW(None, None)
        if not handle:
            return None
        job = cls(handle)
        try:
            job.set_limit(limit_gb or memory_limit_gb())
            port = cls._completion_port()
            if port:
                assoc = _JobObjectAssociateCompletionPort(CompletionKey=job.key, CompletionPort=port)
                _k32.SetInformationJobObject(handle, _JobObjectAssociateCompletionPortInformation,
                                             ctypes.byref(assoc), ctypes.sizeof(assoc))
            if not _k32.AssignProcessToJobObject(handle, wintypes.HANDLE(int(proc._handle))):
                raise OSError(ctypes.get_last_error())
        except (OSError, AttributeError, ValueError, ctypes.ArgumentError):
            job.close()
            return None
        return job

    def set_limit(self, gb: int) -> None:
        info = _JobObjectExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_PROCESS_MEMORY | _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        info.ProcessMemoryLimit = int(gb) * 1024 ** 3
        if _k32.SetInformationJobObject(self.handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info),
                                        ctypes.sizeof(info)):
            self.limit_gb = int(gb)

    def peak_mb(self) -> int | None:
        """The most memory a process of the job has committed so far."""
        info = _JobObjectExtendedLimitInformation()
        if not self.handle or not _k32.QueryInformationJobObject(self.handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                                                ctypes.byref(info), ctypes.sizeof(info), None):
            return None
        return round(info.PeakProcessMemoryUsed / 1024 ** 2)

    def close(self) -> None:
        """Only once the worker is gone (KILL_ON_JOB_CLOSE ends it otherwise)."""
        _Job._by_key.pop(self.key, None)
        handle, self.handle = self.handle, None
        if handle:
            _k32.CloseHandle(handle)

    @classmethod
    def _completion_port(cls):
        with cls._port_lock:
            if cls._port is None:
                port = _k32.CreateIoCompletionPort(wintypes.HANDLE(-1), None, 0, 1)
                cls._port = port or 0
                if port:
                    threading.Thread(target=cls._listen, args=(port,), daemon=True).start()
            return cls._port

    @classmethod
    def _listen(cls, port) -> None:
        """Job notifications: only "a process hit its memory limit" matters."""
        message, key, overlapped = wintypes.DWORD(), ctypes.c_size_t(), ctypes.c_void_p()
        while True:
            if not _k32.GetQueuedCompletionStatus(port, ctypes.byref(message), ctypes.byref(key),
                                                  ctypes.byref(overlapped), 0xFFFFFFFF):
                continue
            job = cls._by_key.get(key.value)
            if job is not None and message.value == _JOB_OBJECT_MSG_PROCESS_MEMORY_LIMIT:
                job.hit = True


def memory_reason(job: "_Job | None") -> str | None:
    """The sentence for a worker that died after hitting its memory limit."""
    if job is None or not job.hit:
        return None
    return (f"it needed more than {job.limit_gb or memory_limit_gb()} GB of memory; raise Plugin memory limit "
            "in Configuration › Performance")


# ---------- the warm standby worker ----------
# Starting a worker means starting a process and importing numpy and
# VEXT's hosts (~0.3 s packaged). One worker is kept started and waiting
# (host_worker --standby); opening a plugin hands it the plugin instead. Each
# plugin still gets a process of its own: the standby is used once, and a new
# one starts a little later. It is let go after STANDBY_IDLE_S unused.

STANDBY_IDLE_S = 600
STANDBY_RESPAWN_DELAY_S = 3.0
_standby_lock = threading.Lock()
_standby: dict = {"proc": None, "job": None, "at": 0.0}


def _standby_enabled() -> bool:
    return os.environ.get("VEXT_NO_STANDBY") != "1"


def ensure_standby(delay: float = 0.0) -> None:
    """Makes sure a standby worker is starting or waiting (in the background)."""
    if not _standby_enabled():
        return

    def start():
        if delay:
            time.sleep(delay)
        with _standby_lock:
            proc = _standby["proc"]
            if proc is not None and proc.poll() is None:
                _standby["at"] = time.monotonic()
                return
            try:
                proc, job = _spawn_worker("--standby", [])
            except OSError:
                return
            _standby.update(proc=proc, job=job, at=time.monotonic())
        threading.Thread(target=_expire_standby, args=(proc,), daemon=True).start()

    threading.Thread(target=start, daemon=True).start()


def _expire_standby(proc: subprocess.Popen) -> None:
    while proc.poll() is None:
        time.sleep(15)
        with _standby_lock:
            if _standby["proc"] is not proc:
                return  # taken (it's a plugin's worker now)
            if time.monotonic() - _standby["at"] < STANDBY_IDLE_S:
                continue
            _standby.update(proc=None, job=None)
        _stop_spare(proc)
        return
    with _standby_lock:
        if _standby["proc"] is proc:
            job = _standby["job"]
            _standby.update(proc=None, job=None)
            if job:
                job.close()


def _stop_spare(proc: subprocess.Popen, job: "_Job | None" = None) -> None:
    try:
        proc.stdin.write('{"cmd":"quit"}\n')
        proc.stdin.flush()
        proc.wait(timeout=5)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        kill_tree(proc)
    if job:
        job.close()


def _take_standby() -> tuple[subprocess.Popen, "_Job | None"] | None:
    """The waiting standby worker, now the caller's (with the current memory limit)."""
    with _standby_lock:
        proc, job = _standby["proc"], _standby["job"]
        _standby.update(proc=None, job=None)
    if proc is None or proc.poll() is not None:
        if job:
            job.close()
        return None
    if job is not None and job.limit_gb != memory_limit_gb():
        job.set_limit(memory_limit_gb())
    return proc, job


def stop_standby() -> None:
    with _standby_lock:
        proc, job = _standby["proc"], _standby["job"]
        _standby.update(proc=None, job=None)
    if proc is not None:
        _stop_spare(proc, job)


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]


def _descendants(pid: int) -> list[int]:
    """PIDs started by `pid`, children before grandchildren."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return []
    children: dict[int, list[int]] = {}
    try:
        entry = _PROCESSENTRY32W(dwSize=ctypes.sizeof(_PROCESSENTRY32W))
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            children.setdefault(entry.th32ParentProcessID, []).append(entry.th32ProcessID)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    out, queue = [], [pid]
    while queue:
        for child in children.get(queue.pop(0), []):
            if child not in out and child != pid:
                out.append(child)
                queue.append(child)
    return out


def _terminate(pid: int) -> None:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
    if handle:
        k32.TerminateProcess(handle, 1)
        k32.CloseHandle(handle)


def kill_tree(proc: subprocess.Popen, immediate: bool = False) -> None:
    """Ends a worker and anything it started (helpers a plugin spawned). By PID:
    only ours. The worker's descendants go first. Packaged, a worker is a
    single process that reuses the backend's _MEI* folder (PyInstaller 6:
    started from the frozen backend, it inherits _PYI_APPLICATION_HOME_DIR and
    unpacks nothing; measured 2026-10-15); in development the process started is
    the venv's launcher, whose child is the real interpreter."""
    if proc.poll() is not None:
        return
    for pid in reversed(_descendants(proc.pid)):  # grandchildren first
        _terminate(pid)
    if immediate:
        _terminate(proc.pid)
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=10,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            pass
        if proc.poll() is None:
            proc.kill()


class _Session:
    def __init__(self, host_path: str, launch: tuple[str, list[str]]):
        self.state = {**_CLOSED, "state": "starting", "message": "Loading the plugin…"}
        self.started_at = time.monotonic()
        self.timings: dict = {}  # seconds since the open: loaded, editor (AGENTS.md "Opening speed")
        self.lock = threading.Lock()
        self.closing = False
        self.host_path = host_path
        self.live_port: int | None = None  # the worker's live input socket (internal)
        self.live_key: str | None = None
        self._acks: dict[int, dict] = {}  # command id -> {"done": Event, "error": str|None}
        self._ids = itertools.count(1)
        self._position_at: float | None = None  # when position_s was last reported
        self._now_playing = ""
        self._loaded = False
        self._issue: dict | None = None  # the worker's reason for not loading
        self._started = time.monotonic()
        self._write_lock = threading.Lock()
        self._sound_since: float | None = None  # when the instrument's sound started (while it runs)
        self._sound_proven = False  # it has played long enough to clear a recorded crash
        self.tap_path: str | None = None  # the worker's analysis ring file, once it was asked to make it
        self.label: str | None = None  # the catalog's name of the plugin (set by open_plugin)
        self.launch_args = launch[1]  # for the failure report
        self.graph = "--graph" in self.launch_args
        self._logged_errors: set[str] = set()
        # The standby is a 64-bit worker: a 32-bit plugin always starts its own.
        spare = _take_standby() if worker_arch(launch[0]) == "x64" else None
        if spare is not None:
            # A worker that already started and imported everything: it loads this plugin now.
            self.proc, self.job = spare
            self.timings["standby"] = True
            try:
                midi_output = str(_midi_settings().get("output") or "").strip()
                self.proc.stdin.write(json.dumps({"cmd": "load", "path": launch[0], "args": launch[1],
                                                  "midi_output": midi_output}) + "\n")
                self.proc.stdin.flush()
            except (OSError, ValueError):
                kill_tree(self.proc)
                if self.job:
                    self.job.close()
                spare = None
        if spare is None:
            self.proc, self.job = _spawn_worker(*launch)
        self.state["memory"] = {"limit_gb": self.job.limit_gb if self.job else None, "peak_mb": None}
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._watch_load, daemon=True).start()

    def alive(self) -> bool:
        return self.proc.poll() is None

    def _watch_load(self) -> None:
        """Gives up on a plugin that never finishes loading, unless it's waiting
        for the user to answer one of its dialogs."""
        while self.alive() and not self._loaded and not self.closing:
            time.sleep(1)
            with self.lock:
                waiting = self.state["dialog"]
            if not waiting and time.monotonic() - self._started > LOAD_TIMEOUT_S and not self._loaded:
                self._issue = {"code": "timeout", "reason": f"it didn't finish loading in {LOAD_TIMEOUT_S} s "
                               "(it may be waiting for its license service or its content)"}
                with self.lock:
                    self.state["error"] = f"Can't open this plugin: {self._issue['reason']}."
                kill_tree(self.proc)
                return

    def _set_position(self, msg: dict) -> None:
        if msg.get("position_s") is not None:
            self.state["position_s"] = msg["position_s"]
            self._position_at = time.monotonic()
        if "buffering" in msg:
            self.state["buffering"] = bool(msg["buffering"])

    def _read(self) -> None:
        clean_exit = False
        for line in self.proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            event = msg.get("event")
            with self.lock:
                s = self.state
                _session_window_event(self, s, event, msg)
                _session_playback_event(self, s, event, msg)
                _session_live_event(self, s, event, msg)
                clean_exit = _session_result_event(self, s, event, msg, clean_exit)
                if "balance_db" in msg and s["gain"] is not None and event != "gain":
                    s["gain"] = {**s["gain"], "balance_db": msg["balance_db"],
                                 "reduction_db": msg.get("reduction_db", 0.0)}
                if event in _AUDIO_EVENTS:
                    self._audio_event(event, msg)
            if event in _AUDIO_EVENTS:
                self._transport_event(event)
            _session_loaded_event(self, event, msg)
            if event in _ROUTING_EVENTS:
                _changed()
        _session_reader_closed(self, clean_exit)

    def _log_source(self) -> str:
        return f"host:{self.label or os.path.basename(self.host_path)}"

    def _log_error(self, message: str, code: str | None = None) -> None:
        """An error the worker reported while running (it may keep running)."""
        if message in self._logged_errors:
            return
        self._logged_errors.add(message)
        logbuf.add(self._log_source(), f"{message}{f' [{code}]' if code else ''}", "error")

    def _failure_report(self, error: str, clean_exit: bool) -> str:
        """Everything known about why this plugin stopped, for the Log."""
        s = self.state
        name = self.label or s.get("plugin_name") or os.path.basename(self.host_path)
        fmt = s.get("format") or _arg(self.launch_args, "--format") or os.path.splitext(self.host_path)[1][1:].upper()
        ran = time.monotonic() - self.started_at
        stage = (f"after it opened (it ran {ran:.1f} s; loaded in {self.timings['loaded']} s)"
                 if self._loaded and "loaded" in self.timings else f"while loading ({ran:.1f} s after the open)")
        code = self.proc.returncode
        lines = [f"{name} failed: {error}",
                 f"  Plugin:      {name} ({fmt})",
                 f"  File:        {self.host_path}",
                 f"  When:        {stage}"]
        if self._issue:
            lines.append(f"  Reason code: {self._issue.get('code')}: {self._issue.get('reason')}")
        if code is not None:
            lines.append(f"  Exit code:   {describe_exit(code) or '0 (normal exit)'}"
                         + ("" if clean_exit else ", without the worker's closing message"))
        mem = s.get("memory") or {}
        if mem.get("peak_mb") is not None:
            limit = f" of a {mem['limit_gb']} GB limit" if mem.get("limit_gb") else ""
            lines.append(f"  Memory:      peak {mem['peak_mb']:.0f} MB{limit}")
        origin = "the pre-started standby worker" if self.timings.get("standby") else "a worker started for it"
        lines.append(f"  Worker:      pid {self.proc.pid}, {origin}; options: {' '.join(self.launch_args) or '(none)'}")
        lines.extend(self._failure_output_lines(error, clean_exit))
        return "\n".join(lines)

    def _failure_output_lines(self, error, clean_exit) -> list[str]:
        lines = []
        others = [m for m in self._logged_errors if m != error]
        if others:
            lines.append("  Earlier errors from the worker:")
            lines += [f"    {m}" for m in others]
        tail = list(_stderr_tails.get(self.proc.pid, ()))
        if tail:
            lines.append(f"  Last worker output ({len(tail)} lines):")
            lines += [f"    {t}" for t in tail]
        elif not clean_exit:
            lines.append("  Worker output: none (a native crash usually ends the process before anything is written)")
        return lines

    def _log_windows_report(self, pid: int) -> None:
        report = windows_crash_report(pid)
        if report is None:
            logbuf.add(self._log_source(), f"No Windows crash report found for pid {pid} (Windows Error Reporting "
                                           "may be off, or the worker didn't crash natively).", "info")
            return
        logbuf.add(self._log_source(), "\n".join([
            f"Windows crash report for pid {pid}:",
            f"  Faulting module: {report['module']} {report['module_version']}",
            f"  Module path:     {report['module_path']}",
            f"  Exception:       {describe_exit(int(report['exception'], 16)) if report['exception'] else '?'}"
            f" at offset {report['offset']}",
            f"  Report id:       {report['report_id']}",
            f"  {_crash_hint(report, self.host_path)}",
        ]), "error")

    def command(self, cmd: str, timeout: float = 5, strict: bool = False, **fields):
        """Sends one command and waits until the worker has applied it. Raises
        HostError with the worker's reason if it refused. A slow worker isn't
        an error: the state returned afterwards just doesn't reflect it yet."""
        if not self.alive():
            raise HostError("the plugin window is not open")
        command_id = next(self._ids)
        waiter = {"done": threading.Event(), "error": None}
        with self.lock:
            self._acks[command_id] = waiter
        try:
            self.send(cmd, id=command_id, **fields)
            completed = waiter["done"].wait(timeout)
        finally:
            with self.lock:
                self._acks.pop(command_id, None)
        if strict and (not completed or not self.alive()):
            raise HostError("plugin worker timed out or exited")
        if waiter["error"]:
            raise HostError(waiter["error"])
        return waiter.get("result")

    def snapshot(self) -> dict:
        job = self.job
        peak = job.peak_mb() if job and job.handle else None
        with self.lock:
            if peak is not None:
                self.state["memory"] = {"limit_gb": job.limit_gb, "peak_mb": peak}
            snap = dict(self.state)
            snap["timings"] = dict(self.timings)
            # Between position events, the audio kept going: extrapolate.
            # Not while the Plugin buffer refills (after a seek, a new loop): nothing is heard, the playhead waits.
            if snap["playing"] and not snap["paused"] and not snap.get("buffering") and self._position_at is not None:
                position = snap["position_s"] + (time.monotonic() - self._position_at)
                if snap["duration_s"]:
                    position = min(position, snap["duration_s"])
                snap["position_s"] = round(position, 3)
            return snap

    # ---- audio settings, MIDI, instruments ----

    def send(self, cmd: str, **fields) -> None:
        """Writes one command line, without waiting (MIDI notes: no round trip).
        Lines from different threads never interleave."""
        line = json.dumps({"cmd": cmd, **fields}) + "\n"
        with self._write_lock:
            try:
                self.proc.stdin.write(line)
                self.proc.stdin.flush()
            except (OSError, ValueError):
                raise HostError("the plugin window is not open") from None

    def _transport_event(self, event: str) -> None:
        """Stop plugin transport when playback finishes in the worker. `idle`: the worker keeps the transport
        running if another playback has started since (a late stop of the previous one)."""
        if event in ("paused", "stopped", "live_stopped", "signal_stopped", "instrument_stopped"):
            try:
                self.send("transport", playing=False, idle=True)
            except HostError:
                pass

    def set_tempo(self, bpm: float) -> None:
        """Sends the host tempo to the worker now if the plugin is open; otherwise _after_load sends it."""
        with self.lock:
            self.state["tempo_bpm"] = bpm
            open_now = self.state["state"] == "open"
        if open_now:
            try:
                self.send("transport", bpm=bpm)
            except HostError:
                pass

    def _audio_event(self, event: str, msg: dict) -> None:
        """State from the worker's audio and MIDI events (under self.lock)."""
        s = self.state
        self._signal_audio_event(event, msg)
        if event == "loaded":
            s.update(accepts_midi=bool(msg.get("accepts_midi")),
                     midi_out_capable=bool(msg.get("midi_out_capable")),
                     midi={"inputs": None, "count": 0, "last": "", "held": 0})
        elif event in ("playing", "live_started", "instrument_started"):
            self._audio_started_event(event, msg)
        elif event in ("position", "live", "signal", "instrument"):
            self._audio_progress(event, msg)
        elif event in ("stopped", "live_stopped", "instrument_stopped"):
            self._audio_stopped_event(event)
        elif event in ("midi", "midi_inputs"):
            self._midi_audio_event(event, msg)

    def _audio_started_event(self, event: str, msg: dict) -> None:
        s = self.state
        s["audio"] = {**(msg.get("audio") or {}), "xruns": 0, "peak_out": 0.0}
        if event == "instrument_started":
            self._sound_since = time.monotonic()
            s.update(source_kind="instrument", sound_off=None, error=None, message=msg.get("note") or "")

    def _audio_stopped_event(self, event: str) -> None:
        s = self.state
        s["audio"] = None
        if event == "instrument_stopped":
            self._sound_since = None
            if s["source_kind"] == "instrument":
                s.update(source_kind=None, message="")

    def _signal_audio_event(self, event, msg) -> None:
        s = self.state
        if event == 'signal_started':
            s.update(audio=msg.get('audio') or {}, source_kind='signal', playing=False,
                     signal={'on': True, 'frames_out': 0, 'note': msg.get('note', '')}, live=None, error=None,
                     message=' '.join(filter(None, ['Playing the signal in real time.', msg.get('note')])))
        elif event == 'signal':
            s['signal'] = {**(s.get('signal') or {}), **{k: v for k, v in msg.items() if k != 'event'}}
        elif event == 'signal_stopped':
            s.update(signal=None, audio=None)
            if s.get('source_kind') == 'signal':
                s.update(source_kind=None, message='')
        elif event in ('playing', 'live_started', 'instrument_started', 'stopped', 'closed'):
            s['signal'] = None

    def _audio_progress(self, event, msg) -> None:
        s = self.state
        if s["audio"] is not None:
            keys = ("xruns", "peak_out", "latency_ms", "ahead_ms", "target_ms", "starves", "load_pct",
                    "render_peak_ms")
            s["audio"] = {**s["audio"], **{k: msg[k] for k in keys if k in msg}}
        if event == "instrument" and s["midi"] is not None and "held" in msg:
            s["midi"] = {**s["midi"], "held": msg["held"]}
        if (event == "instrument" and self._sound_since and not self._sound_proven
                and time.monotonic() - self._sound_since > SOUND_PROVEN_S):
            self._sound_proven = True  # it plays: a crash recorded earlier no longer holds
            threading.Thread(target=clear_sound_crash, args=(self.host_path,), daemon=True).start()

    def _midi_audio_event(self, event, msg) -> None:
        s = self.state
        if event == "midi":
            s["midi"] = {**(s["midi"] or {}), **{k: msg[k] for k in ("count", "last", "held") if k in msg}}
            if msg.get("recent") and _providers["midi_tap"]:
                try:
                    _providers["midi_tap"](msg["recent"])
                except Exception:  # noqa: BLE001 - the indicator must never break a session
                    pass
        elif event == "midi_inputs":
            s["midi"] = {**(s["midi"] or {}), "inputs": {k: msg.get(k) or [] for k in ("open", "failed", "available")}}

    def _send_tap(self) -> None:
        """Gives the worker the file of its analysis ring (app/analysis_tap.py): the
        Analyzer and the browser recording read what it plays from there."""
        path = str(TAP_DIR / f"tap-{self.proc.pid}.bin")
        self.tap_path = path  # before asking: it is deleted with the session whatever happens
        try:
            self.command("tap", timeout=5, path=path)
        except HostError:
            pass

    def _drop_tap(self) -> None:
        """The worker is gone: delete its ring file (its mapping is closed by now; the
        backend's reader lets go first, and the delete retries a moment)."""
        path, self.tap_path = self.tap_path, None
        if path:
            analysis_tap.release(path)
            threading.Thread(target=analysis_tap.remove, args=(path,), daemon=True).start()

    def _after_load(self) -> None:
        """Right after loading: its analysis ring, default IN / OUT gains, the MIDI inputs and,
        for an instrument, its sound (unless it crashed the last time it played)."""
        if self.snapshot().get("editor_only"):
            return
        self._send_tap()  # first: an instrument's sound starts below
        self._send_initial_gain()
        midi = _midi_settings()
        _release_midi()
        try:
            self.command("midi_inputs", timeout=10, inputs=midi["inputs"], channel=midi["channel"],
                         block_pitchbend=midi.get("block_pitchbend", False), reserved=midi.get("reserved", []))
        except HostError:
            pass
        if midi.get("output"):
            try:
                self.command("midi_output", timeout=10, port=midi["output"])
            except HostError:
                pass
        with self.lock:
            bpm = self.state.get("tempo_bpm", tempo_hint.DEFAULT_BPM)
        if bpm != tempo_hint.DEFAULT_BPM:  # the worker starts at the default: give it the chosen tempo
            try:
                self.command("transport", timeout=5, bpm=bpm)
            except HostError:
                pass
        with self.lock:
            instrument = self.state["is_instrument"]
        if not instrument or self.closing:
            return
        crash = sound_crash(self.host_path)
        if crash:
            with self.lock:
                self.state["sound_off"] = (f"It crashed the last time VEXT played it ({crash['at'][:10]}), so its "
                                           "sound is off. Its window still works.")
            return
        try:
            self.start_sound()
        except HostError as e:
            with self.lock:
                self.state["error"] = str(e)

    def _send_initial_gain(self) -> None:
        try:
            gain = dict(_GAIN_DEFAULT)
            if _auto_balance_on():
                gain["auto_balance"] = True
            self.command("gain", timeout=5, **gain)
        except HostError:
            pass

    def start_sound(self) -> None:
        """Starts the instrument's sound with the current audio settings."""
        with self.lock:
            self.state.update(sound_off=None, error=None)
            self._sound_proven = False
        self.command("instrument", timeout=15, on=True, **_audio_settings())

    def _sound_crash(self, clean_exit: bool) -> None:
        """The worker is gone (under self.lock). Gone without closing while the
        instrument was rendering: its sound crashes it, so the next open keeps
        the sound off (see _after_load)."""
        if self._sound_since is None or clean_exit or self.closing:
            return
        self._sound_since = None
        record_sound_crash(self.host_path)
        self.state["error"] = ("The instrument crashed while VEXT played it. Open it again to see its window: "
                               "its sound stays off until you turn it on.")


_sessions: dict[int, _Session] = {}
_sessions_lock = threading.RLock()


def _session(plugin_id: int) -> _Session | None:
    s = _sessions.get(plugin_id)
    return s if s and s.alive() else None


def _loaded_session(plugin_id: int) -> _Session:
    """An open editor, including plugins without processing support."""
    s = _session(plugin_id)
    if not s:
        raise HostError("open the plugin first")
    if s.snapshot()["state"] != "open":
        raise HostError("the plugin is still loading; try again in a moment")
    return s


def _open_session(plugin_id: int) -> _Session:
    """The session to send a playback command to: open and audio-capable."""
    s = _loaded_session(plugin_id)
    if s.snapshot().get("editor_only"):
        raise HostError("this plugin has no audio processing support")
    return s


def launch_target(host_path: str, fmt: str, name: str | None = None) -> tuple[str, list[str]]:
    """(file the worker opens, its options) for a catalog row. Raises HostError
    if the format can't be hosted or a Waves bundle has no shell."""
    cache = ["--cache", str(HOSTING_DIR)]
    if fmt == "WAVES":
        shell = waves.find_shell_for(host_path, _choice_names)
        if shell is None:
            version = waves.bundle_version(host_path) or "?"
            raise HostError(f"no 64-bit WaveShell V{version} is installed (reinstall it from Waves Central)")
        path, shell_fmt = shell
        # The other shells of the version: the worker tries them if this one doesn't offer the plugin.
        others = [p for p, f in waves.candidate_shells(host_path) if p != path and f == "VST3"] \
            if shell_fmt == "VST3" else []
        return path, ["--format", shell_fmt, "--waves", waves.plugin_name(host_path),
                      *(["--waves-shells", "|".join(others)] if others else []), *cache]
    if fmt in ("VST3", "VST2", "CLAP"):
        return host_path, ["--format", fmt, *(["--hint", name] if name else []), *cache]
    raise HostError(_format_reason(fmt))


def open_plugin(plugin_id: int, host_path: str, fmt: str, name: str | None = None, framed: bool = False) -> dict:
    """Opens the plugin's editor. Only one plugin is open at a time: any other
    one is closed first. `framed`: the desktop shell will put the editor in its
    frame, so it stays off the screen until the frame reveals it (no flash at
    the top-left first); see reveal()."""
    path, args = launch_target(host_path, fmt, name)
    if framed:
        args = [*args, "--hidden"]
    if not os.path.exists(waves.bundle_path(host_path) if fmt == "WAVES" else host_path):
        raise HostError("the plugin file no longer exists")
    from app import browser_direct
    browser_direct.stop_stream()  # release ASIO / exclusive device before the plugin opens it
    with _sessions_lock:
        for other in [pid for pid in _sessions if pid != plugin_id]:
            close(other)
        if not _session(plugin_id):
            _sessions[plugin_id] = s = _Session(host_path, (path, args))
            s.label = name  # the catalog's name: what the Analyzer calls it (active_tap)
            with s.lock:
                s.state["tempo_bpm"] = _tempo_memory.get(plugin_id, tempo_hint.DEFAULT_BPM)
    return state(plugin_id)


def reveal(plugin_id: int) -> dict:
    """Shows an editor opened framed that no frame will reveal (the shell
    couldn't adopt it): it stays a window of its own."""
    s = _session(plugin_id)
    if s and s.snapshot()["editor_hidden"]:
        s.command("reveal", timeout=3)
    return state(plugin_id)


def active_plugin_identity() -> dict | None:
    """Identity and current host snapshot of the active legacy Single session."""
    with _sessions_lock:
        live = [(pid, session) for pid, session in _sessions.items() if session.alive()]
    if not live:
        return None
    plugin_id, session = live[0]
    snapshot = session.snapshot()
    return {"plugin_id": plugin_id, "host_path": session.host_path,
            "format": snapshot.get("format"), "name": session.label, "state": snapshot}


def get_plugin_state(plugin_id: int):
    """Capture the open Single plugin's opaque state on its editor thread."""
    return _loaded_session(plugin_id).command("graph_get_state", timeout=10, strict=True)


def set_plugin_state(plugin_id: int, state: dict):
    """Restore a captured Single state on its editor thread."""
    return _loaded_session(plugin_id).command("graph_set_state", timeout=10, strict=True, state=state)


# ---------- which plugins can open ----------

def _format_reason(fmt: str) -> str:
    if fmt == "FL-NATIVE":
        return "FL-NATIVE plugins require FL Studio and can't be hosted"
    return f"{fmt} plugins can't be hosted"


_status_lock = threading.Lock()
_status: dict | None = None  # host_path (lower) -> {ok, code, reason, at, mtime, load_s}


def _file_time(path: str) -> float | None:
    """The plugin's modification time (a bundle's binary for VST3 bundles): a
    reinstall or update makes an old result stale. A Waves shell plugin's file is its
    bundle's (waves.bundle_path), so its result goes stale with the bundle."""
    path = waves.bundle_path(path)
    target = deps.vst3_binary(path) if os.path.isdir(path) else path
    try:
        return round(os.path.getmtime(target or path), 1)
    except OSError:
        return None


# bus_layout failures written before the native host (2026-11-28) came from the old pedalboard host,
# whose channel check refused stereo-less Waves plugins (Doppler Mono, Enigma Mono...): tested again.
BUS_LAYOUT_SINCE = "2026-11-28"
OLD_BUS_LAYOUT_TEXT = "doesn't take stereo audio"


def _stale_record(entry: dict) -> bool:
    if entry.get("ok"):
        return False
    if entry.get("code") == "no_output":
        return True
    return entry.get("code") == "bus_layout" and (OLD_BUS_LAYOUT_TEXT in (entry.get("reason") or "")
                                                  or str(entry.get("at") or "") < BUS_LAYOUT_SINCE)


def _load_status() -> dict:
    global _status
    if _status is None:
        try:
            with open(STATUS_FILE, encoding="utf-8") as f:
                _status = json.load(f)
        except (OSError, ValueError):
            _status = {}
        # Plugins without an audio output open since 2026-10-15 (app/hosting/vst3.py):
        # an old "no_output" failure no longer holds. Likewise the old host's bus_layout failures.
        for key in [k for k, v in _status.items() if isinstance(v, dict) and _stale_record(v)]:
            del _status[key]
    return _status


def record_result(host_path: str, ok: bool, code: str | None = None, reason: str | None = None,
                  load_s: float | None = None) -> None:
    """Remembers whether a plugin opened (or why not), for host_issue()."""
    entry = {"ok": ok, "code": None if ok else code, "reason": None if ok else reason,
             "at": datetime.datetime.now().isoformat(timespec="seconds"), "mtime": _file_time(host_path),
             "load_s": load_s}
    with _status_lock:
        status = _load_status()
        status[host_path.lower()] = entry
        try:
            HOSTING_DIR.mkdir(parents=True, exist_ok=True)
            tmp = STATUS_FILE.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(status, indent=1), encoding="utf-8")
            os.replace(tmp, STATUS_FILE)
        except OSError:
            pass


def forget_memory_failures() -> int:
    """The memory limit was raised: plugins that failed for lack of memory may
    open now, so their recorded failure goes (they're listed again)."""
    with _status_lock:
        status = _load_status()
        gone = [k for k, v in status.items() if not v.get("ok") and v.get("code") == "memory"]
        for k in gone:
            del status[k]
        if gone:
            try:
                tmp = STATUS_FILE.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(status, indent=1), encoding="utf-8")
                os.replace(tmp, STATUS_FILE)
            except OSError:
                pass
    return len(gone)


def last_result(host_path: str) -> dict | None:
    """The last recorded attempt for this plugin, if the file hasn't changed since."""
    with _status_lock:
        entry = _load_status().get(host_path.lower())
    # A bus_layout failure with no file time never counts as current: it can't tell whether the plugin changed.
    unknown_time = entry is not None and entry.get("mtime") is None and entry.get("code") == "bus_layout"
    if entry and not unknown_time and entry.get("mtime") == _file_time(host_path):
        return entry
    return None


def _shell_names_cache() -> dict:
    try:
        with open(HOSTING_DIR / "shell-names.json", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def host_issue(row, quarantined_paths: set = frozenset(), shell_names: dict | None = None) -> dict | None:
    """Why a catalog row can't be opened in the Playground ({code, reason,
    retry[, at]}; codes in ISSUE_CODES; retry: opening it anyway is allowed,
    since the cause may be gone; at: when a load attempt found it), or None if
    it can (as far as VEXT knows: a plugin never tried yet counts as
    openable). `shell_names`: pass _shell_names_cache() once when checking
    many rows."""
    issue = _host_issue(row, quarantined_paths, shell_names)
    return {**issue, "retry": issue["code"] in RETRY_CODES} if issue else None


def _host_issue(row, quarantined_paths: set, shell_names: dict | None) -> dict | None:
    fmt, path = row["format"], row["host_path"]
    if fmt not in HOSTABLE_FORMATS:
        return {"code": "format", "reason": _format_reason(fmt)}
    if row["status"] != "ok":
        return {"code": "flagged", "reason": f"it is flagged in the catalog ({row['status_reason'] or row['status']})"}
    if path in quarantined_paths:
        return {"code": "quarantined", "reason": "it is in the quarantine"}
    if not os.path.exists(waves.bundle_path(path) if fmt == "WAVES" else path):
        return {"code": "missing", "reason": "the plugin file no longer exists"}
    issue = _bitness_host_issue(fmt, row["bitness"])
    if issue is not None:
        return issue
    issue = _format_host_issue(fmt, path, shell_names)
    if issue is not None:
        return issue
    recorded = _recorded_host_issue(path, fmt)
    if recorded and recorded["code"] == "bus_layout" and fmt == "WAVES":
        return None  # a shell offers this plugin (checked just above): the worker tests its channel layout again
    return recorded


def _format_host_issue(fmt, path, shell_names) -> dict | None:
    if fmt == "VST3" and os.path.isdir(path):
        issue = _vst3_bundle_issue(path)
        if issue is not None:
            return issue
    if fmt == "WAVES":
        issue = _waves_host_issue(path, shell_names)
        if issue is not None:
            return issue
    return None


def _bitness_host_issue(fmt, bitness) -> dict | None:
    if bitness == 32:
        # The 32-bit worker hosts VST2 only.
        if fmt != "VST2":
            return {"code": "bitness", "reason": f"it is a 32-bit {fmt} plugin (VEXT hosts 32-bit VST2 only)"}
        if x86_worker() is None:
            return {"code": "bitness", "reason": BITNESS_REASON}
    return None


def _vst3_bundle_issue(path) -> dict | None:
    if deps.vst3_binary(path) is None:
        if "x86-win" in deps.bundle_arches(path):
            return {"code": "bitness", "reason": "it is a 32-bit plugin (its bundle has no 64-bit binary)"}
        return {"code": "damaged", "reason": "the bundle has no Windows 64-bit binary"}
    return None


def _waves_host_issue(path, shell_names) -> dict | None:
    cache = shell_names if shell_names is not None else _shell_names_cache()
    shell = waves.find_shell(path)
    if shell is None:
        return {"code": "no_shell", "reason": f"no 64-bit WaveShell V{waves.bundle_version(path) or '?'} "
                                              "is installed"}
    listed = [(s, _cached_shell_names(s[0], cache)) for s in waves.candidate_shells(path)]
    if any(names is None for _s, names in listed):
        return None  # a shell of the version not listed yet: it may offer the plugin (openable as far as VEXT knows)
    chosen = waves.find_shell_for(path, lambda s: _cached_shell_names(s, cache))
    if waves.pick(waves.plugin_name(path), _cached_shell_names(chosen[0], cache)):
        return None
    checked = ", ".join(f"{waves.shell_label(s[0])} (lists {len(names)} plugins)" for s, names in listed)
    return {"code": "not_licensed", "reason": f"the Waves shell doesn't offer it (checked {checked}): most likely "
                                              "it isn't licensed (check Waves Central)"}


def _recorded_host_issue(path, fmt) -> dict | None:
    last = last_result(path)
    # A "32-bit" failure recorded before this copy had its 32-bit host no longer holds.
    stale = last and last["code"] == "bitness" and fmt == "VST2" and x86_worker() is not None
    if last and not last["ok"] and not stale:
        return {"code": last["code"] or "failed", "reason": last["reason"] or "it failed to load", "at": last["at"]}
    return None


# Listing a shell loads every plugin it offers at once: far more memory than one plugin needs.
SHELL_LISTING_LIMIT_GB = 8
SHELL_LISTING_TIMEOUT_S = 1200.0


def list_shell_names(shell: str, timeout: float = SHELL_LISTING_TIMEOUT_S, refresh: bool = False) -> list[str] | None:
    """The plugins a Waves shell offers, listed by a host worker (--list-shell: it has to load
    every one, ~20 s) and cached per shell file, so this is slow only the first time. `refresh`
    lists them again even when cached (a plugin was licensed or removed: app/waves_watch.py).
    None when the worker couldn't list them."""
    if not refresh:
        cached = waves.cached_shell_names(shell)
        if cached is not None:
            return cached
    HOSTING_DIR.mkdir(parents=True, exist_ok=True)
    try:
        proc, job = _spawn_worker(shell, ["--format", "VST3", "--cache", str(HOSTING_DIR), "--list-shell",
                                          *(["--refresh"] if refresh else [])],
                                  stdin=subprocess.DEVNULL, limit_gb=SHELL_LISTING_LIMIT_GB)
    except (HostError, OSError):
        return None
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
    finally:
        kill_tree(proc)
        if job:
            job.close()
    return waves.cached_shell_names(shell)


def _choice_names(shell: str) -> list[str] | None:
    """A shell's plugin names, to choose the shell a plugin opens through: the cache, else listed by a
    worker (list_shell_names: no worker when the cache has it). None for a file that can't be listed."""
    if not shell.lower().endswith(".vst3") or not os.path.isfile(shell):
        return None
    return list_shell_names(shell)


def forget_shell_names(host_path: str) -> None:
    """Drops the cached plugin lists of a Waves bundle's shells, so the next open
    lists them again (a shell only lists what's licensed, and licensing a plugin
    in Waves Central doesn't change the shell file the cache is keyed on)."""
    prefixes = tuple(s.lower() + "|" for s, _fmt in waves.candidate_shells(host_path))
    if not prefixes:
        return
    path = HOSTING_DIR / "shell-names.json"
    with _status_lock:
        cache = _shell_names_cache()
        kept = {k: v for k, v in cache.items() if not k.startswith(prefixes)}
        if len(kept) == len(cache):
            return
        try:
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(kept), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass


def _cached_shell_names(shell: str, cache: dict) -> list[str] | None:
    try:
        st = os.stat(shell)
    except OSError:
        return None
    return cache.get(f"{shell.lower()}|{st.st_size}|{int(st.st_mtime)}")


def verified(host_path: str) -> bool:
    """It opened (or passed a check) since its file last changed."""
    last = last_result(host_path)
    return bool(last and last["ok"])


# ---------- instruments whose sound crashes them ----------
# Some instruments open fine but crash as soon as they render (seen: iZotope
# BreakTweaker, which seems to need a DAW's transport). Remembered per file
# (path + mtime, like host-status.json) so the next open shows the editor with
# the sound off instead of crashing again; playing 5 s clears it.

def _sound_crashes() -> dict:
    try:
        with open(SOUND_CRASHES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write_sound_crashes(data: dict) -> None:
    try:
        HOSTING_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SOUND_CRASHES_FILE.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        os.replace(tmp, SOUND_CRASHES_FILE)
    except OSError:
        pass


def sound_crash(host_path: str) -> dict | None:
    """{at, mtime} if this plugin crashed while rendering since its file last changed."""
    with _status_lock:
        entry = _sound_crashes().get(host_path.lower())
    return entry if entry and entry.get("mtime") == _file_time(host_path) else None


def record_sound_crash(host_path: str) -> None:
    with _status_lock:
        data = _sound_crashes()
        data[host_path.lower()] = {"at": datetime.datetime.now().isoformat(timespec="seconds"),
                                   "mtime": _file_time(host_path)}
        _write_sound_crashes(data)


def clear_sound_crash(host_path: str) -> None:
    with _status_lock:
        data = _sound_crashes()
        if data.pop(host_path.lower(), None) is not None:
            _write_sound_crashes(data)


# ---------- checking many plugins (headless) ----------

_check = {"running": False, "total": 0, "done": 0, "ok": 0, "failed": 0, "current": [], "started_at": None,
          "finished_at": None, "cancelled": False}
_check_lock = threading.Lock()
_check_procs: set = set()


def check_status() -> dict:
    with _check_lock:
        return {**_check, "current": list(_check["current"])}


def check_cancel() -> dict:
    with _check_lock:
        _check["cancelled"] = True
        procs = list(_check_procs)
    for proc in procs:
        kill_tree(proc)
    return check_status()


def _probe(row) -> dict:
    """Loads one plugin headlessly in a worker (--probe) and returns
    {ok, code?, reason?, load_s?}. A dialog the plugin opens can't be answered
    here: it ends as a timeout naming the window."""
    try:
        path, args = launch_target(row["host_path"], row["format"], row["name"])
    except HostError as e:
        return {"ok": False, "code": "format", "reason": str(e)}
    proc, job = _spawn_worker(path, [*args, "--probe"], stdin=subprocess.DEVNULL)
    with _check_lock:
        _check_procs.add(proc)
    result, dialog = {}, None
    instrument, rendered = False, None
    timer = threading.Timer(CHECK_TIMEOUT_S, kill_tree, args=(proc,))
    timer.daemon = True
    timer.start()
    try:
        observed = {'result': result, 'instrument': instrument, 'rendered': rendered, 'dialog': dialog}
        try:
            _read_probe_events(proc, observed)
        finally:
            result, instrument, rendered, dialog = observed['result'], observed['instrument'], observed['rendered'], observed['dialog']
        proc.wait(timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        timer.cancel()
        kill_tree(proc)
        with _check_lock:
            _check_procs.discard(proc)
        memory = memory_reason(job)
        if job:
            job.close()
    _probe_sound_result(result, instrument, rendered, proc, row)
    if memory and not result.get("ok"):
        outcome = {"ok": False, "code": "memory", "reason": memory}
    elif result:
        outcome = result
    elif _check["cancelled"]:
        return {}
    elif dialog:
        outcome = {"ok": False, "code": "timeout", "reason": f"it waits for an answer in its own window: {dialog}"}
    else:
        outcome = {"ok": False, "code": "crashed" if proc.returncode not in (None, 1) else "timeout",
                   "reason": "the plugin crashed while loading" if proc.returncode not in (None, 1)
                   else f"it didn't finish loading in {CHECK_TIMEOUT_S} s"}
    _log_probe_outcome(outcome, row, proc)
    return outcome


def check_start(rows, label=lambda r: r["name"]) -> dict:
    """Checks `rows` (catalog rows) in the background, CHECK_JOBS at a time,
    recording each result like a real open does. One check at a time."""
    rows = [row for row in rows if row["format"] in HOSTABLE_FORMATS]
    with _check_lock:
        if _check["running"]:
            return {**_check, "current": list(_check["current"])}
        _check.update(running=True, total=len(rows), done=0, ok=0, failed=0, current=[], cancelled=False,
                      started_at=datetime.datetime.now().isoformat(timespec="seconds"), finished_at=None)

    def run():
        import concurrent.futures

        def one(row):
            with _check_lock:
                if _check["cancelled"]:
                    return
                _check["current"].append(label(row))
            try:
                result = _probe(row)
            finally:
                with _check_lock:
                    if label(row) in _check["current"]:
                        _check["current"].remove(label(row))
            if not result:
                return
            record_result(row["host_path"], **result)
            with _check_lock:
                _check["done"] += 1
                _check["ok" if result["ok"] else "failed"] += 1

        try:
            with concurrent.futures.ThreadPoolExecutor(CHECK_JOBS) as pool:
                list(pool.map(one, rows))
        finally:
            with _check_lock:
                _check.update(running=False, current=[],
                              finished_at=datetime.datetime.now().isoformat(timespec="seconds"))

    threading.Thread(target=run, daemon=True).start()
    return check_status()


# ---------- pictures: capturing every plugin's editor in the background ----------
# Each plugin opens in its own worker with --capture: its editor is cloaked
# from the start (never on the screen; host_worker._Hold), the worker waits
# until it has drawn itself and saves it as the plugin's picture (image_path:
# the same file Capture › "Set as plugin picture" writes), then exits.
# A CPU/RAM budget selects the lane count, never two of one vendor (Waves share one shell,
# vendors share license services), the fastest to load first. Each worker
# comes warm from the job's own spares (_Spares). A VST3 bundle that ships a
# snapshot of its editor gets that instead, without loading anything.
# Results are kept per file (picture-capture.json, path + mtime like
# host-status.json) so "only missing" runs don't retry a plugin that can't be
# captured until its file changes, unless its id is asked for explicitly.

PICTURES_FILE = HOSTING_DIR / "picture-capture.json"
PICTURE_LOAD_TIMEOUT_S = 150  # loading, like the check (Waves shells, big libraries)
PICTURE_DRAW_TIMEOUT_S = 60  # after loading: host_worker.CAPTURE_WAIT_S and a margin
PICTURE_RESULTS_KEPT = 1000
PICTURE_JOBS = 2  # fallback/legacy budget; jobs use capture_capacity.plan(), capped at eight
PICTURE_UNKNOWN_LOAD_S = 8.0  # ordering: a plugin never opened sits between the fast and the slow ones
SCREEN_HINT_MIN = 2  # a vendor's plugins start shown once this many only captured shown (and most did)

_pictures = {"running": False, "total": 0, "done": 0, "ok": 0, "failed": 0, "skipped": 0, "current": None,
             "started_at": None, "finished_at": None, "cancelled": False, "results": [], "id": None, "verb": None, "options": {},
             "items": []}
CAPTURE_TMP_DIR = PROJECT_ROOT / "cache" / "pictures" / "capture-tmp"  # outside IMAGES_DIR (the watcher scans that)
_pictures_lock = threading.Lock()
_pictures_current: dict = {"procs": set(), "names": []}


def _picture_results() -> dict:
    try:
        with open(PICTURES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def picture_capture_result(host_path: str, results: dict | None = None) -> dict | None:
    """{ok, reason, at} of the last automatic capture of this plugin, if its
    file hasn't changed since; None if it was never tried. Pass
    _picture_results() as `results` when asking for many plugins."""
    entry = (results if results is not None else _picture_results()).get(host_path.lower())
    if not entry or entry.get("mtime") != _file_time(host_path):
        return None
    return {"ok": bool(entry.get("ok")), "reason": entry.get("reason"), "at": entry.get("at")}


def picture_results() -> dict:
    """All recorded automatic-capture results (for picture_capture_result)."""
    with _status_lock:
        return _picture_results()


def _record_picture(host_path: str, ok: bool, reason: str | None = None, code: str | None = None,
                    method: str | None = None, vendor: str | None = None, timings: dict | None = None) -> None:
    with _status_lock:
        data = _picture_results()
        data[host_path.lower()] = {"ok": ok, "code": None if ok else code, "reason": None if ok else reason,
                                   "method": method, "vendor": vendor, **(timings or {}),
                                   "at": datetime.datetime.now().isoformat(timespec="seconds"),
                                   "mtime": _file_time(host_path)}
        try:
            HOSTING_DIR.mkdir(parents=True, exist_ok=True)
            tmp = PICTURES_FILE.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
            os.replace(tmp, PICTURES_FILE)
        except OSError:
            pass


def _row_value(row, key: str):
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def _vendor_key(row) -> str:
    """Who a plugin shares a shell or a license service with: never two at once."""
    if (_row_value(row, "format") or "").upper() == "WAVES":
        return "waves"
    vendor = (_row_value(row, "vendor") or "").strip().lower()
    return vendor or f"#{row['host_path'].lower()}"  # unknown: on its own


def _picture_order(rows) -> list:
    """Fastest to load first (the last known load time: the check or an open),
    so the first pictures come quickly; never opened ones in between."""
    with _status_lock:
        status = dict(_load_status())

    def load_s(row) -> float:
        entry = status.get(row["host_path"].lower()) or {}
        value = entry.get("load_s") if entry.get("ok") else None
        return float(value) if isinstance(value, (int, float)) else PICTURE_UNKNOWN_LOAD_S

    return sorted(rows, key=load_s)  # stable: the caller's order breaks ties


def _method_hint(row, results: dict) -> str | None:
    """"screen" if this plugin (in any version of its file) or most of its
    vendor's only captured shown: their editors draw nothing while cloaked, so
    waiting host_worker.CAPTURE_ONSCREEN_AFTER_S for that again is wasted."""
    entry = results.get(row["host_path"].lower()) or {}
    if entry.get("ok") and entry.get("method") in ("screen", "print"):
        return "screen" if entry["method"] == "screen" else None
    vendor = _vendor_key(row)
    methods = [e.get("method") for e in results.values() if e.get("ok") and e.get("vendor") == vendor]
    screen = methods.count("screen")
    return "screen" if screen >= SCREEN_HINT_MIN and screen > methods.count("print") else None


def vst3_snapshot(host_path: str) -> str | None:
    """The picture of its editor a VST3 bundle ships (VST 3 SDK: Contents/Resources/Snapshots/
    <class id>_snapshot[_<scale>x].png), the largest scale; None without one. Only when the
    bundle holds a single plugin: with several, which snapshot is whose isn't certain."""
    if not os.path.isdir(host_path):
        return None
    folder = Path(host_path) / "Contents" / "Resources" / "Snapshots"
    try:
        files = [f for f in folder.iterdir() if f.is_file() and re.fullmatch(
            r"[0-9A-F]{32}_snapshot(?:_\d+(?:\.\d+)?x)?\.png", f.name, re.IGNORECASE)]
    except OSError:
        return None
    ids = {f.name[:32].upper() for f in files}
    if len(ids) != 1:
        return None
    from app import metadata

    info = metadata.read_module_info(Path(host_path)) or {}
    audio = [str(c.get("CID") or "").upper() for c in info.get("Classes") or []
             if c.get("Category") == "Audio Module Class"]
    if audio and audio != list(ids):
        return None  # moduleinfo names another plugin (or several): not this one's picture

    def scale(f: Path) -> float:
        found = re.search(r"_(\d+(?:\.\d+)?)x\.png$", f.name, re.IGNORECASE)
        return float(found.group(1)) if found else 1.0

    return str(max(files, key=scale))


def _use_snapshot(row) -> dict | None:
    """Saves the bundle's own snapshot as the picture: {ok, method, timings},
    or None if there is none (or it isn't a usable picture): then it is captured."""
    if (_row_value(row, "format") or "").upper() != "VST3":
        return None
    source = vst3_snapshot(row["host_path"])
    if source is None:
        return None
    from app import pictures

    started = time.monotonic()
    try:
        with open(source, "rb") as f:
            im = pictures.decode_picture(f.read())
        buf = io.BytesIO()
        im.save(buf, "PNG")
        from app import db
        from app.config import DB_PATH
        with db.connect(DB_PATH) as conn:
            pictures.set_picture(conn, row["host_path"], buf.getvalue(), source="vst3-snapshot", owner_set=0,
                                 reason="snapshot")
    except (OSError, ValueError, pictures.FetchRefused) as e:
        logbuf.add("pictures", f"{os.path.basename(row['host_path'])}: its snapshot isn't usable ({e}); "
                   "capturing it instead", "warning")
        return None
    return {"ok": True, "code": None, "reason": None, "method": "vst3-snapshot",
            "timings": {"total_s": round(time.monotonic() - started, 2)}}


class _Spares:
    """Job-owned warm workers, separate from Playground standby. Waves capture
    servers keep their factory between editors; ordinary standbys are used once."""

    def __init__(self, size: int):
        self.size = size
        self._items: list = []
        self._lock = threading.Lock()
        self._closed = False
        self._waves = {}
        self._starting = 0

    def fill(self) -> None:
        while True:
            with self._lock:
                if self._closed or len(self._items) + self._starting >= self.size:
                    return
                self._starting += 1
            try:
                item = _spawn_worker("--standby", [])
            except OSError:
                with self._lock:
                    self._starting -= 1
                return
            with self._lock:
                self._starting -= 1
                if not self._closed:
                    self._items.append(item)
                    continue
            _stop_spare(*item)
            return

    def take(self) -> tuple[subprocess.Popen, "_Job | None"] | None:
        with self._lock:
            while self._items:
                proc, job = self._items.pop(0)
                if proc.poll() is None:
                    if job is not None and job.limit_gb != memory_limit_gb():
                        job.set_limit(memory_limit_gb())
                    return proc, job
                if job:
                    job.close()
        return None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            items, self._items = self._items + list(self._waves.values()), []
            self._waves.clear()
        for item in items:
            _stop_spare(*item)

    def waves_worker(self, path):
        """One reusable worker per shell, owned by this picture job (Waves lanes serialize)."""
        key = os.path.normcase(os.path.abspath(path))
        with self._lock:
            item = self._waves.get(key)
            if item is not None and item[0].poll() is None:
                if item[1] is not None and item[1].limit_gb != memory_limit_gb():
                    item[1].set_limit(memory_limit_gb())
                return item, True
            if item is not None:
                _stop_spare(*item)
            if self._closed:
                raise RuntimeError('Capture workers are closing.')
            # A job spanning many Waves versions must not retain unlimited factories.
            if len(self._waves) >= 2 and key not in self._waves:
                oldest = next(iter(self._waves))
                _stop_spare(*self._waves.pop(oldest))
            item = _spawn_worker('--capture-server', [])
            self._waves[key] = item
            return item, False


def pictures_status() -> dict:
    with _pictures_lock:
        return {**_pictures, "results": list(_pictures["results"]), "options": dict(_pictures["options"]),
                "items": [dict(i) for i in _pictures["items"]]}


def pictures_queued_ids() -> list[int]:
    """Plugins claimed by the running capture job, for preview eligibility and row activity marks."""
    with _pictures_lock:
        return [i["id"] for i in _pictures["items"] if i["state"] in ("queued", "running")] \
            if _pictures["running"] else []


def pictures_dismiss(job_id: str) -> bool:
    """Hides the finished capture from live activity without affecting a newer or running job."""
    with _pictures_lock:
        if _pictures["running"] or _pictures["id"] != job_id:
            return False
        _pictures.update(total=0, done=0, ok=0, failed=0, skipped=0, current=None,
                         started_at=None, finished_at=None, cancelled=False, results=[], id=None,
                         verb=None, options={}, items=[])
    return True


def pictures_cancel() -> dict:
    with _pictures_lock:
        if _pictures["running"]:
            _pictures["cancelled"] = True
        procs = list(_pictures_current["procs"])
    for proc in procs:
        kill_tree(proc)
    return pictures_status()


def _dialog_reason(message: str) -> str:
    title = re.search(r"“(.+?)”", message or "")
    window = f" (“{title.group(1)}”)" if title else ""
    return (f"needs attention: it opened a window{window} that needs an answer; open it once in the "
            "Playground and answer it")


def _capture_one(row, spares: _Spares | None = None, hint: str | None = None) -> dict | None:
    """Captures one plugin's editor in a worker of its own (a warm spare when
    there is one). {ok, code, reason, method, timings}; None if the job was
    cancelled meanwhile."""
    if _pictures["cancelled"]:
        return None
    try:
        path, args = launch_target(row["host_path"], row["format"], row["name"])
    except HostError as e:
        return {"ok": False, "code": "format", "reason": str(e)}
    target = _capture_tmp(row["host_path"])   # the picture is swapped in on success (_swap_in), never written in place
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        os.remove(target)
    except OSError:
        pass
    args = [*args, "--capture", target, *( ["--capture-screen"] if hint == "screen" else [])]
    started = time.monotonic()
    # The spares are 64-bit workers: a 32-bit plugin always starts its own.
    proc, job, spare, reusable, shell_reused = _capture_worker(row, spares, path, args)
    timings: dict = {"warm": spare is not None, 'shell_reused': shell_reused,
                     'capture_host': 'waves' if reusable else 'isolated'}
    with _pictures_lock:
        _pictures_current["procs"].add(proc)
        cancelled = _pictures["cancelled"]
    if cancelled:  # Stop may have happened while the worker was being started.
        kill_tree(proc)
    result: dict | None = None
    phase = {"loaded": False, "since": time.monotonic(), "timed_out": False}
    finished = threading.Event()
    reusable_ready = False

    watchdog = _capture_watchdog(finished, proc, phase)

    threading.Thread(target=watchdog, daemon=True).start()
    try:
        observed = {'result': result, 'reusable_ready': reusable_ready}
        try:
            _read_capture_events(proc, reusable, phase, timings, started, row, observed)
        finally:
            result, reusable_ready = observed['result'], observed['reusable_ready']
        if not reusable_ready and not reusable:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
    except (OSError, ValueError):
        pass
    finally:
        memory, reusable_ready = _finish_capture_worker(finished, job, reusable_ready, proc)
    timings["total_s"] = round(time.monotonic() - started, 2)
    return _capture_outcome(result, phase, memory, timings)


def _picture_key(host_path: str) -> str:
    return os.path.splitext(os.path.basename(image_path(host_path)))[0]


def _capture_tmp(host_path: str) -> str:
    """Where a capture is written before it is swapped in (one capture per plugin at a time)."""
    return str(CAPTURE_TMP_DIR / f"{_picture_key(host_path)}.{os.getpid()}.png")


def _discard_tmp(host_path: str) -> None:
    try:
        os.remove(_capture_tmp(host_path))
    except OSError:
        pass


def _db_path() -> str:
    from app.config import DB_PATH
    return DB_PATH


def _picture_state(host_path: str) -> dict | None:
    """pictures.picture_info of the plugin's picture ({source, provenance, owner_set, ...}); None
    when it has none (or the catalog can't be read)."""
    try:
        from app import db, pictures
        with db.connect(_db_path()) as conn:
            return pictures.picture_info(conn, host_path)
    except Exception:  # noqa: BLE001
        return None


def _picture_classes(rows) -> dict:
    """Capture order groups: 0 carried over from a bundle, 1 no picture, 2 has one."""
    out = {r["id"]: 1 for r in rows}
    try:
        from app import db, pictures
        with db.connect(_db_path()) as conn:
            for r in rows:
                info = pictures.picture_info(conn, r["host_path"])
                if info is None:
                    out[r["id"]] = 1
                else:
                    out[r["id"]] = 0 if info["provenance"] == "bundle" else 2
    except Exception:  # noqa: BLE001
        pass
    return out


def _swap_in(row, result: dict, source: str = "auto-capture") -> dict:
    """The capture succeeded: the temp file becomes the plugin's picture (the old one is backed up)."""
    tmp = _capture_tmp(row["host_path"])
    try:
        from app import db, pictures
        with db.connect(_db_path()) as conn:
            pictures.set_picture(conn, row["host_path"], tmp, source=source, owner_set=0, reason="capture")
    except Exception as e:  # noqa: BLE001 - the old picture stays
        return {**result, "ok": False, "code": "failed", "reason": f"the picture couldn't be saved: {e}"}
    finally:
        _discard_tmp(row["host_path"])
    return result


def _picture_one(row, spares: _Spares | None, results: dict) -> dict | None:
    """The bundle's own snapshot if it ships one (not when the current picture already is one: the
    owner is asking for a real capture), else a capture to a temp file swapped in on success."""
    if (_row_value(row, "format") or "").upper() == "VST3":
        current = _picture_state(row["host_path"])
        if not (current and current["source"] == "vst3-snapshot"):
            done = _use_snapshot(row)
            if done:
                return done
    try:
        result = _capture_one(row, spares, _method_hint(row, results))
        if (result is not None and not result['ok'] and row['format'] == 'WAVES' and spares is not None
                and result.get('timings', {}).get('capture_host') == 'waves'
                and result.get('code') in ('failed', 'crashed', 'blank', 'no_editor', 'bus_layout', 'no_output')
                and not _pictures['cancelled']):
            # Some third-party controllers need the full host. Keep the established path available.
            result = _capture_one(row, None, _method_hint(row, results))
            if result is not None:
                result.setdefault('timings', {})['capture_fallback'] = True
        if result is None or not result["ok"]:
            return result
        return _swap_in(row, result)
    finally:
        _discard_tmp(row["host_path"])


def _layout_group(row):
    """((bundle, plugin name without its layout), layout order) of a Waves shell plugin whose
    Mono / Stereo / Mono-Stereo components share one editor; None for anything else."""
    if (_row_value(row, "format") or "").upper() != "WAVES":
        return None
    bundle, name = waves.split_variant(row["host_path"])
    if not name:
        return None
    base, layout = waves._split(name)
    if layout not in waves._LAYOUT_ORDER:
        return None
    return (bundle.lower(), base.strip().lower()), waves._LAYOUT_ORDER[layout]


def _share_picture(rep, sibling, source: str) -> tuple:
    """Gives `sibling` the picture just captured for `rep` (same editor, another layout):
    ('done', None) / ('skipped', why) / ('failed', why). A picture the owner set is never replaced."""
    try:
        from app import db, pictures
        with db.connect(_db_path()) as conn:
            info = pictures.picture_info(conn, sibling["host_path"])
            if info and info["owner_set"]:
                return "skipped", "Kept the picture you chose."
            pictures.set_picture(conn, sibling["host_path"], image_path(rep["host_path"]), source=source,
                                 provenance="layout", copied_from=_picture_key(rep["host_path"]), owner_set=0,
                                 reason="capture")
    except Exception as e:  # noqa: BLE001
        return "failed", f"couldn't share the picture: {e}"
    return "done", None


def _log_picture_timings(outcomes: list, seconds: float, concurrency: int = PICTURE_JOBS) -> None:
    """One Log line per job: where its time went (picture-capture.json keeps each plugin's)."""
    if not outcomes:
        return
    timed = [o.get("timings") or {} for o in outcomes]

    def average(key: str) -> str:
        values = [t[key] for t in timed if isinstance(t.get(key), (int, float))]
        return f"{sum(values) / len(values):.1f} s" if values else "-"

    snapshots = sum(1 for o in outcomes if o.get("method") == "vst3-snapshot")
    logbuf.add("pictures", f"Picture job: {len(outcomes)} plugins in {seconds:.0f} s (up to {concurrency} at a time); "
               f"{sum(1 for t in timed if t.get('shell_reused'))} with a reused WaveShell; "
               f"{snapshots} from VST3 snapshots, {sum(1 for t in timed if t.get('warm'))} in warm workers; "
               f"average until loaded {average('loaded_s')} (the plugin's own load {average('load_s')}), "
               f"drawing {average('draw_s')}, total {average('total_s')}")


class PicturesBusy(RuntimeError):
    """The capture job is stopping: nothing can be added to it now (the endpoint answers 409)."""


_capture_counter = [0]
_capture_job: "_PictureJob | None" = None


class _PictureJob:
    """The running capture job: what is waiting, which vendor keys are busy, the layout groups and
    the per-plugin item states. Plugins can be added while it runs (pictures_start)."""

    def __init__(self, job_id: str, on_saved, writer):
        self.id = job_id
        self.on_saved = on_saved
        self.writer = writer
        self.pending: list = []          # rows waiting (one representative per layout group)
        self.busy: set = set()           # vendor keys being captured now
        self.turn = threading.Condition()
        self.active = 0                  # lanes running
        self.ended = False
        self.known: set = set()          # plugin ids ever added to this job
        self.cls: dict = {}              # plugin id -> order class (0 carried over, 1 missing, 2 has one)
        self.groups: dict = {}           # representative id -> its layout group
        self.open_groups: dict = {}      # group key -> a group whose representative hasn't started
        self.deferred: dict = {}         # failed representative id -> (row, result), waiting for a sibling
        self.names: dict = {}
        self.items: dict = {}            # plugin id -> its entry in _pictures["items"]
        self.outcomes: list = []
        self.results = picture_results()  # the method hints, as they were when the job started
        self.started = time.monotonic()
        self.capacity = capture_capacity.plan(worker_gb=memory_limit_gb())
        self._spares: _Spares | None = None
        self._spares_lock = threading.Lock()

    def set_state(self, row, state: str, error: str | None = None) -> None:
        with _pictures_lock:
            item = self.items.get(row["id"])
            if item is not None:
                item["state"], item["error"] = state, error

    def snapshot_items(self) -> list:
        with _pictures_lock:
            return [dict(i) for i in _pictures["items"]]

    def spares_for(self) -> "_Spares | None":
        with self._spares_lock:
            if self._spares is None:
                self._spares = _Spares(min(2, self.capacity['lanes']))
            return self._spares

    def add(self, rows, label, classes: dict, share_layouts: bool) -> int:
        """Under turn: queues the rows not already in this job; returns how many."""
        fresh = []
        for r in rows:
            if r["id"] not in self.known:
                self.known.add(r["id"])
                fresh.append(r)
        if not fresh:
            return 0
        found: dict = {}
        for r in fresh:
            self.cls[r["id"]] = classes.get(r["id"], 1)
            self.names[r["id"]] = label(r) or os.path.basename(r["host_path"])
            layout = _layout_group(r) if share_layouts else None
            found.setdefault(layout[0] if layout else ("#", r["id"]), []).append((layout[1] if layout else 0, r))
        with _pictures_lock:
            for r in fresh:
                item = {"id": r["id"], "name": self.names[r["id"]], "state": "queued", "error": None}
                self.items[r["id"]] = item
                _pictures["items"].append(item)
            _pictures["total"] = len(_pictures["items"])
        _queue_picture_groups(self, found)
        self.reorder()
        return len(fresh)

    def reorder(self) -> None:
        """Carried-over pictures first, then missing ones, then the rest; inside each, the fastest to load."""
        self.pending = sorted(_picture_order(self.pending), key=lambda r: self.cls.get(r["id"], 1))

    def next_row(self):
        """The next plugin whose vendor key isn't being captured now; None when done or cancelled."""
        with self.turn:
            while self.pending and not _pictures["cancelled"]:
                available = capture_capacity.available_memory()
                if self.busy and available is not None and available < capture_capacity.RESERVE_BYTES:
                    self.turn.wait(0.5)
                    continue
                for i, row in enumerate(self.pending):
                    if _vendor_key(row) not in self.busy:
                        self.busy.add(_vendor_key(row))
                        row = self.pending.pop(i)
                        group = self.groups.get(row["id"])
                        if group is not None and self.open_groups.get(group["key"]) is group:
                            del self.open_groups[group["key"]]
                        return row
                self.turn.wait(0.5)
            return None

    def release(self, row) -> None:
        with self.turn:
            self.busy.discard(_vendor_key(row))
            self.turn.notify_all()

    def should_end(self) -> bool:
        """Under turn: no lane is running and nothing more will be started (marks the job ended)."""
        if not self.ended and self.active == 0 and (not self.pending or _pictures["cancelled"]):
            self.ended = True
            return True
        return False

    def spawn_lanes(self) -> None:
        """Under turn: lanes up to the resource budget while there is waiting work."""
        wanted = min(self.capacity['lanes'], len(self.pending) + self.active)
        while self.active < wanted:
            self.active += 1
            threading.Thread(target=_picture_lane, args=(self,), daemon=True).start()


def _finish_item(job: _PictureJob, row, result: dict, skipped: str | None = None) -> None:
    """One plugin is finished (done / failed / skipped): counted, recorded and reported."""
    ok = bool(result["ok"])
    _record_finished_picture(skipped, ok, row, result, job)
    if skipped is not None:
        state, error = "skipped", skipped
    else:
        state = "done" if ok else "failed"
        error = None if ok else result.get("reason")
    with _pictures_lock:
        item = job.items.get(row["id"])
        if item is not None:
            item["state"], item["error"] = state, error
        job.outcomes.append(result)
        _pictures["done"] += 1
        _pictures[{"done": "ok", "failed": "failed", "skipped": "skipped"}[state]] += 1
        _pictures["results"].append({"id": row["id"], "name": job.names.get(row["id"]), "ok": ok and skipped is None,
                                     "reason": error})
        del _pictures["results"][:-PICTURE_RESULTS_KEPT]
    job.writer.maybe(job.snapshot_items)


def _after_capture(job: _PictureJob, row, result: dict) -> None:
    """A representative (or a lone plugin) was captured: finish it and, for a Waves layout group, give
    the siblings its picture; when it failed, the next sibling in layout order tries."""
    with job.turn:
        group = job.groups.pop(row["id"], None)
    members = list(group["members"]) if group else []
    failed_before = list(group["failed"]) if group else []
    if result["ok"]:
        _finish_item(job, row, result)
        _share_captured_group(job, row, result, members, failed_before)
        return
    if members:
        nxt = members[0]
        job.set_state(row, "queued", result.get("reason"))   # not final: a sibling may serve it
        with job.turn:
            job.deferred[row["id"]] = (row, result)
            job.cls[nxt["id"]] = job.cls.get(row["id"], 1)
            job.groups[nxt["id"]] = {"key": group["key"], "rep": nxt, "members": members[1:],
                                     "failed": failed_before + [(row, result)]}
            job.pending.insert(0, nxt)
            job.turn.notify_all()
        return
    _finish_item(job, row, result)
    for r, res in failed_before:   # every one of the group was tried: each keeps its own reason
        with job.turn:
            job.deferred.pop(r["id"], None)
        _finish_item(job, r, res)


def _picture_lane(job: _PictureJob) -> None:
    try:
        while (row := job.next_row()) is not None:
            name = job.names.get(row["id"]) or row["name"]
            job.set_state(row, "running")
            with _pictures_lock:
                _pictures_current["names"].append(name)
                _pictures["current"] = ", ".join(_pictures_current["names"]) or None
            try:
                try:
                    result = _picture_one(row, job.spares_for(), job.results)
                except Exception as e:  # noqa: BLE001 - one plugin must not end the job
                    result = {"ok": False, "code": "failed", "reason": str(e) or type(e).__name__}
                finally:
                    with _pictures_lock:
                        if name in _pictures_current["names"]:
                            _pictures_current["names"].remove(name)
                        _pictures["current"] = ", ".join(_pictures_current["names"]) or None
                if result is None:
                    job.set_state(row, "skipped", "Stopped.")
                    return  # cancelled
                _after_capture(job, row, result)
            finally:
                job.release(row)
    finally:
        with job.turn:
            job.active -= 1
            end = job.should_end()
            job.turn.notify_all()
        if end:
            _end_job(job)


def _end_job(job: _PictureJob) -> None:
    cancelled = _pictures["cancelled"]
    with job.turn:
        left = list(job.deferred.values())   # failed representatives whose siblings never got a turn
        job.deferred.clear()
    for row, result in left:
        _finish_item(job, row, result)
    with _pictures_lock:
        for item in _pictures["items"]:
            if item["state"] in ("queued", "running"):
                item["state"], item["error"] = "skipped", "Stopped."
        # Stopping also finishes queued items; keep the headline counts consistent with the items.
        _pictures["ok"] = sum(i["state"] == "done" for i in _pictures["items"])
        _pictures["failed"] = sum(i["state"] == "failed" for i in _pictures["items"])
        _pictures["skipped"] = sum(i["state"] == "skipped" for i in _pictures["items"])
        _pictures["done"] = _pictures["ok"] + _pictures["failed"] + _pictures["skipped"]
    if job._spares is not None:
        job._spares.close()
    _log_picture_timings(job.outcomes, time.monotonic() - job.started, job.capacity['lanes'])
    job.writer.finish(job.snapshot_items(), "stopped" if cancelled else "done")
    with _pictures_lock:
        _pictures.update(running=False, current=None,
                         finished_at=datetime.datetime.now().isoformat(timespec="seconds"))


def pictures_start(rows, label=lambda r: r["name"], on_saved=None,
                   replace: bool = False, share_layouts: bool = True) -> dict:
    """Captures the editors of `rows` (catalog rows) in the background, within a CPU/RAM budget (see
    above), and returns the job's state. While a job runs, the plugins not already in it are added to
    it (enqueue; PicturesBusy when it is being stopped). Each capture goes to a temp file and replaces
    the plugin's picture only when it succeeded. With `share_layouts`, one capture serves the Mono /
    Stereo / Mono-Stereo components of a Waves plugin. `replace` only describes the job (the caller
    decides which rows are eligible). `on_saved(row)` runs after each picture is saved."""
    global _capture_job
    rows = [row for row in rows if row["format"] in HOSTABLE_FORMATS]
    classes = _picture_classes(rows)
    while True:
        created = False
        with _pictures_lock:
            running = _pictures["running"] and _capture_job is not None
            if running and _pictures["cancelled"]:
                raise PicturesBusy("The capture is stopping; try again in a moment.")
            if running:
                job = _capture_job
            else:
                job, started_at, created = _new_picture_job(replace, share_layouts, on_saved)
        with job.turn:
            retry, end = _enqueue_picture_job(job, rows, label, classes, share_layouts, created, started_at if created else None)
        if retry:
            time.sleep(0.01)   # the job is just finishing; the next round starts a new one
            continue
        if end:
            _end_job(job)
        elif not created:
            job.writer.maybe(job.snapshot_items)
        return pictures_status()


pictures_enqueue = pictures_start


def state(plugin_id: int) -> dict:
    s = _sessions.get(plugin_id)
    if s:
        return s.snapshot()
    return {**_CLOSED, "tempo_bpm": _tempo_memory.get(plugin_id, tempo_hint.DEFAULT_BPM)}


def _no_instrument(s: _Session) -> None:
    if s.snapshot()["is_instrument"]:
        raise HostError("this is an instrument: it has no audio input to play through")


def play(plugin_id: int, source: str, start_s: float = 0, audio: dict | None = None, envelope=None,
         loop=None, dry: bool = False, until=None, mix=None) -> dict:
    """Plays the audio file `source` through the plugin from `start_s` (the
    source becomes 'file'; browser audio stops being routed). `audio` is
    {device, samplerate, blocksize}, read from the settings by the caller.
    The Audio tab adds its edits (`envelope`, host_worker.envelope_gain), a
    `loop` [start_s, end_s], or `dry` (its recording: no plugin, no gains);
    `until` [start_s, end_s]: a selection played once (it ends at end_s);
    `mix` {path, source, recording}: its recording plays along, into the plugin."""
    s = _open_session(plugin_id)
    _no_instrument(s)  # (dry too: playing a file would stop the instrument's sound)
    source = (source or "").strip().strip('"')
    try:
        host_worker.check_source(source)
    except ValueError as e:
        raise HostError(f"Can't play that: {e}.") from None
    with s.lock:
        s.state["error"] = None
    # The worker answers once playing has started (or failed).
    s.command("play", timeout=15, source=source, start_s=max(0.0, float(start_s or 0)), envelope=envelope or [],
              loop=loop, dry=bool(dry), until=until, mix=mix, **(audio or {}))
    return state(plugin_id)


def set_mix(plugin_id: int, source: float | None, recording: float | None) -> dict:
    """The gains of the file and of its recording playing along (the M buttons)."""
    s = _open_session(plugin_id)
    s.command("mix", source=source, recording=recording)
    return state(plugin_id)


def set_loop(plugin_id: int, loop) -> dict:
    """Loops [start_s, end_s] of the file playing (None: no loop)."""
    s = _open_session(plugin_id)
    s.command("loop", range=loop)
    with s.lock:
        s.state["loop"] = list(loop) if loop else None
    return state(plugin_id)


def set_envelope(source: str, envelope: list) -> None:
    """The Audio tab's edits changed: an open plugin playing `source` hears them at once."""
    for s in _open_sessions():
        snap = s.snapshot()
        if snap["playing"] and not snap["dry"] and (snap["source"] or "").lower() == source.lower():
            try:
                s.send("edit", envelope=envelope)
            except HostError:
                pass


def record(plugin_id: int, on: bool, path: str | None = None, duration_s: float | None = None) -> dict:
    """Arms (or disarms) the Audio tab's recording: while the file plays through
    the plugin, what comes out is written to `path` (host_worker._Recorder)."""
    s = _open_session(plugin_id)
    if on:
        _no_instrument(s)
        s.command("record", on=True, path=path, duration_s=duration_s)
    else:
        s.command("record", on=False)
    return state(plugin_id)


def recording_sessions() -> bool:
    """A worker has the recording armed (its file may be open)."""
    return any(s.snapshot()["recording"] for s in _open_sessions())


def stop_dry() -> None:
    """Stops the Audio tab's recording playing (back, or along with the file) before its
    file is deleted or replaced."""
    for s in _open_sessions():
        snap = s.snapshot()
        if (snap["dry"] or snap["mix"]) and snap["playing"]:
            try:
                s.command("stop")
            except HostError:
                pass


def _record_news(news: dict) -> None:
    if _providers["record_tap"]:
        try:
            _providers["record_tap"](news)
        except Exception:  # noqa: BLE001 - the waveform must never break a session
            pass


def set_source(plugin_id: int, kind: str | None, audio: dict | None = None) -> dict:
    """'browser': the in-app browser's audio plays through the plugin (file
    playback stops). 'file': browser audio stops; a file plays on play().
    None: everything stops."""
    s = _open_session(plugin_id)
    audio = audio or {}
    if kind == "browser":
        _no_instrument(s)
        with s.lock:
            s.state["error"] = None
        from app import browser_audio
        live_rate = browser_audio.active_rate() or int(audio.get("samplerate") or 48000)
        s.command("live", timeout=10, on=True, rate=live_rate, **audio)
        page_playing = browser_audio.active_playing()  # the page may be paused right now
        if page_playing is False:
            s.send("transport", playing=False)
    elif kind == "file":
        s.command("live", on=False)
        with s.lock:
            s.state.update(source_kind="file", live=None)
    else:
        s.command("stop")
        with s.lock:
            s.state.update(source_kind=None, live=None, error=None)
    _changed()
    return state(plugin_id)


def set_tempo(plugin_id: int, bpm) -> float:
    """The host tempo (BPM) the plugin is given, kept for this plugin (also after it is closed and opened again).
    Returns the clamped value; HostError if `bpm` is not a number."""
    value = tempo_hint.clamp_bpm(bpm)
    if value is None:
        raise HostError("the tempo must be a number")
    with _sessions_lock:
        _tempo_memory[plugin_id] = value
    s = _session(plugin_id)
    if s is not None:
        s.set_tempo(value)
    return value


def set_signal(plugin_id: int, patch, on: bool, audio: dict) -> dict:
    """Continuous generated input; subsequent patches update the running DSP bank."""
    s = _open_session(plugin_id)
    _no_instrument(s)
    if s.snapshot().get('editor_only'):
        raise HostError('This editor does not process audio.')
    s.command('signal', timeout=12, on=bool(on), patch=patch, **audio)
    _changed()
    return state(plugin_id)


def pause(plugin_id: int) -> dict:
    _open_session(plugin_id).command("pause")
    return state(plugin_id)


def resume(plugin_id: int) -> dict:
    _open_session(plugin_id).command("resume")
    return state(plugin_id)


def seek(plugin_id: int, seconds: float) -> dict:
    s = _open_session(plugin_id)
    if not s.snapshot()["playing"]:
        raise HostError("nothing is playing; press Play first")
    s.command("seek", seconds=max(0.0, float(seconds)))
    return state(plugin_id)


def stop(plugin_id: int) -> dict:
    """Stops whatever plays (a file or the browser's audio)."""
    s = _session(plugin_id)
    if s and s.snapshot()["state"] == "open":
        s.command("stop")
        with s.lock:
            # A stopped player has nothing left to explain.
            s.state.update(source_kind=None, live=None, error=None)
        _changed()
    return state(plugin_id)


def bypass(plugin_id: int, on: bool) -> dict:
    """Dry signal (the plugin keeps processing, unheard). Kept for later plays too."""
    _open_session(plugin_id).command("bypass", on=bool(on))
    return state(plugin_id)


# ---------- IN / OUT gains and Auto-Balance (the frame's knobs) ----------

GAINS_FILE = HOSTING_DIR / "gains.json"
_GAIN_DEFAULT = {"in_db": 0.0, "out_db": 0.0, "auto_balance": False}


def saved_gain(host_path: str) -> dict:
    """{in_db, out_db, auto_balance} last set for this plugin (defaults: 0 dB, off)."""
    try:
        with open(GAINS_FILE, encoding="utf-8") as f:
            entry = json.load(f).get(host_path.lower()) or {}
    except (OSError, ValueError):
        entry = {}
    return {**_GAIN_DEFAULT, **{k: entry[k] for k in _GAIN_DEFAULT if k in entry}}


def set_gain(plugin_id: int, in_db: float | None = None, out_db: float | None = None,
             auto_balance: bool | None = None) -> dict:
    """Changes the open plugin's IN / OUT gain (dB, -60 = silence .. +12) or
    Auto-Balance for this open session."""
    s = _open_session(plugin_id)
    fields = {k: v for k, v in (("in_db", in_db), ("out_db", out_db), ("auto_balance", auto_balance)) if v is not None}
    for k in ("in_db", "out_db"):
        if k in fields:
            fields[k] = max(host_worker.GAIN_MIN_DB, min(host_worker.GAIN_MAX_DB, float(fields[k])))
    s.command("gain", timeout=5, **fields)
    return state(plugin_id)


# ---------- MIDI and instruments ----------

def send_midi(plugin_id: int, events: list) -> None:
    """MIDI from the Playground's keyboard: [[status, data1, data2], ...]
    channel messages, sent without waiting for the worker (a note must not
    wait for a round trip)."""
    s = _open_session(plugin_id)
    if not s.snapshot()["accepts_midi"]:
        raise HostError("this plugin doesn't take MIDI")
    s.send("midi", events=events)


def panic(plugin_id: int) -> dict:
    """All notes off (and sustain off, all sound off) on every channel."""
    _open_session(plugin_id).command("panic")
    return state(plugin_id)


def set_sound(plugin_id: int, on: bool) -> dict:
    """An instrument's sound on (with the current audio settings) or off."""
    s = _open_session(plugin_id)
    if not s.snapshot()["is_instrument"]:
        raise HostError("only an instrument's sound can be turned on or off")
    if on:
        s.start_sound()
    else:
        s.command("instrument", on=False)
    return state(plugin_id)


def _release_midi() -> None:
    """The toolbar's MIDI monitor closes the inputs it watches (a worker opens them next)."""
    if _providers["midi_release"]:
        try:
            _providers["midi_release"]()
        except Exception:  # noqa: BLE001
            pass


def sessions_busy() -> bool:
    """A plugin session exists (loading or open): its worker owns the MIDI inputs."""
    return any(s.alive() and not s.snapshot().get("editor_only") for s in tuple(_sessions.values()))


def _open_sessions() -> list:
    return [s for s in list(_sessions.values()) if s.alive() and s.snapshot()["state"] == "open"
            and not s.snapshot().get("editor_only")]


_audio_apply_lock = threading.Lock()  # one reconfigure pass at a time
_audio_req_cond = threading.Condition()
_audio_req_seq = 0
_audio_applied = None  # the audio dict of the last completed pass
AUDIO_DEBOUNCE_S = 0.3


def request_audio_settings() -> None:
    """Starts a background apply_audio_settings pass (debounced, latest-wins, serialised)."""
    threading.Thread(target=apply_audio_settings, daemon=True).start()


def apply_audio_settings() -> None:
    """The audio settings changed: whatever plays in the open plugin restarts
    with them now (a file from where it is). Debounced + coalesced + serialised; a no-op if unchanged."""
    global _audio_req_seq
    with _audio_req_cond:
        _audio_req_seq += 1
        my_seq = _audio_req_seq
        _audio_req_cond.notify_all()
        if AUDIO_DEBOUNCE_S > 0:
            _audio_req_cond.wait_for(lambda: _audio_req_seq != my_seq, timeout=AUDIO_DEBOUNCE_S)
            if _audio_req_seq != my_seq:
                return  # superseded during debounce: the newer thread applies the latest settings
    with _audio_apply_lock:
        with _audio_req_cond:
            if _audio_req_seq != my_seq:
                return  # superseded while waiting for the previous pass to finish
        _apply_audio_settings_locked()


def _apply_audio_settings_locked() -> None:
    global _audio_applied
    audio = _audio_settings()
    if audio == _audio_applied:
        return
    _audio_applied = dict(audio)
    for s in _open_sessions():
        if s.snapshot()["audio"] is not None:
            try:
                s.command("reconfigure", timeout=15, **audio)
            except HostError as e:
                with s.lock:
                    s.state["error"] = str(e)
    from app import browser_direct, signal_live
    try:
        signal_live.reconfigure(audio)
    except (OSError, RuntimeError) as exc:
        logbuf.add('backend', f'Could not reconfigure the live signal: {exc}', 'error')
    browser_direct.reconfigure(audio)
    # The Patcher keeps its own Player (it isn't one of the sessions above), so a setting change
    # (the buffer size, say) has to be pushed to it explicitly or it silently keeps running on
    # the old one until the patch is reloaded or reselected.
    from app import patcher_service
    engine = patcher_service.active_engine()
    if engine is not None:
        try:
            engine.reconfigure_audio()
        except Exception as exc:  # noqa: BLE001
            logbuf.add('backend', f'Could not reconfigure the Patcher: {exc}', 'error')


def apply_midi_settings() -> None:
    """The MIDI settings changed: the open plugin's inputs follow now."""
    midi = _midi_settings()
    from app import patcher_service
    engine = patcher_service.active_engine()
    if engine is not None:
        engine.set_block_pitchbend(midi.get('block_pitchbend', False))
    sessions = _open_sessions()
    if sessions:
        _release_midi()
    for s in sessions:
        try:
            s.command("midi_inputs", timeout=10, inputs=midi["inputs"], channel=midi["channel"],
                      block_pitchbend=midi.get("block_pitchbend", False), reserved=midi.get("reserved", []))
        except HostError:
            pass
        if "output" in midi:
            try:
                s.command("midi_output", timeout=10, port=midi.get("output") or "")
            except HostError:
                pass


def test_tone() -> dict | None:
    """Configuration's Test while the open plugin plays: the tone is mixed into
    its sound (it holds the device). Returns that stream's info, or None when
    nothing plays (then the device is free for a test of its own)."""
    for s in _open_sessions():
        if s.snapshot()["audio"] is None:
            continue
        try:
            s.command("tone", timeout=5)
        except HostError:
            continue
        return s.snapshot()["audio"]
    return None


def open_midi_inputs() -> dict | None:
    """What the open plugin's worker has opened ({open, failed, available}), if any."""
    for s in _open_sessions():
        midi = s.snapshot()["midi"]
        if midi and midi.get("inputs") is not None:
            return midi["inputs"]
    return None


def browser_target() -> tuple[int, str, int] | None:
    """Where the browser's audio goes: (port, key, rate) of the open plugin's
    live input while its source is the browser (or an open instrument's backing mix)."""
    for s in list(_sessions.values()):
        if not s.alive():
            continue
        with s.lock:
            st = s.state
            if st["state"] != "open" or not (s.live_port and s.live_key):
                continue
            if st["source_kind"] == "browser" and st["live"] is not None:
                return s.live_port, s.live_key, int(st["live"].get("rate") or 48000)
            if st["source_kind"] == "instrument" and st["audio"] is not None:
                return s.live_port, s.live_key, int((st["audio"].get("rate")) or 48000)
    return None


def active_tap() -> tuple[str, str] | None:
    """(ring file, plugin name) of the open plugin's analysis ring, else None
    (app/analysis_tap.py picks the ring to read from it)."""
    for s in list(_sessions.values()):
        if not s.alive() or not s.tap_path:
            continue
        with s.lock:
            st = s.state
            if st["state"] == "open":
                return s.tap_path, st.get("plugin_name") or s.label or Path(s.host_path).stem
    return None


# ---------- capture ----------

def _pictures_dir() -> Path:
    """The user's Pictures folder (follows a redirected/OneDrive one), else %USERPROFILE%\\Pictures."""
    return known_folder("{33E28130-4E1E-4676-835A-98395C3BC3BB}", "Pictures")


def known_folder(folder_guid: str, fallback: str) -> Path:
    """A Windows known folder (a FOLDERID_* GUID; follows a redirected/OneDrive
    one), else %USERPROFILE%\\<fallback>."""
    class GUID(ctypes.Structure):
        _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort), ("d3", ctypes.c_ushort),
                    ("d4", ctypes.c_ubyte * 8)]

    folder_id = GUID.from_buffer_copy(uuid.UUID(folder_guid).bytes_le)
    path = ctypes.c_wchar_p()
    try:
        shell32 = ctypes.WinDLL("shell32")
        shell32.SHGetKnownFolderPath.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE,
                                                 ctypes.POINTER(ctypes.c_wchar_p)]
        if shell32.SHGetKnownFolderPath(ctypes.byref(folder_id), 0, None, ctypes.byref(path)) == 0 and path.value:
            found = Path(path.value)
            ctypes.windll.ole32.CoTaskMemFree(path)
            return found
    except OSError:
        pass
    return Path(os.environ.get("USERPROFILE") or Path.home()) / fallback


_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def safe_file_name(name: str) -> str:
    """`name` usable as a Windows file name (no reserved characters or names)."""
    cleaned = _UNSAFE_NAME.sub(" ", name or "").strip().rstrip(". ")
    cleaned = re.sub(r"\s+", " ", cleaned)[:100].rstrip(". ") or "Plugin"
    if cleaned.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                                         *(f"LPT{i}" for i in range(1, 10))}:
        cleaned = f"_{cleaned}"
    return cleaned


def _capture_to(s: _Session, path: str) -> None:
    before = os.path.getmtime(path) if os.path.exists(path) else None
    s.command("capture", timeout=15, path=path)
    if not os.path.exists(path) or os.path.getmtime(path) == before:
        raise HostError("capturing the editor timed out")


def capture(plugin_id: int, host_path: str, name: str, target: str = "picture",
            dest: str | None = None) -> str | None:
    """Screenshots the editor. 'picture': the plugin's picture (keyed by path; `dest` captures to that
    file instead, for the caller to install with pictures.set_picture);
    'file': a new PNG in Pictures\\VEXT; 'clipboard': copied as an image.
    Returns the PNG's path (None for the clipboard)."""
    return _capture_session(_loaded_session(plugin_id), host_path, name, target, dest)


def _capture_session(s: _Session, host_path: str, name: str, target: str, dest: str | None = None):
    if target not in CAPTURE_TARGETS:
        raise HostError(f"target must be one of: {', '.join(CAPTURE_TARGETS)}")
    if target == "picture":
        path = dest or image_path(host_path)
    elif target == "file":
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H-%M-%S")
        folder = _pictures_dir() / "VEXT"
        path = str(folder / f"{safe_file_name(name)} {stamp}.png")
        for n in itertools.count(2):  # two captures within the same second
            if not os.path.exists(path):
                break
            path = str(folder / f"{safe_file_name(name)} {stamp} ({n}).png")
    else:
        path = os.path.join(tempfile.gettempdir(), f"vext-capture-{uuid.uuid4().hex}.png")
    _capture_to(s, path)
    if target != "clipboard":
        return path
    try:
        copy_image_to_clipboard(path)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return None


# ---------- clipboard ----------

def copy_image_to_clipboard(png_path: str) -> None:
    """Puts the PNG on the Windows clipboard as CF_DIB (what every app pastes),
    plus the registered "PNG" format (lossless, for apps that prefer it)."""
    from PIL import Image

    with Image.open(png_path) as image:
        bmp = io.BytesIO()
        image.convert("RGB").save(bmp, "BMP")
    dib = bmp.getvalue()[14:]  # CF_DIB = the BMP file without its BITMAPFILEHEADER
    with open(png_path, "rb") as f:
        png = f.read()

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterClipboardFormatW.restype = wintypes.UINT
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    GMEM_MOVEABLE, CF_DIB = 0x0002, 8

    def put(fmt: int, data: bytes) -> bool:
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            return False
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            kernel32.GlobalFree(handle)
            return False
        ctypes.memmove(pointer, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(fmt, handle):
            kernel32.GlobalFree(handle)  # still ours: the clipboard didn't take it
            return False
        return True  # owned by the clipboard now

    for _attempt in range(20):  # another app may hold the clipboard for a moment
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        raise HostError("the clipboard is busy; try again")
    try:
        user32.EmptyClipboard()
        if not put(CF_DIB, dib):
            raise HostError(f"couldn't copy the image (error {ctypes.get_last_error()})")
        png_format = user32.RegisterClipboardFormatW("PNG")
        if png_format:
            put(png_format, png)
    finally:
        user32.CloseClipboard()


# ---------- closing ----------

def close(plugin_id: int) -> None:
    with _sessions_lock:
        s = _sessions.pop(plugin_id, None)
    if s and s.alive():
        s.closing = True
        try:
            s.proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
            s.proc.stdin.flush()
            s.proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            kill_tree(s.proc)
    if s:
        _changed()


def close_all() -> None:
    for pid in list(_sessions):
        close(pid)
    check_cancel()
    pictures_cancel()
    stop_standby()


# ---------- audio output devices ----------

_devices_lock = host_worker.PORTAUDIO_LOCK  # shared with app/audio_setup.py


def audio_devices() -> list[dict]:
    """Output devices the worker can play to (see host_worker.output_devices).
    PortAudio only sees the devices present when it starts, so it restarts
    here each time: a device plugged in since shows up."""
    import sounddevice as sd

    with _devices_lock:
        try:
            sd._terminate()
            sd._initialize()
        except Exception:  # noqa: BLE001 - a stale list beats no list
            pass
        return host_worker.output_devices(sd)


atexit.register(close_all)


def set_browser_rate(rate: int) -> None:
    """Updates the incoming browser sample rate on any active browser-source live session."""
    rate = int(rate or 48000)
    def apply():
        audio = _audio_settings()
        for session in _open_sessions():
            snap = session.snapshot()
            if snap.get("source_kind") == "browser" and int((snap.get("live") or {}).get("rate") or 0) != rate:
                try:
                    session.command("live", timeout=10, on=True, rate=rate, **audio)
                except HostError:
                    pass
            elif snap.get("source_kind") == "instrument":
                try:
                    session.send("live_rate", rate=rate)
                except HostError:
                    pass
        from app import browser_direct, patcher_service
        browser_direct.set_rate(rate)
        engine = patcher_service.active_engine()
        if engine is not None and engine.source == "browser" and engine.player._mode == "live":
            if int(getattr(engine.player, "_live_rate", 0) or 0) != rate:
                try:
                    engine.player.live(audio, rate)
                except Exception:  # noqa: BLE001
                    pass
    threading.Thread(target=apply, daemon=True).start()


def browser_transport(playing, position):
    for session in _open_sessions():
        if session.snapshot().get("source_kind") == "browser":
            try:
                session.send("transport", playing=bool(playing),
                             **({"position": max(0.0, float(position))} if position is not None else {}))
            except HostError:
                pass


class GraphPluginProxy:
    """Independent worker and bounded shared-buffer RPC for one graph instance."""
    DEFAULT_MAX_TIMEOUTS = 5

    def __init__(self, instance_id, host_path, fmt, name=None, max_frames=4096, timeout=0.25):
        import mmap
        import tempfile
        self.instance_id = int(instance_id)
        self.max_frames = int(max_frames)
        if not 0 < self.max_frames <= 262144:
            raise ValueError('invalid graph buffer size')
        path, args = launch_target(host_path, fmt, name)
        fd, self._path = tempfile.mkstemp(prefix='vext-graph-', suffix='.bin')
        try:
            os.ftruncate(fd, self.max_frames * 16)
            self._mapping = mmap.mmap(fd, self.max_frames * 16)
        finally:
            os.close(fd)
        self._lock = threading.Lock()
        self._seq = 0
        self._close_lock = threading.Lock()
        self._close_requested = threading.Event()
        self._closed_event = threading.Event()
        self._close_thread = None
        self._attached = False
        self._failed = False
        self._closed = False
        self._timeouts = 0
        self.max_timeouts = self.DEFAULT_MAX_TIMEOUTS
        self.timeout = timeout
        self.latency_samples = 0
        try:
            self.session = _Session(host_path, (path, [*args, '--hidden', '--graph']))
            self.session.label = name
        except BaseException:
            self._mapping.close()
            os.unlink(self._path)
            raise

    def snapshot(self):
        return {**self.session.snapshot(), 'instance_id': self.instance_id}

    def host_state(self):
        return self.snapshot()

    def capture(self, target='picture', dest=None):
        with self._lock:
            self._ready()
            return _capture_session(self.session, self.session.host_path, self.session.label or 'Plugin', target, dest)

    def prepare(self):
        """Load and warm the worker outside the real-time render callback."""
        import numpy as np
        with self._lock:
            self._ready()
        # JUCE can activate on its first block and needs its editor ready
        # first; initialization can take much longer than an ordinary block.
        deadline = time.monotonic() + 15
        while not self.session.snapshot().get('editor_hwnd') and self.session.alive() and time.monotonic() < deadline:
            if self._close_requested.wait(0.02):
                raise HostError(GRAPH_WORKER_UNAVAILABLE)
        if self._close_requested.is_set():
            raise HostError(GRAPH_WORKER_UNAVAILABLE)
        if not self.session.snapshot().get('editor_hwnd'):
            raise HostError('graph plugin editor did not become ready')
        old_timeout, old_max = self.timeout, self.max_timeouts
        try:
            self.timeout = max(old_timeout, 10.0)
            self.max_timeouts = 1
            self.process(np.zeros((2, min(128, self.max_frames)), dtype=np.float32), [], 48000)
        finally:
            self.timeout = old_timeout
            self.max_timeouts = old_max
        return self.snapshot()

    def _ready(self):
        if self._close_requested.is_set() or self._closed or self._failed:
            raise HostError(GRAPH_WORKER_UNAVAILABLE)
        if not self._attached:
            deadline = time.monotonic() + LOAD_TIMEOUT_S
            while not self.session._loaded and self.session.alive() and time.monotonic() < deadline:
                if self._close_requested.wait(0.01):
                    raise HostError(GRAPH_WORKER_UNAVAILABLE)
            if self._close_requested.is_set():
                raise HostError(GRAPH_WORKER_UNAVAILABLE)
            if not self.session._loaded:
                raise HostError('graph plugin did not finish loading')
            self.session.command('graph_attach', timeout=5, strict=True, name=self._path, max_frames=self.max_frames)
            self._attached = True

    def _block_timeout(self, frames, rate):
        block_s = frames / max(1, int(rate))
        return max(self.timeout, block_s * 3.0 + min(self.timeout, 0.25))

    def _is_timeout_error(self, exc):
        if not self.session.alive():
            return False
        if isinstance(exc, TimeoutError):
            return True
        return isinstance(exc, HostError) and 'timed out' in str(exc).lower()

    @staticmethod
    def _encode_events(events):
        encoded = []
        for event in events or ():
            if isinstance(event, dict):
                encoded.append({'offset': int(event['offset']), 'data': list(event['data'])})
            else:
                encoded.append({'offset': int(event[0]), 'data': list(event[1])})
        return encoded

    def _handle_process_error(self, exc, frames):
        import numpy as np
        if self._is_timeout_error(exc):
            self._timeouts += 1
            if self._timeouts < self.max_timeouts:
                return np.zeros((2, frames), dtype=np.float32)
        self._failed = True
        threading.Thread(target=kill_tree, args=(self.session.proc,), daemon=True).start()
        raise exc

    def set_transport(self, transport):
        """The Patcher's master tempo (bpm) and play state, sent now rather than with the next block (the worker
        keeps what it was last given and skips unchanged values). Engine.broadcast_transport calls it."""
        if not self._attached or self._close_requested.is_set() or self._failed:
            return
        self.session.command('graph_transport', timeout=5, strict=True, transport=transport)

    def process(self, audio, events, rate, transport=None):
        import numpy as np
        block = np.asarray(audio, dtype=np.float32)
        if block.ndim != 2 or block.shape[0] != 2 or not 0 < block.shape[1] <= self.max_frames:
            raise ValueError('expected a stereo planar graph block within max_frames')
        if not self._lock.acquire(blocking=False):
            raise HostError('graph plugin is busy with another operation')
        try:
            if not self._attached:
                raise HostError("graph plugin is not prepared")
            self._ready()
            frames = block.shape[1]
            source = np.ndarray((2, self.max_frames), dtype=np.float32, buffer=self._mapping, offset=0)
            source[:, :frames] = block
            del source
            self._seq += 1
            try:
                result = self.session.command(
                    'graph_process', timeout=self._block_timeout(frames, rate), strict=True,
                    seq=self._seq, frames=frames, rate=int(rate),
                    events=self._encode_events(events), transport=transport or {})
                if not result or result.get('seq') != self._seq:
                    raise HostError('invalid graph worker sequence')
                self._timeouts = 0
                self.latency_samples = int(result.get('latency_samples') or 0)
                output = np.ndarray((2, self.max_frames), dtype=np.float32, buffer=self._mapping,
                                    offset=self.max_frames * 8)
                return output[:, :frames].copy()
            except Exception as exc:
                return self._handle_process_error(exc, frames)
        finally:
            self._lock.release()

    def healthy(self):
        """False once the worker has crashed, timed out or been told to close.
        The engine polls this to notice a dead node and reopen it, instead of
        leaving every future render/state-save failing against it forever."""
        return not (self._closed or self._failed or self._close_requested.is_set()) and self.session.alive()

    def close(self):
        # Cancellation must not wait for a slow load or a blocked worker RPC.
        # Cleanup owns the mapping only after the current operation releases it.
        with self._close_lock:
            if self._close_requested.is_set():
                return
            self._close_requested.set()
            self.session.closing = True
            self._close_thread = threading.Thread(target=self._finish_close, daemon=True)
            self._close_thread.start()

    def wait_closed(self, timeout=2.0):
        """Wait up to timeout seconds for worker termination and shared buffer cleanup."""
        return self._closed_event.wait(timeout)

    def _finish_close(self):
        try:
            if self.session.alive():
                kill_tree(self.session.proc, immediate=True)
            with self._lock:
                if self._closed:
                    return
                self._mapping.close()
                for attempt in range(50):
                    try:
                        os.unlink(self._path)
                        break
                    except FileNotFoundError:
                        break
                    except PermissionError:
                        if attempt < 49:
                            time.sleep(.1)  # Windows may still be releasing the worker's mapping.
                self._closed = True
        finally:
            self._closed_event.set()


def open_graph_instance(instance_id, host_path, fmt, name=None, max_frames=4096):
    return GraphPluginProxy(instance_id, host_path, fmt, name, max_frames)


def _new_picture_job(replace, share_layouts, on_saved):
    global _capture_job
    from app import metadata_jobs
    job_id = f"c{max(_capture_counter[0], metadata_jobs.next_counter(_db_path(), 'c')) + 1}"
    _capture_counter[0] = int(job_id[1:])
    options = {"replace": bool(replace), "share_layouts": bool(share_layouts)}
    started_at = datetime.datetime.now().isoformat(timespec="seconds")
    job = _capture_job = _PictureJob(job_id, on_saved,
                                     metadata_jobs.JobWriter(_db_path(), job_id))
    options['concurrency'] = job.capacity['lanes']
    options['capacity'] = job.capacity
    _pictures.update(running=True, total=0, done=0, ok=0, failed=0, skipped=0, current=None,
                     cancelled=False, started_at=started_at, finished_at=None, results=[],
                     id=job_id, verb="recapture" if replace else "capture", options=options,
                     items=[])
    _pictures_current["names"] = []
    created = True
    return job, started_at, created


def _share_captured_group(job, row, result, members, failed_before):
    source = "vst3-snapshot" if result.get("method") == "vst3-snapshot" else "auto-capture"
    for sibling in members + [r for r, _ in failed_before]:
        state, error = _share_picture(row, sibling, source)
        with job.turn:
            job.deferred.pop(sibling["id"], None)
        shared = {"ok": state != "failed", "code": None if state != "failed" else "failed",
                  "reason": error if state == "failed" else None, "method": "layout"}
        _finish_item(job, sibling, shared, skipped=error if state == "skipped" else None)


def _record_finished_picture(skipped, ok, row, result, job):
    if skipped is None:
        if ok:
            _record_picture(row["host_path"], ok=True, method=result.get("method"), vendor=_vendor_key(row),
                            timings=result.get("timings"))
            if job.on_saved:
                try:
                    job.on_saved(row)
                except Exception:  # noqa: BLE001
                    pass
        else:
            _record_picture(row["host_path"], ok=False, reason=result.get("reason"), code=result.get("code"),
                            vendor=_vendor_key(row), timings=result.get("timings"))


def _queue_picture_groups(self, found):
    for key, members in found.items():
        members.sort(key=lambda m: m[0])   # stable: the caller's order breaks ties
        ordered = [m[1] for m in members]
        open_group = self.open_groups.get(key)
        if open_group is not None:
            # Its representative hasn't started: one capture serves these too.
            previous = open_group["rep"]
            together = [previous, *open_group["members"], *ordered]
            together.sort(key=lambda r: _layout_group(r)[1])
            rep = together[0]
            open_group["rep"], open_group["members"] = rep, together[1:]
            if rep["id"] != previous["id"]:
                self.pending[self.pending.index(previous)] = rep
                self.groups.pop(previous["id"])
                self.groups[rep["id"]] = open_group
            self.cls[rep["id"]] = min(self.cls[r["id"]] for r in together)
            continue
        rep = ordered[0]
        group = {"key": key, "rep": rep, "members": ordered[1:], "failed": []}
        self.groups[rep["id"]] = group
        if key[0] != "#":
            self.open_groups[key] = group
        self.cls[rep["id"]] = min(self.cls[r["id"]] for r in ordered)
        self.pending.append(rep)


def _finish_capture_worker(finished, job, reusable_ready, proc):
    finished.set()
    memory = memory_reason(job)
    reusable_ready = reusable_ready and not memory and not _pictures['cancelled'] and proc.poll() is None
    if not reusable_ready:
        kill_tree(proc)
    if job and not reusable_ready:
        job.close()
    with _pictures_lock:
        _pictures_current["procs"].discard(proc)
    return memory, reusable_ready


def _read_capture_events(proc, reusable, phase, timings, started, row, observed):
    for line in proc.stdout:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        event = msg.get("event")
        if _capture_event_stops(msg, reusable, observed, proc):
            break
        if event == "loaded":
            _capture_loaded_event(phase, timings, started, row, msg)
        elif event == "error" and observed['result'] is None:
            observed['result'] = _capture_error_event(msg, phase, row)
        elif event == "captured_auto":
            timings["draw_s"] = msg.get("seconds")
            observed['result'] = {"ok": True, "code": None, "reason": None, "method": msg.get("method")}


def _capture_event_stops(msg, reusable, observed, proc):
    if msg.get("event") == 'capture_ready' and reusable:
        observed['reusable_ready'] = bool(observed['result'] and observed['result'].get('ok'))
        return True
    if msg.get("event") == "status" and msg.get("dialog"):
        observed['result'] = {"ok": False, "code": "dialog", "reason": _dialog_reason(msg.get("message") or "")}
        kill_tree(proc)
        return True
    return False


def _capture_loaded_event(phase, timings, started, row, msg):
    phase.update(loaded=True, since=time.monotonic())
    timings.update(loaded_s=round(time.monotonic() - started, 2), load_s=msg.get("load_s"))
    record_result(row["host_path"], ok=True, load_s=msg.get("load_s"))


def _capture_watchdog(finished, proc, phase):
    def watchdog():
        while not finished.wait(0.25) and proc.poll() is None:
            limit = PICTURE_DRAW_TIMEOUT_S if phase["loaded"] else PICTURE_LOAD_TIMEOUT_S
            if time.monotonic() - phase["since"] > limit:
                phase["timed_out"] = True
                kill_tree(proc)
                return
    return watchdog


def _capture_worker(row, spares, path, args):
    reusable = bool(row['format'] == 'WAVES' and _arg(args, '--format') == 'VST3'
                    and spares is not None and hasattr(spares, 'waves_worker') and worker_arch(path) == 'x64')
    shell_reused = False
    if reusable:
        spare, shell_reused = spares.waves_worker(path)
    else:
        spare = spares.take() if spares is not None and worker_arch(path) == "x64" else None
    if spare is not None:
        proc, job = spare
        try:
            proc.stdin.write(json.dumps({"cmd": "load", "path": path, "args": args}) + "\n")
            proc.stdin.flush()
        except (OSError, ValueError):
            kill_tree(proc)
            if job:
                job.close()
            spare = None
            reusable = False
    if spare is None:
        proc, job = _spawn_worker(path, args)
    if spares is not None and not reusable:
        spares.fill()  # the next plugin's worker warms up while this one loads
    return proc, job, spare, reusable, shell_reused


def _log_probe_outcome(outcome, row, proc):
    if not outcome.get("ok"):
        lines = [f"Check failed for {row['name'] or os.path.basename(row['host_path'])}: "
                 f"{outcome['reason']} [{outcome['code']}]",
                 f"  File:      {row['host_path']} ({row['format']})"]
        if describe_exit(proc.returncode):
            lines.append(f"  Exit code: {describe_exit(proc.returncode)}")
        tail = list(_stderr_tails.pop(proc.pid, ()))
        if tail:
            lines.append("  Last worker output:")
            lines += [f"    {t}" for t in tail[-10:]]
        logbuf.add(f"check:{row['name'] or os.path.basename(row['host_path'])}", "\n".join(lines), "warning")
    else:
        _stderr_tails.pop(proc.pid, None)


def _probe_sound_result(result, instrument, rendered, proc, row):
    if result.get("ok") and instrument and not _check["cancelled"]:
        # It loaded; whether it survives playing decides if its sound starts by itself.
        if rendered is None and proc.returncode not in (None, 0, 1):
            record_sound_crash(row["host_path"])
        elif rendered:
            clear_sound_crash(row["host_path"])


def _read_probe_events(proc, observed):
    for line in proc.stdout:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        event = msg.get("event")
        if event == "rendered":
            observed['rendered'] = bool(msg.get("ok"))
        if event == "probed":
            observed['instrument'] = bool(msg.get("is_instrument"))
            observed['result'] = {"ok": True, "load_s": msg.get("load_s")}
        elif event == "error" and not observed['result']:
            observed['result'] = {"ok": False, "code": msg.get("code") or "failed",
                      "reason": (msg.get("message") or "").removeprefix(CANNOT_OPEN_PREFIX)}
        elif event == "status" and msg.get("dialog"):
            observed['dialog'] = msg.get("message")


def _session_reader_closed(self, clean_exit):
    try:
        self.proc.wait(timeout=5)  # the job reports a hit memory limit before the process is gone
    except subprocess.TimeoutExpired:
        pass
    self._drop_tap()
    memory = memory_reason(self.job)
    if self.state.get("recording"):
        _record_news({"on": False, "ended": True})
    with self.lock:
        self.state.update(_ENDED, editor_hidden=False)
        _set_session_exit_error(self, memory, clean_exit)
        self._sound_crash(clean_exit)
        _record_load_failure(self)
        for waiter in self._acks.values():
            waiter["done"].set()
        if self.job:
            self.state["memory"] = {"limit_gb": self.job.limit_gb, "peak_mb": self.job.peak_mb()}
        error = self.state.get("error") if not self.closing else None
        crashed = error is not None and not clean_exit and bool(self.proc.returncode)
        _describe_session_crash(self, crashed, error)
    if error:
        report = self._failure_report(error, clean_exit)
        logbuf.add(self._log_source(), report, "error")
        if crashed:
            threading.Thread(target=self._log_windows_report, args=(self.proc.pid,), daemon=True).start()
    _stderr_tails.pop(self.proc.pid, None)
    if self.job:
        self.job.close()
    _changed()


def _set_session_exit_error(self, memory, clean_exit):
    if memory and not self.closing:
        # Whatever it reported, the cause is the limit: say so.
        self._issue = {"code": "memory", "reason": memory}
        self.state["error"] = f"Can't open this plugin: {memory}." if not self._loaded else (
            f"The plugin stopped: {memory}.")
    elif not clean_exit and not self.closing and not self._issue:
        self.state["error"] = "The plugin host stopped unexpectedly (the plugin may have crashed)."


def _session_loaded_event(self, event, msg):
    if event == "loaded":
        # Only interactive sessions reach this reader; probes and picture captures do not.
        # A worker should emit loaded once, but guard against duplicate events.
        if not getattr(self, "_usage_recorded", False):
            self._usage_recorded = True
            try:
                from app import db
                from app.config import DB_PATH
                with db.connect(DB_PATH) as conn:
                    conn.execute("INSERT INTO plugin_loads (host_path) VALUES (?)", (self.host_path,))
            except Exception as exc:
                logbuf.add(self._log_source(), f"Could not record plugin usage: {exc}", "warning")
        # Recorded now, not at close: the Playground lists it again at once.
        record_result(self.host_path, ok=True, load_s=msg.get("load_s"))
        if not self.graph:
            threading.Thread(target=self._after_load, daemon=True).start()


def _session_result_event(self, s, event, msg, clean_exit):
    if event == "error":
        s["error"] = msg.get("message") or "unknown error"
        self._log_error(s["error"], msg.get("code"))
        if not self._loaded and msg.get("code"):
            reason = (msg.get("message") or "").removeprefix(CANNOT_OPEN_PREFIX)
            self._issue = {"code": msg["code"], "reason": reason}
    elif event == "ack":
        waiter = self._acks.get(msg.get("id"))
        if waiter:
            waiter["error"] = msg.get("error")
            waiter["result"] = msg.get("result")
            waiter["done"].set()
    elif event == "closed":
        clean_exit = True
        s.update(_ENDED)
    return clean_exit


def _session_live_event(self, s, event, msg):
    if event == "live_started":
        s.update(playing=False, paused=False, source_kind="browser", error=None,
                 live={"rate": msg.get("rate"), "out_rate": msg.get("out_rate"), "block": msg.get("block"),
                       "frames_in": 0, "frames_out": 0, "underruns": 0, "dropped": 0, "buffer_ms": 0.0,
                       "latency_ms": None, "peak_in": 0.0, "peak_out": 0.0, "connected": False},
                 message=" ".join(filter(None, ["Playing the browser's audio through the plugin.",
                                                msg.get("note")])))
    elif event == "live":
        if s["live"] is not None:
            s["live"] = {**s["live"], **{k: v for k, v in msg.items() if k != "event"}}
    elif event == "live_stopped":
        s["live"] = None
        if s["source_kind"] == "browser":
            s.update(source_kind=None, message="")
    elif event == "bypass":
        s["bypass"] = bool(msg.get("on"))
    elif event == "mix":
        s["mix"] = bool(msg.get("on"))
    elif event == "hotkey":
        s["space_seq"] = int(msg.get("seq") or 0)
    elif event == "stopped":
        s.update(playing=False, paused=False, mix=False, buffering=False,
                 message="Finished" if msg.get("finished") else "")
        self._set_position(msg)


def _session_playback_event(self, s, event, msg):
    if event == "playing":
        # The note says why playback differs from the settings (device gone, rate refused).
        self._now_playing = " ".join(filter(None, [f"Playing {msg.get('file', '')}.", msg.get("note")]))
        paused = bool(msg.get("paused"))
        s.update(playing=True, paused=paused, duration_s=msg.get("duration_s"), source=msg.get("source"),
                 source_kind="file", live=None, message="Paused" if paused else self._now_playing,
                 error=None, dry=bool(msg.get("dry")), loop=msg.get("loop"), mix=bool(msg.get("mix")),
                 buffering=True)  # the Plugin buffer fills first
        self._set_position(msg)
    elif event == "position":
        self._set_position(msg)
        if msg.get("rec_dirty"):
            _record_news({"dirty": msg["rec_dirty"]})
    elif event == "record":
        s["recording"] = bool(msg.get("on"))
        _record_news({k: v for k, v in msg.items() if k != "event"})
    elif event == "paused":
        s.update(paused=True, message="Paused")
        self._set_position(msg)
    elif event == "resumed":
        s.update(paused=False, message=self._now_playing if s["playing"] else s["message"])
        self._set_position(msg)


def _session_window_event(self, s, event, msg):
    if event == "loaded":
        self._loaded = True
        self.timings.setdefault("loaded", round(time.monotonic() - self.started_at, 3))
        self.live_port, self.live_key = msg.get("live_port"), msg.get("live_key")
        s.update(state="open", is_instrument=msg.get("is_instrument", False), message="", error=None,
                 dialog=False, format=msg.get("format"), plugin_name=msg.get("plugin_name"),
                 load_s=msg.get("load_s"), host_issue=None, no_output=bool(msg.get("no_output")),
                 no_output_note=NO_OUTPUT_NOTE if msg.get("no_output") else None,
                 tempo_hint=tempo_hint.sanitize(msg.get("tempo_hint")))
    elif event == "editor":
        if "editor" not in self.timings and not self.graph:
            ensure_standby(delay=1.0)  # ready for the next plugin, once this one is up
        self.timings.setdefault("editor", round(time.monotonic() - self.started_at, 3))
        s.update(editor_hwnd=msg.get("hwnd"), editor_width=msg.get("width"),
                 editor_height=msg.get("height"))
        if "hidden" in msg and not self.timings.get("revealed"):
            s["editor_hidden"] = bool(msg.get("hidden"))
    elif event == "gain":
        s["gain"] = {k: msg.get(k) for k in ("in_db", "out_db", "auto_balance", "balance_db",
                                             "reduction_db")}
    elif event == "revealed":
        self.timings.setdefault("revealed", round(time.monotonic() - self.started_at, 3))
        s["editor_hidden"] = False
    elif event == "status":
        s["message"] = msg.get("message", "")
        s["dialog"] = bool(msg.get("dialog"))




def _record_load_failure(self):
    if not self._loaded and not self.closing:
        issue = self._issue or {"code": "crashed", "reason": "the plugin crashed while loading"}
        self.state.update(host_issue={**issue, "retry": issue["code"] in RETRY_CODES}, dialog=False)
        record_result(self.host_path, ok=False, **issue)


def _capture_error_event(msg, phase, row):
    code = msg.get("code") or "failed"
    reason = (msg.get("message") or "it failed").removeprefix(CANNOT_OPEN_PREFIX)
    if code == "dialog":
        reason = _dialog_reason(msg.get("message") or "")
    result = {"ok": False, "code": code, "reason": reason}
    if not phase["loaded"] and code not in ("dialog", "blank", "no_editor"):
        record_result(row["host_path"], ok=False, code=code, reason=reason)
    return result


def _enqueue_picture_job(job, rows, label, classes, share_layouts, created, started_at):
    if job.ended:
        retry, end = True, False
    else:
        retry = False
        job.add(rows, label, classes, share_layouts)
        if created:
            job.writer.start("capture", _pictures["verb"], "pictures", None, None, _pictures["options"],
                             job.snapshot_items(), started_at)
        job.spawn_lanes()
        end = job.should_end()
    return retry, end


def _capture_outcome(result, phase, memory, timings):
    if _pictures["cancelled"] and not (result and result["ok"]):
        return None
    if memory:
        return {"ok": False, "code": "memory", "reason": memory, "timings": timings}
    if result is not None:
        return {**result, "timings": timings}
    if phase["timed_out"]:
        return {"ok": False, "code": "timeout", "timings": timings,
                "reason": "its editor didn't draw itself in time" if phase["loaded"]
                else f"it didn't finish loading in {PICTURE_LOAD_TIMEOUT_S} s"}
    return {"ok": False, "code": "crashed", "timings": timings,
            "reason": "the plugin crashed" + ("" if phase["loaded"] else " while loading")}


def _describe_session_crash(self, crashed, error):
    if crashed and error.startswith("The plugin host stopped unexpectedly"):
        # The status line says what kind of crash; the Log has the rest.
        kind = _EXIT_CODES.get((self.proc.returncode or 0) & 0xFFFFFFFF)
        if kind:
            self.state["error"] = f"The plugin host crashed: {kind.split(':')[0]}. Details are in the Log."
