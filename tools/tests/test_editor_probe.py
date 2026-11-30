"""Pure helpers of tools/editor_probe/probe_editor.py (no Win32 windows, no plugins)."""

import importlib.util
import os
import sys
import tempfile
from pathlib import Path

import pytest

PROBE = Path(__file__).resolve().parents[1] / "editor_probe" / "probe_editor.py"


@pytest.fixture(scope="module")
def probe():
    os.environ["VEXT_ROOT"] = tempfile.mkdtemp(prefix="vext-editor-probe-test-")
    spec = importlib.util.spec_from_file_location("probe_editor", PROBE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["probe_editor"] = module
    spec.loader.exec_module(module)
    return module


def test_decode_flags_names_set_bits_only(probe):
    value = 0x10000000 | 0x40000000 | 0x04000000  # WS_VISIBLE | WS_CHILD | WS_CLIPSIBLINGS
    assert probe.decode_flags(value, probe.WS_FLAGS) == ["WS_CHILD", "WS_VISIBLE", "WS_CLIPSIBLINGS"]


def test_decode_flags_handles_signed_and_none(probe):
    assert probe.decode_flags(None, probe.WS_FLAGS) == []
    assert probe.decode_flags(-2147483648, probe.WS_FLAGS) == ["WS_POPUP"]  # 0x80000000 as a signed int


def test_decode_flags_exstyle_noredirection(probe):
    names = probe.decode_flags(0x00200000 | 0x00000020, probe.WS_EX_FLAGS)
    assert names == ["WS_EX_TRANSPARENT", "WS_EX_NOREDIRECTIONBITMAP"]


def test_pack_xy_low_word_x_high_word_y(probe):
    assert probe.pack_xy(10, 20) == (20 << 16) | 10


def test_pack_xy_wraps_negative_coordinates(probe):
    value = probe.pack_xy(-1, -2)
    assert value & 0xFFFF == 0xFFFF
    assert (value >> 16) & 0xFFFF == 0xFFFE


def test_key_lparam_press_and_release_bits(probe):
    press = probe.key_lparam(0x1E, key_up=False)
    assert press & 0xFFFF == 1
    assert (press >> 16) & 0xFF == 0x1E
    assert press & (1 << 30) == 0 and press & (1 << 31) == 0
    release = probe.key_lparam(0x1E, key_up=True)
    assert release & (1 << 30) and release & (1 << 31)


def test_grid_points_inside_area_and_count(probe):
    pts = probe.grid_points(600, 400, 6, 6)
    assert len(pts) == 36
    assert all(0 <= x < 600 and 0 <= y < 400 for x, y in pts)
    assert len(set(pts)) == 36


def test_grid_points_zero_area_stays_at_origin(probe):
    assert probe.grid_points(0, 0, 2, 2) == [(0, 0)] * 4


def test_line_points_endpoints_and_steps(probe):
    pts = probe.line_points((0, 0), (80, 0), 8)
    assert len(pts) == 9
    assert pts[0] == (0, 0) and pts[-1] == (80, 0)


def test_drag_lines_eight_drags(probe):
    lines = probe.drag_lines(400, 300)
    assert len(lines) == 8
    assert all(len(points) == 9 for _, _, points in lines)


def test_pick_peer_deepest_visible_then_largest(probe):
    cands = [
        {"depth": 1, "area": 10_000, "visible": True},
        {"depth": 3, "area": 50, "visible": True},
        {"depth": 3, "area": 90, "visible": True},
        {"depth": 4, "area": 999, "visible": False},
    ]
    assert probe.pick_peer(cands) == 2


def test_pick_peer_none_when_nothing_visible(probe):
    assert probe.pick_peer([{"depth": 1, "area": 0, "visible": True}]) is None
    assert probe.pick_peer([]) is None


def test_click_messages_move_down_up(probe):
    msgs = probe.click_messages(5, 6)
    assert [m for m, _, _ in msgs] == [probe.WM_MOUSEMOVE, probe.WM_LBUTTONDOWN, probe.WM_LBUTTONUP]
    assert msgs[1][1] == probe.MK_LBUTTON
    assert all(lp == probe.pack_xy(5, 6) for _, _, lp in msgs)


def test_drag_messages_button_held_on_moves(probe):
    msgs = probe.drag_messages([(0, 0), (5, 0), (10, 0)])
    kinds = [m for m, _, _ in msgs]
    assert kinds == [probe.WM_MOUSEMOVE, probe.WM_LBUTTONDOWN, probe.WM_MOUSEMOVE, probe.WM_MOUSEMOVE,
                     probe.WM_LBUTTONUP]
    assert all(wp == probe.MK_LBUTTON for m, wp, _ in msgs if m == probe.WM_MOUSEMOVE and _ != msgs[0][2])


def test_key_messages_letter_codes(probe):
    press, release = probe.key_messages("a", 0x1E)
    assert press[0] == (probe.WM_KEYDOWN, ord("A"), probe.key_lparam(0x1E, key_up=False))
    assert press[1][0] == probe.WM_CHAR and press[1][1] == ord("a")
    assert release == [(probe.WM_KEYUP, ord("A"), probe.key_lparam(0x1E, key_up=True))]


def test_classify_render_cases(probe):
    assert probe.classify_render(["a", "a"], [0.2, 0.2], [True, True]) == "static"
    assert probe.classify_render(["a", "b"], [0.2, 0.3], [True, True]) == "animating"
    assert probe.classify_render(["a", "a"], [0.0, 0.0], [True, True]).startswith("unknown")
    assert probe.classify_render(["a"], [0.5], [False]).startswith("unknown")


def test_frame_stats_share_and_digest(probe):
    width, height = 4, 2
    raw = bytearray(width * height * 4)
    raw[0:4] = bytes([0, 0, 0, 255])  # black pixel
    raw[4:8] = bytes([0, 0, 1, 255])  # non-black pixel
    digest, share = probe.frame_stats(bytes(raw), width, height)
    assert share == pytest.approx(1 / 8)
    assert len(digest) == 12
    assert probe.frame_stats(bytes(raw), width, height)[0] == digest


def test_frame_stats_short_buffer_is_black(probe):
    _, share = probe.frame_stats(b"\x01\x02", 4, 4)
    assert share == 0.0


def test_count_diff_only_grown_names(probe):
    before = {"WM_KEYDOWN": 2, "WM_CHAR": 4}
    after = {"WM_KEYDOWN": 16, "WM_CHAR": 4, "WM_KEYUP": 1}
    assert probe.count_diff(before, after) == {"WM_KEYDOWN": 14, "WM_KEYUP": 1}
