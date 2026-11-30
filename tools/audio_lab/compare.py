"""Scenario matrix for the audio lab: legacy vs v2 on the same simulated clock and impairments.

    .venv-native\\Scripts\\python.exe -m tools.audio_lab.compare            # 120 s per scenario
    .venv-native\\Scripts\\python.exe -m tools.audio_lab.compare --seconds 30

Writes tools/audio_lab/out/comparison.md and prints the same table. Deterministic (seed 0).
v2 is run twice: with the spec's 60 ms ring target, and with 120 ms (the same order as the legacy
queue, which is sized from the block: 95 to 139 ms in these scenarios).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tools.audio_lab import lab_runner  # noqa: E402

OUT = REPO / "tools" / "audio_lab" / "out" / "comparison.md"

# (label, overrides on LabConfig). Defaults: 48 kHz in, 44.1 kHz out, 1024-frame blocks, two-block device.
SCENARIOS = [
    ("(a) clean", {}),
    ("(b) +200 ppm", {"ppm": 200.0}),
    ("(c) 30 ms jitter bursts every 5 s", {"jitter_ms": 30.0, "jitter_every_s": 5.0}),
    ("(d) render spikes 30 ms / 5 s, block 2048 @ 44.1k", {
        "block": 2048, "render_spike_every_s": 5.0, "render_spike_ms": 30.0}),
    ("(e) GIL stalls p=0.02 up to 5 ms, block 256 @ 48k", {
        "block": 256, "out_rate": 48000, "gil_p": 0.02, "gil_max_ms": 5.0}),
    ("(f) combined (b)+(c)+(d)", {
        "ppm": 200.0, "jitter_ms": 30.0, "jitter_every_s": 5.0,
        "block": 2048, "render_spike_every_s": 5.0, "render_spike_ms": 30.0}),
    ("(g) 1 % input chunk loss", {"loss": 0.01}),
]

# (engine label, engine, extra overrides). 'Auto off' is the control for legacy's adaptive target.
ENGINE_VARIANTS = [
    ("legacy", "legacy", {}),
    ("legacy (Auto off)", "legacy", {"legacy_auto": False}),
    ("v2 (ring 60 ms)", "v2", {"ring_target_ms": 60.0}),
    ("v2 (ring 120 ms)", "v2", {"ring_target_ms": 120.0}),
]


def _row(label: str, engine_label: str, rep: dict) -> dict:
    fill, lat = rep["fill"]["plugin_ms"], rep["fill"]["latency_ms"]
    return {
        "scenario": label,
        "engine": engine_label,
        "clicks": rep["clicks"]["count"],
        "dropouts": rep["dropouts"]["count"],
        "underruns": rep["underruns"],
        "xruns": rep["xruns"],
        "fill_min": fill["min"],
        "fill_max": fill["max"],
        "lat_mean": lat["mean"],
        "lat_max": lat["max"],
    }


def run_matrix(seconds: float = 120.0) -> tuple[list[dict], dict]:
    rows, reports = [], {}
    for label, over in SCENARIOS:
        for elabel, engine, extra in ENGINE_VARIANTS:
            params = {"seconds": seconds, "engine": engine, "name": label, **over, **extra}
            rep = lab_runner.run(lab_runner.LabConfig(**params))
            rows.append(_row(label, elabel, rep))
            reports[(label, elabel)] = rep
    return rows, reports


def _md_table(rows: list[dict]) -> list[str]:
    head = ["| Scenario | Engine | Clicks | Dropouts | Underruns | Xruns | Queue/ring fill ms (min-max) | Added latency ms (mean / max) |",
            "|---|---|---:|---:|---:|---:|---:|---:|"]
    body = []
    for r in rows:
        body.append(f"| {r['scenario']} | {r['engine']} | {r['clicks']} | {r['dropouts']} | {r['underruns']} | "
                    f"{r['xruns']} | {r['fill_min']} - {r['fill_max']} | {r['lat_mean']} / {r['lat_max']} |")
    return head + body


def render_markdown(rows: list[dict], seconds: float) -> str:
    lines = [
        "# Audio lab: legacy vs v2 (simulated clock)",
        "",
        f"{seconds:g} simulated seconds per scenario, seed 0, identity plugin, no audio device. "
        "Regenerate: `.venv-native\\Scripts\\python.exe -m tools.audio_lab.compare`.",
        "",
        *_md_table(rows),
        "",
        "Column meaning:",
        "- **Clicks / Dropouts**: `click_detector` events on the device output (sine input).",
        "- **Underruns**: starts of a run of output periods that the plugin queue (legacy) or the ring (v2) could not cover (a run counts once; legacy re-primes after a starve, v2 resumes at the first frame).",
        "- **Xruns**: device periods lost to a late write (one block of silence inserted, late block dropped). All zero here: no matrix scenario stalls a write past the two-block slack (the GIL cap of 5 ms is below the 5.3 ms slack at 256 frames / 48 kHz; jitter and render spikes do not stall the writer). Covered by the tests.",
        "- **Queue/ring fill**: buffered audio at each device period, before the device takes it.",
        "- **Added latency**: queue/ring fill + input buffer + device buffer (ring_blocks x block), per period.",
        "",
        "Model parameters shared by all rows: device 2 blocks (ASIO minimum); write stall = GIL model; render cost "
        "only where the scenario says so; input chunks 2048 frames; sender tail 0.5 s; input after the output end "
        "is not modelled.",
        "",
        "Not modelled (see the report notes): per-block CPU work of the output stage (zero simulated time), "
        "sequence numbers and loss concealment in the transport (WP-T), Auto growth of the v2 ring (fixed target).",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--seconds", type=float, default=120.0)
    p.add_argument("--out", default=str(OUT))
    args = p.parse_args(argv)
    rows, _ = run_matrix(args.seconds)
    text = render_markdown(rows, args.seconds)
    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    print(text)
    print(f"written: {path.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
