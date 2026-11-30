"""Audio lab runner (WP-0): replays a synthetic browser stream through an engine and measures the output.

    .venv-native\\Scripts\\python.exe -m tools.audio_lab.lab_runner --seconds 60 --in-rate 48000 \\
        --out-rate 44100 --ppm 200 --jitter-ms 30 --engine legacy --report tools/audio_lab/out/run.json

Everything runs on a simulated clock: no audio device, no real sleeping, same seed = same report.
The report (JSON) holds the configuration, click and dropout events from click_detector, the engine's
counters (underruns, dropped frames, xruns), the fill statistics of the plugin queue and of the input
buffer, the sender's losses, and a SHA-256 of the device output for repeatability checks.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tools.audio_lab import click_detector  # noqa: E402
from tools.audio_lab.engines import ENGINES, output_sha256  # noqa: E402
from tools.audio_lab.synth_sender import SynthSender  # noqa: E402

MAX_EVENTS_IN_REPORT = 200  # the counts are exact; the lists are capped to keep the JSON readable
DEFAULT_REPORT = REPO / "tools" / "audio_lab" / "out" / "report.json"


@dataclasses.dataclass
class LabConfig:
    seconds: float = 60.0
    in_rate: int = 48000
    out_rate: int = 44100
    block: int = 1024
    chunk: int = 2048
    freq_hz: float = 997.0
    level_dbfs: float = -12.0
    ppm: float = 0.0
    jitter_ms: float = 0.0
    jitter_every_s: float = 5.0
    loss: float = 0.0
    seed: int = 0
    engine: str = "legacy"
    name: str = ""
    # render cost (the plugin/identity step): fixed ms per block, plus spikes
    render_ms: float = 0.0
    render_spike_every_s: float = 0.0
    render_spike_ms: float = 0.0
    # output-thread stalls (the device write): GIL contention, plus periodic spikes
    gil_p: float = 0.0
    gil_max_ms: float = 5.0
    write_spike_every_s: float = 0.0
    write_spike_ms: float = 0.0
    # device: blocks of buffer (2 = ASIO minimum); v2 ring target in ms
    ring_blocks: int = 2
    ring_target_ms: float = 60.0
    legacy_auto: bool = True  # legacy Auto target growth on starve (False = control)


# The sender runs this much longer than the output, so the output never ends on a stream stop.
TAIL_S = 0.5


def _stats(values: np.ndarray) -> dict:
    if values.size == 0:
        return {"min": None, "max": None, "mean": None, "samples": 0}
    return {"min": round(float(values.min()), 2), "max": round(float(values.max()), 2),
            "mean": round(float(values.mean()), 2), "samples": int(values.size)}


def run(cfg: LabConfig) -> dict:
    """Simulates one scenario and returns the report dict (deterministic for a given cfg)."""
    if cfg.engine not in ENGINES:
        raise ValueError(f"unknown engine {cfg.engine!r}; registered: {sorted(ENGINES)}")
    sender = SynthSender(in_rate=cfg.in_rate, chunk=cfg.chunk, freq_hz=cfg.freq_hz, level_dbfs=cfg.level_dbfs,
                         ppm=cfg.ppm, jitter_ms=cfg.jitter_ms, jitter_every_s=cfg.jitter_every_s,
                         loss=cfg.loss, seed=cfg.seed)
    arrivals = list(sender.stream(cfg.seconds + TAIL_S))
    result = ENGINES[cfg.engine](cfg, arrivals)
    out = result.output
    summary = click_detector.summarize(out.T, result.out_rate, expected_hz=None)
    clicks, dropouts = summary["clicks"], summary["dropouts"]
    c = result.counters
    underruns = c.get("underruns", 0)
    report = {
        "scenario": cfg.name or f"{cfg.in_rate}to{cfg.out_rate}_ppm{cfg.ppm:g}_jitter{cfg.jitter_ms:g}ms",
        "engine": cfg.engine,
        "config": dataclasses.asdict(cfg),
        "clicks": {
            "count": summary["click_count"],
            "max_magnitude": round(summary["max_click_magnitude"], 6),
            "events": clicks[:MAX_EVENTS_IN_REPORT],
            "events_truncated": len(clicks) > MAX_EVENTS_IN_REPORT,
        },
        "dropouts": {
            "count": summary["dropout_count"],
            "events": dropouts[:MAX_EVENTS_IN_REPORT],
            "events_truncated": len(dropouts) > MAX_EVENTS_IN_REPORT,
        },
        "engine_counters": c,
        "underruns": underruns,  # output periods the plugin buffer / ring could not cover
        "xruns": int(c.get("xruns", 0)),  # device periods lost to a late write (silence inserted)
        "dropped_frames": {"input_buffer": c.get("dropped_frames_input", 0),
                           "sender_lost": sender.stats.frames_lost},
        "fill": {
            "plugin_ms": _stats(result.fills.get("plugin_ms", np.zeros(0))),
            "input_ms": _stats(result.fills.get("input_ms", np.zeros(0))),
            "latency_ms": _stats(result.fills.get("latency_ms", np.zeros(0))),
        },
        "sender": {
            "chunks_ready": sender.stats.chunks_ready,
            "chunks_sent": sender.stats.chunks_sent,
            "chunks_lost": sender.stats.chunks_lost,
            "frames_lost": sender.stats.frames_lost,
        },
        "output": {
            "frames": int(out.shape[1]),
            "seconds": round(out.shape[1] / result.out_rate, 6),
            "rate": result.out_rate,
            "sha256": output_sha256(out),
        },
        "gate_phase1": {
            "zero_clicks": summary["click_count"] == 0,
            "zero_underruns": underruns == 0,
        },
        "notes": result.notes,
    }
    return report


def _print_summary(report: dict) -> None:
    r = report
    print(f"scenario: {r['scenario']}  engine: {r['engine']}  seconds: {r['config']['seconds']}")
    print(f"  clicks: {r['clicks']['count']} (max {r['clicks']['max_magnitude']})   dropouts: {r['dropouts']['count']}")
    print(f"  underruns: {r['underruns']}   silence blocks: {r['engine_counters'].get('silence_blocks')}"
          f"   xruns: {r['engine_counters'].get('xruns')}")
    print(f"  xruns (late device writes): {r['xruns']}")
    print(f"  dropped frames: input {r['dropped_frames']['input_buffer']}, sender lost {r['dropped_frames']['sender_lost']}")
    lat = r["fill"]["latency_ms"]
    print(f"  added latency ms: mean {lat['mean']} max {lat['max']}")
    p, i = r["fill"]["plugin_ms"], r["fill"]["input_ms"]
    print(f"  plugin queue ms: min {p['min']} max {p['max']} mean {p['mean']}"
          f"   input buffer ms: min {i['min']} max {i['max']} mean {i['mean']}")
    first = [f"{e['t_s']:.3f}s" for e in r["clicks"]["events"][:8]]
    if first:
        print(f"  first click times: {', '.join(first)}")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--seconds", type=float, default=60.0)
    p.add_argument("--in-rate", type=int, default=48000, dest="in_rate")
    p.add_argument("--out-rate", type=int, default=44100, dest="out_rate")
    p.add_argument("--block", type=int, default=1024, help="device block frames (the period)")
    p.add_argument("--chunk", type=int, default=2048, help="browser chunk frames")
    p.add_argument("--freq", type=float, default=997.0, dest="freq_hz")
    p.add_argument("--level-dbfs", type=float, default=-12.0, dest="level_dbfs")
    p.add_argument("--ppm", type=float, default=0.0, help="producer clock error; + runs faster")
    p.add_argument("--jitter-ms", type=float, default=0.0, dest="jitter_ms")
    p.add_argument("--jitter-every-s", type=float, default=5.0, dest="jitter_every_s")
    p.add_argument("--loss", type=float, default=0.0, help="probability a whole chunk is lost")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--render-ms", type=float, default=0.0, dest="render_ms", help="render cost per block (ms)")
    p.add_argument("--render-spike-every-s", type=float, default=0.0, dest="render_spike_every_s")
    p.add_argument("--render-spike-ms", type=float, default=0.0, dest="render_spike_ms")
    p.add_argument("--gil-p", type=float, default=0.0, dest="gil_p", help="probability of an output-thread stall")
    p.add_argument("--gil-max-ms", type=float, default=5.0, dest="gil_max_ms")
    p.add_argument("--write-spike-every-s", type=float, default=0.0, dest="write_spike_every_s")
    p.add_argument("--write-spike-ms", type=float, default=0.0, dest="write_spike_ms")
    p.add_argument("--ring-blocks", type=int, default=2, dest="ring_blocks", help="device buffer, blocks (>= 2)")
    p.add_argument("--ring-target-ms", type=float, default=60.0, dest="ring_target_ms", help="v2 ring target")
    p.add_argument("--engine", default="legacy", choices=sorted(ENGINES))
    p.add_argument("--name", default="", help="scenario label stored in the report")
    p.add_argument("--report", default=str(DEFAULT_REPORT), help="JSON report path ('' to skip writing)")
    p.add_argument("--quiet", action="store_true", help="print only the JSON")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    cfg = LabConfig(seconds=args.seconds, in_rate=args.in_rate, out_rate=args.out_rate, block=args.block,
                    chunk=args.chunk, freq_hz=args.freq_hz, level_dbfs=args.level_dbfs, ppm=args.ppm,
                    jitter_ms=args.jitter_ms, jitter_every_s=args.jitter_every_s, loss=args.loss,
                    seed=args.seed, engine=args.engine, name=args.name,
                    render_ms=args.render_ms, render_spike_every_s=args.render_spike_every_s,
                    render_spike_ms=args.render_spike_ms, gil_p=args.gil_p, gil_max_ms=args.gil_max_ms,
                    write_spike_every_s=args.write_spike_every_s, write_spike_ms=args.write_spike_ms,
                    ring_blocks=args.ring_blocks, ring_target_ms=args.ring_target_ms)
    report = run(cfg)
    text = json.dumps(report, indent=2)
    if args.report:
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
    if args.quiet:
        print(text)
    else:
        _print_summary(report)
        if args.report:
            print(f"  report: {Path(args.report).resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
