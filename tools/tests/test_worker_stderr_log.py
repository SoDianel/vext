"""plugin_host.append_worker_log: the persistent worker stderr log keeps only [vst3] / [editor] / [waves]
lines, timestamped with the plugin's name, capped in size, and never raises. Writes only under tmp_path."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app import plugin_host  # noqa: E402


def test_only_the_tagged_prefixes_are_kept_and_each_line_is_stamped(tmp_path):
    path = tmp_path / "worker-stderr.log"
    plugin_host.append_worker_log("Sync Vx.vst3", "[vst3] initial onSize for Sync Vx: 0x1", path=path)
    plugin_host.append_worker_log("Sync Vx.vst3", "plain noise from the plugin", path=path)
    plugin_host.append_worker_log("Sync Vx.vst3", " [vst3] indented, not a tag", path=path)
    plugin_host.append_worker_log("Sync Vx.vst3", "[waves] shell selected", path=path)
    plugin_host.append_worker_log("pedalboard.exe", "[editor] reveal: kicked 0 child presenter(s), redrawn", path=path)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert lines[0].endswith("[Sync Vx.vst3] [vst3] initial onSize for Sync Vx: 0x1")
    assert lines[1].endswith("[Sync Vx.vst3] [waves] shell selected")
    assert lines[2].endswith("[pedalboard.exe] [editor] reveal: kicked 0 child presenter(s), redrawn")
    assert all(line[:4].isdigit() for line in lines)  # ISO timestamp first


def test_the_file_is_capped_by_dropping_the_oldest_half(tmp_path):
    path = tmp_path / "logs" / "worker-stderr.log"  # the parent folder is created on demand
    pad = "x" * 100
    for i in range(400):
        plugin_host.append_worker_log("p.vst3", f"[vst3] line {i:04d} {pad}", path=path, cap=4096)
    assert path.stat().st_size <= 4096
    text = path.read_text(encoding="utf-8")
    assert "line 0399" in text and "line 0000" not in text
    for line in text.splitlines():  # the cut lands on a line boundary: every kept line is whole
        assert line.endswith(pad)


def test_a_failing_write_is_swallowed(tmp_path):
    plugin_host.append_worker_log("p.vst3", "[vst3] hello", path=tmp_path)  # a directory: cannot be opened
    assert tmp_path.is_dir()
