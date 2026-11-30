"""Editor render probe: opens ONE plugin's editor in a real host worker and measures what reaches the SCREEN.

PrintWindow/BitBlt cannot see Chromium / DirectComposition surfaces (Waves web-view UIs such as Sync Vx), so
this grabs the editor's client rect from the screen (PIL.ImageGrab; DWM composes DComp content). The window
is made topmost (no activation) first. Run it from the repo root; a plugin window shows for a few seconds.

Variants (how the editor is opened, as in VEXT):
  --variant standalone   no --hidden: the worker shows its own window at once (no cloak hold, no kick)
  --variant hidden       --hidden (cloaked hold), then the frame-less "reveal" after --reveal-after s
                         (the VEXT-frame-like flow; uncloak + child-presenter kick)
  --no-kick              with hidden: VEXT_DEV_NO_KICK=1 (host_worker skips restart_child_presenters)
  --precloak 0|1         with hidden: force the editor window's DWM cloak at creation (before the plugin attaches)
  --hold-off cloak       with hidden: the hold only pretends to cloak (VEXT_DEV_HOLD_OFF=cloak)

Examples:
  python tools/dev/editor_probe.py --shell "<WaveShell.vst3>" --waves "Sync Vx" --cache <dir with shell-names.json> \\
      --variant hidden --no-kick --screenshot out.png
  python tools/dev/editor_probe.py --plugin "<some.vst3>" --variant standalone --screenshot out.png

Safety: set VEXT_ROOT to a throwaway directory (done here when unset); the worker is killed (whole tree) at
the end and on any error, and a hard --timeout bounds the run. Nothing is typed or clicked.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _dpi_aware() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        pass


def screen_grab(hwnd: int, out_png: str | None) -> tuple[float, tuple[int, int, int, int]]:
    """Percent of non-black pixels of the window's client rect, taken from the screen."""
    from PIL import ImageGrab

    user32 = ctypes.windll.user32
    user32.SetWindowPos(wintypes.HWND(hwnd), wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)  # TOPMOST, no move/size/activate
    time.sleep(0.5)
    rect = wintypes.RECT()
    user32.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(rect))
    origin = wintypes.POINT(0, 0)
    user32.ClientToScreen(wintypes.HWND(hwnd), ctypes.byref(origin))
    box = (origin.x, origin.y, origin.x + rect.right, origin.y + rect.bottom)
    image = ImageGrab.grab(bbox=box, all_screens=True).convert("RGB")
    if out_png:
        image.save(out_png)
    data = image.tobytes()
    total = len(data) // 3
    nonblack = sum(1 for i in range(0, len(data), 3 * 7)  # every 7th pixel is plenty
                   if max(data[i], data[i + 1], data[i + 2]) > 8)
    sampled = len(range(0, len(data), 3 * 7))
    return (100.0 * nonblack / sampled if total else 0.0), box


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plugin", help="plugin file to open (VST3/VST2/CLAP)")
    ap.add_argument("--shell", help="Waves shell file (use with --waves)")
    ap.add_argument("--waves", help="Waves plugin name inside the shell, e.g. 'Sync Vx'")
    ap.add_argument("--waves-shells", default="", help="other shells, | separated")
    ap.add_argument("--cache", help="folder with a COPY of shell-names.json")
    ap.add_argument("--variant", choices=("standalone", "hidden"), default="standalone")
    ap.add_argument("--no-kick", action="store_true", help="hidden: skip restart_child_presenters")
    ap.add_argument("--hold-off", default="", help="hidden: dev switch, 'cloak' = the hold pretends to cloak")
    ap.add_argument("--precloak", choices=("0", "1"), help="hidden: force the editor window's cloak-at-creation on/off "
                    "(default: off for Waves shells, on otherwise)")
    ap.add_argument("--reveal-after", type=float, default=2.0, help="hidden: seconds after the editor appears")
    ap.add_argument("--settle", type=float, default=5.0, help="seconds to wait before the screen grab")
    ap.add_argument("--screenshot", help="PNG path for the screen grab")
    ap.add_argument("--timeout", type=float, default=50.0)
    ns = ap.parse_args()
    _dpi_aware()

    if ns.shell:
        target, args = ns.shell, ["--format", "VST3", "--waves", ns.waves or ""]
        if ns.waves_shells:
            args += ["--waves-shells", ns.waves_shells]
    elif ns.plugin:
        target, args = ns.plugin, ["--format", Path(ns.plugin).suffix.lstrip(".").upper() or "VST3"]
    else:
        ap.error("--plugin or --shell is required")
    if ns.cache:
        args += ["--cache", ns.cache]
    if ns.variant == "hidden":
        args.append("--hidden")

    env = dict(os.environ)
    if "VEXT_ROOT" not in env:
        env["VEXT_ROOT"] = tempfile.mkdtemp(prefix="vext-probe-")
    if ns.precloak:
        env["VEXT_DEV_PRECLOAK"] = ns.precloak
    if ns.hold_off:
        env["VEXT_DEV_HOLD_OFF"] = ns.hold_off
    if ns.no_kick:
        env["VEXT_DEV_NO_KICK"] = "1"
    cmd = [sys.executable, "-m", "app.host_worker", target, *args]
    print("run:", cmd, "VEXT_ROOT=", env["VEXT_ROOT"], flush=True)
    proc = subprocess.Popen(cmd, cwd=str(REPO), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    state: dict = {"hwnd": None, "events": [], "revealed": False, "closed": False}

    def read_out():
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            state["events"].append(msg.get("event") or msg.get("type"))
            if (msg.get("event") or msg.get("type")) == "editor":
                state["hwnd"] = msg.get("hwnd")
                state["editor_at"] = state.get("editor_at") or time.monotonic()
            if (msg.get("event") or msg.get("type")) == "revealed":
                state["revealed"] = True
                state["revealed_at"] = time.monotonic()
            if (msg.get("event") or msg.get("type")) in ("error", "closed"):
                state["closed"] = True
                print("worker:", line.strip()[:300], flush=True)

    err_lines: list[str] = []

    def read_err():
        for line in proc.stderr:
            err_lines.append(line.rstrip())

    for fn in (read_out, read_err):
        threading.Thread(target=fn, daemon=True).start()

    result = 1
    deadline = time.monotonic() + ns.timeout
    try:
        while state["hwnd"] is None and not state["closed"] and time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.1)
        if state["hwnd"] is None:
            print("no editor window appeared; events:", state["events"][-10:])
        else:
            if ns.variant == "hidden":
                time.sleep(ns.reveal_after)
                proc.stdin.write(json.dumps({"cmd": "reveal", "frameless": True}) + "\n")
                proc.stdin.flush()
                t = time.monotonic()
                while not state["revealed"] and time.monotonic() - t < 10:
                    time.sleep(0.1)
                print("revealed:", state["revealed"])
            time.sleep(ns.settle)
            pct, box = screen_grab(int(state["hwnd"]), ns.screenshot)
            print(f"RESULT variant={ns.variant} no_kick={ns.no_kick} screen_nonblack={pct:.1f}% box={box}")
            result = 0
    finally:
        try:
            proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
            proc.stdin.flush()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.0)
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        keep = [ln for ln in err_lines if "[editor]" in ln or "reveal" in ln or "[win_editor]" in ln]
        print("worker stderr ([editor] lines):")
        for ln in keep[:60]:
            print("  ", ln[:260])
    return result


if __name__ == "__main__":
    raise SystemExit(main())
