"""Host tempo for hosted plugins (docs/specs/spec_host_tempo.md, Parts 1 and 2): whether a plugin says it
follows the host's tempo, and the tempo (BPM) the host sends it.

Pure functions, no ctypes or numpy beyond the VST3 flag names, so the 32-bit worker and the backend import
the same code. Each host (vst3.py, vst2.py, clap.py) computes one hint at load:

    declared  the plugin asked for host tempo (VST3 IProcessContextRequirements, VST2 canDo)
    likely    a parameter title looks tempo-related (name heuristic only)
    unknown   nothing said so. This does NOT mean the plugin ignores the tempo: many cannot be detected.
"""

import math
import re

from app.hosting import vst3_abi

LEVELS = ("declared", "likely", "unknown")
MAX_PARAMS = 512  # parameters a host looks at for the name heuristic
MIN_BPM, MAX_BPM, DEFAULT_BPM = 20.0, 300.0, 100.0
MAX_REASON_CHARS = 200

UNKNOWN_REASON = "No declaration of host tempo and no tempo-like parameter names."
UNKNOWN = {"level": "unknown", "reason": UNKNOWN_REASON}

# Parameter titles that suggest tempo (case-insensitive): "sync", "BPM", "tempo", "beat(s)", "bar(s)", "host",
# a note value like 1/4 or a time signature like 4/4, "note value", "rate ... div(ision)".
_NAME_RE = re.compile(
    r"\b(?:sync\w*|bpm|tempo|beats?|bars?|host)\b|\b1/\d+|\b\d+/\d+|\bnote\s+value|\brate\b.*\bdiv",
    re.IGNORECASE,
)
_MAX_MATCHES = 3


def clamp_bpm(value):
    """The tempo the host uses: a finite number clamped to 20..300. None for anything else (booleans,
    text, NaN, infinities), which the caller ignores."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return min(MAX_BPM, max(MIN_BPM, number))


def from_context_needs(needs):
    """VST3: the declared hint, from the IProcessContextRequirements flags, or None when none of the tempo
    flags is set."""
    named = [(flag, name) for flag, name in (
        (vst3_abi.kNeedTempo, "kNeedTempo"),
        (vst3_abi.kNeedProjectTimeMusic, "kNeedProjectTimeMusic"),
        (vst3_abi.kNeedBarPositionMusic, "kNeedBarPositionMusic"),
        (vst3_abi.kNeedCycleMusic, "kNeedCycleMusic"),
        (vst3_abi.kNeedSamplesToNextClock, "kNeedSamplesToNextClock"),
        (vst3_abi.kNeedTimeSignature, "kNeedTimeSignature"),
    ) if needs & flag]
    if not named:
        return None
    return {"level": "declared", "reason": _clip("Asks the host for " + ", ".join(n for _, n in named))}


def from_can_do(can_receive_time_info: bool):
    """VST2: the declared hint when the plugin answers yes to canDo("receiveVstTimeInfo"), else None."""
    if not can_receive_time_info:
        return None
    return {"level": "declared", "reason": "Asks the host for VstTimeInfo (canDo receiveVstTimeInfo)"}


def from_names(names):
    """The name heuristic: "likely" with up to three matching names as the reason, else "unknown". `names` are
    parameter titles and short titles; callers pass at most MAX_PARAMS parameters."""
    matches = []
    for name in names:
        text = str(name or "").strip()
        if text and _NAME_RE.search(text) and text not in matches:
            matches.append(text)
            if len(matches) == _MAX_MATCHES:
                break
    if not matches:
        return dict(UNKNOWN)
    return {"level": "likely", "reason": _clip("Parameters that look tempo-related: " + ", ".join(matches))}


def sanitize(value):
    """A hint as the worker reported it, cleaned for the snapshot: an unknown level or a non-dict becomes
    'unknown'."""
    if not isinstance(value, dict) or value.get("level") not in LEVELS:
        return dict(UNKNOWN)
    return {"level": value["level"], "reason": _clip(str(value.get("reason") or ""))}


def _clip(text: str) -> str:
    return text if len(text) <= MAX_REASON_CHARS else text[:MAX_REASON_CHARS - 3] + "..."
