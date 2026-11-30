"""Main-thread latency of one VST3 plugin under worst-case render contention.

Loads ONE plugin with VEXT's own host (no editor window: the MainThread only owns a message-only window), starts a
render thread that calls the plugin in a tight loop with no sleeping, and runs the MAIN thread's message loop
(MainThread.pump) while a helper thread posts a callback every 10 ms and records how long each one waited before it
ran. It also times every call of the output-parameter flush (`_flush_output_params`) on the main thread.

Usage: python tools/editor_probe/lock_latency.py <path.vst3> [--seconds 10] [--block 2048]

Environment: VEXT_LEGACY_FLUSH=1 replaces the flush with the pre-fix logic (unbounded wait for the render lock), so the
same code can be measured both ways. This switch exists only in this harness; the app code has no such switch.
The harness prints one JSON line and a one-line summary. Run it under `timeout` in the caller: a hang is a result.
"""

import argparse
import json
import math
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
if not os.environ.get("VEXT_ROOT"):
    # Never touch the user's real data: the app's config lives under VEXT_ROOT.
    os.environ["VEXT_ROOT"] = tempfile.mkdtemp(prefix="vext-lock-latency-")


def legacy_flush(self) -> None:
    """The pre-fix flush, verbatim: the main thread waits without bound for the render lock."""
    with self._pending_lock:
        self._param_flush_pending = False
    with self._lock:
        if self._controller is not None:
            self._editor_idle()


class SyntheticOutputParams:
    """Stands in for the plugin's output parameter changes (`--synthetic-output`): every block reports one changed
    value, so each block queues a flush on the main thread. Measured: these Cymatics plugins write no output
    parameters in this setup, so without it the flush path never runs."""

    def __init__(self) -> None:
        self._values: dict[int, float] = {}
        self._step = 0.0

    @property
    def ptr(self):
        return None

    def clear(self) -> None:
        self._values.clear()

    def drain(self) -> list[tuple[int, float]]:
        self._step = (self._step + 0.01) % 1.0
        return [(1, self._step)]

    def last_values(self) -> dict[int, float]:
        return dict(self._values)


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, math.ceil(q / 100.0 * len(ordered)) - 1))
    return ordered[rank]


def ms(value: float | None) -> float | None:
    return None if value is None else round(value * 1000.0, 3)


def stats(values: list[float]) -> dict:
    return {
        "n": len(values),
        "p50_ms": ms(percentile(values, 50)),
        "p95_ms": ms(percentile(values, 95)),
        "p99_ms": ms(percentile(values, 99)),
        "max_ms": ms(max(values) if values else None),
    }


def run(binary: str, seconds: float, block: int, synthetic: bool = False) -> dict:
    import numpy as np

    from app.hosting import win_editor
    from app.hosting.vst3 import Vst3Plugin

    out: dict = {"path": os.path.basename(binary), "seconds": seconds, "buffer_frames": block,
                 "legacy_flush": os.environ.get("VEXT_LEGACY_FLUSH") == "1", "synthetic_output": synthetic}
    main = win_editor.MainThread()
    t_load = time.perf_counter()
    plugin = Vst3Plugin(binary, main, 48000, 512)
    out["load_s"] = round(time.perf_counter() - t_load, 2)
    out["name"] = plugin.name
    out["has_editor"] = bool(plugin.has_editor)

    if synthetic:
        plugin._out_params = SyntheticOutputParams()
    if out["legacy_flush"]:
        plugin._flush_output_params = legacy_flush.__get__(plugin, type(plugin))

    flush_times: list[float] = []
    original_flush = plugin._flush_output_params

    def timed_flush() -> None:
        started = time.perf_counter()
        try:
            original_flush()
        finally:
            flush_times.append(time.perf_counter() - started)

    plugin._flush_output_params = timed_flush

    stop = threading.Event()
    latencies: list[float] = []
    renders = [0]
    rng = np.random.default_rng(1)
    audio = (rng.standard_normal((2, block)) * 0.1).astype(np.float32)

    def render() -> None:
        while not stop.is_set():
            plugin(audio, 48000)
            renders[0] += 1

    def post_probe() -> None:
        while not stop.is_set():
            posted = time.perf_counter()

            def record(posted=posted) -> None:
                latencies.append(time.perf_counter() - posted)

            main.post(record)
            time.sleep(0.01)

    renderer = threading.Thread(target=render, name="render", daemon=True)
    poster = threading.Thread(target=post_probe, name="probe-poster", daemon=True)
    renderer.start()
    poster.start()
    deadline = time.perf_counter() + seconds
    try:
        main.pump(lambda: time.perf_counter() < deadline)
    finally:
        stop.set()
        renderer.join(timeout=10)
        poster.join(timeout=2)
    out["renders"] = renders[0]
    out["render_thread_alive_after_stop"] = renderer.is_alive()
    out["latency"] = stats(latencies)
    out["flush"] = stats(flush_times)
    out["output_param_flushes"] = len(flush_times)
    try:
        plugin.close()
    except Exception as exc:  # noqa: BLE001 - measurement is already taken
        out["close_error"] = repr(exc)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("binary")
    parser.add_argument("--seconds", type=float, default=10.0)
    parser.add_argument("--block", type=int, default=2048)
    parser.add_argument("--synthetic-output", action="store_true",
                        help="report one output parameter change per block, so the flush path runs")
    args = parser.parse_args()
    result = run(args.binary, args.seconds, args.block, args.synthetic_output)
    print(json.dumps(result, sort_keys=True))
    lat, fl = result["latency"], result["flush"]
    print(f"{result['name'] or result['path']}: callback p95 {lat['p95_ms']} ms, max {lat['max_ms']} ms "
          f"({lat['n']} posts); flush calls {result['output_param_flushes']}, max {fl['max_ms']} ms; "
          f"renders {result['renders']}; legacy={result['legacy_flush']} synthetic={result['synthetic_output']}")
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    raise SystemExit(main())
