"""VST3 ABI definitions (app/hosting/vst3_abi.py, spec Chunk A): struct sizes and the byte offsets the spec
lists, the _iid byte layout, and an import check (pure ctypes: no numpy and no pedalboard at import time).

Pointer-dependent sizes and offsets are the 64-bit ones; they are checked only under a 64-bit Python.

Run:  .venv-native\\Scripts\\python.exe tools\\tests\\test_vst3_abi.py
      (or pytest on this file)
"""
import ctypes
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from app.hosting import vst3_abi as abi  # noqa: E402

PTR64 = ctypes.sizeof(ctypes.c_void_p) == 8

# (struct, expected size). Pointer-dependent ones (ProcessData, AudioBusBuffers, DataEvent, Event) only on 64-bit.
SIZES_ANY = [
    (abi.PClassInfo, 116),
    (abi.PClassInfo2, 440),
    (abi.BusInfo, 276),
    (abi.ProcessSetup, 24),
    (abi.Chord, 4),
    (abi.FrameRate, 8),
    (abi.ProcessContext, 112),
    (abi.ViewRect, 16),
    (abi.ParameterInfo, 792),
    (abi.NoteOnEvent, 20),
    (abi.NoteOffEvent, 16),
    (abi.PolyPressureEvent, 12),
    (abi._EventUnion, 24),
]
SIZES_64 = [
    (abi.AudioBusBuffers, 24),
    # The spec's field list has five int32s and seven pointers, which is 80 on 64-bit (the spec's note said 72).
    # The field list is kept as written; see the report for this discrepancy.
    (abi.ProcessData, 80),
    (abi.DataEvent, 16),
    (abi.Event, 48),
]

# (struct, field, expected offset from the spec's Chunk A list). Event.u is pointer-dependent (64-bit only).
OFFSETS_ANY = [
    (abi.ProcessContext, "tempo", 72),
    (abi.ProcessContext, "timeSigNumerator", 80),
    (abi.ProcessContext, "chord", 88),
    (abi.ProcessContext, "frameRate", 96),
    (abi.ProcessContext, "samplesToNextClock", 104),
    (abi.ParameterInfo, "defaultNormalizedValue", 776),
    (abi.BusInfo, "busType", 268),
]
OFFSETS_64 = [
    (abi.Event, "u", 24),
]

IID_CASES = [
    ("E831FF31-F2D5-4301-928E-BBEE25697802", "31ff31e8d5f20143928ebbee25697802"),
]


def test_struct_sizes():
    for cls, size in SIZES_ANY + (SIZES_64 if PTR64 else []):
        assert ctypes.sizeof(cls) == size, f"{cls.__name__}: {ctypes.sizeof(cls)} != {size}"


def test_field_offsets():
    for cls, field, off in OFFSETS_ANY + (OFFSETS_64 if PTR64 else []):
        got = getattr(cls, field).offset
        assert got == off, f"{cls.__name__}.{field}: offset {got} != {off}"


def test_iid_roundtrip():
    for text, hexbytes in IID_CASES:
        assert abi._iid(text) == bytes.fromhex(hexbytes), text


def test_iids_are_16_bytes():
    for name in dir(abi):
        if name.startswith("IID_"):
            assert len(getattr(abi, name)) == 16, name


def test_import_is_pure_ctypes():
    # Fresh interpreter, isolated mode (-I): nothing from the working directory or user site is picked up.
    code = (
        "import sys; sys.path.insert(0, %r); "
        "import app.hosting.vst3_abi; "
        "bad = [m for m in ('numpy', 'pedalboard') if m in sys.modules]; "
        "print('BAD ' + ','.join(bad) if bad else 'OK')"
    ) % ROOT
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, cwd=ROOT)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "OK", out.stdout


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failures = 0
    for fn in tests:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as e:  # noqa: BLE001
            failures += 1
            print(f"FAIL {fn.__name__}: {e}")
    print(f"{len(tests) - failures}/{len(tests)} passed" + ("" if PTR64 else " (32-bit Python: pointer-dependent checks skipped)"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
