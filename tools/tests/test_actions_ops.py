"""Focused tests for app/actions.py (quarantine, restore, delete, reorganize, rollback)."""
from pathlib import Path
import stat
import sys
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import actions


def test_path_helpers():
    assert actions.host_to_container("") is None
    assert actions.host_to_container("relative/path") is None
    assert actions.host_to_container(r"C:\Plugins\EQ.vst3") == Path(r"C:\Plugins\EQ.vst3")
    assert actions.container_to_host(r"C:\Plugins\EQ.vst3") == r"C:\Plugins\EQ.vst3"

    q = actions.quarantine_target(r"C:\Program Files\VST3\EQ.vst3", r"D:\Q")
    assert q == Path(r"D:\Q\C\Program Files\VST3\EQ.vst3")
    assert actions._host_path_from_quarantine_rel("C/Program Files/VST3/EQ.vst3") == r"C:\Program Files\VST3\EQ.vst3"
    assert actions._host_path_from_quarantine_rel("C") == "C:\\"


def test_quarantine_and_restore_with_sibling_data_dir(tmp_path):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    qdir = tmp_path / "quarantine"
    src = plugins / "BlueEQ.vst3"
    src.write_bytes(b"binary")
    sibling = plugins / "BlueEQ data"
    sibling.mkdir()
    (sibling / "about.txt").write_text("info", encoding="utf-8")

    dest = Path(actions.apply_quarantine(str(src), str(qdir)))
    assert dest.exists() and not src.exists()
    assert (dest.parent / "BlueEQ data" / "about.txt").exists()
    assert not sibling.exists()

    # Duplicate quarantine when already at destination fails cleanly
    src.write_bytes(b"new copy")
    with pytest.raises(actions.ActionError, match="already exists"):
        actions.apply_quarantine(str(src), str(qdir))
    src.unlink()

    # Restore moves the plugin back; occupied destination fails cleanly
    restored = Path(actions.restore_from_quarantine(str(src), str(qdir)))
    assert restored == src and src.exists() and not dest.exists()
    with pytest.raises(actions.ActionError, match="Not found in quarantine"):
        actions.restore_from_quarantine(str(src), str(qdir))


def test_quarantine_restore_error_branches(tmp_path):
    qdir = tmp_path / "quarantine"
    with pytest.raises(actions.ActionError, match="Source not found"):
        actions.apply_quarantine(str(tmp_path / "missing.dll"), str(qdir))
    with pytest.raises(actions.ActionError, match="outside known roots"):
        actions.apply_quarantine("no-drive.dll", str(qdir))

    # Occupied original location blocks restore
    src = tmp_path / "Synth.vst3"
    src.write_bytes(b"v1")
    actions.apply_quarantine(str(src), str(qdir))
    src.write_bytes(b"v2")
    with pytest.raises(actions.ActionError, match="occupied again"):
        actions.restore_from_quarantine(str(src), str(qdir))

    # Invalid host path during restore
    bad_rel = actions.quarantine_target("badpath", str(qdir))
    bad_rel.parent.mkdir(parents=True, exist_ok=True)
    bad_rel.write_bytes(b"x")
    with pytest.raises(actions.ActionError, match="outside known roots"):
        actions.restore_from_quarantine("badpath", str(qdir))


def test_safe_move_cross_device_fallback_and_rollback(tmp_path, monkeypatch):
    qdir = tmp_path / "quarantine"
    src_file = tmp_path / "Ro.dll"
    src_file.write_bytes(b"data")
    src_file.chmod(stat.S_IREAD)
    dest_file = qdir / "nested" / "Ro.dll"
    dest_file.parent.mkdir(parents=True)

    # Simulate cross-device rename failure -> copy + clear readonly + unlink succeeds
    monkeypatch.setattr(actions.os, "rename", lambda *a: (_ for _ in ()).throw(OSError("EXDEV")))
    actions._safe_move(src_file, dest_file, str(qdir))
    assert dest_file.exists() and not src_file.exists()

    # Directory fallback when delete fails rolls back destination & prunes empty parents
    src_dir = tmp_path / "Bundle.vst3"
    src_dir.mkdir()
    (src_dir / "mod.dll").write_bytes(b"bin")
    dest_dir = qdir / "a" / "b" / "Bundle.vst3"
    dest_dir.parent.mkdir(parents=True)
    orig_rmtree = actions.shutil.rmtree

    def fail_src_rmtree(path, *a, **kw):
        if Path(path) == src_dir:
            raise PermissionError(13, "Access denied")
        return orig_rmtree(path, *a, **kw)

    monkeypatch.setattr(actions.shutil, "rmtree", fail_src_rmtree)
    with pytest.raises(actions.ActionError, match="Windows denied deleting"):
        actions._safe_move(src_dir, dest_dir, str(qdir))
    assert src_dir.exists()
    assert not dest_dir.exists()
    assert not (qdir / "a").exists()


def test_permanent_deletes_file_and_dir(tmp_path):
    qdir = tmp_path / "quarantine"
    f = tmp_path / "DelFile.dll"
    f.write_bytes(b"1")
    actions.apply_quarantine(str(f), str(qdir))
    actions.permanent_delete_from_quarantine(str(f), str(qdir))
    assert not actions.quarantine_target(str(f), str(qdir)).exists()

    d = tmp_path / "DelDir.vst3"
    d.mkdir()
    (d / "x").write_bytes(b"2")
    actions.apply_quarantine(str(d), str(qdir))
    actions.permanent_delete_from_quarantine(str(d), str(qdir))
    assert not actions.quarantine_target(str(d), str(qdir)).exists()

    with pytest.raises(actions.ActionError, match="Not found in quarantine"):
        actions.permanent_delete_from_quarantine(str(d), str(qdir))

    oos_f = tmp_path / "Out.aaxplugin"
    oos_f.write_bytes(b"3")
    actions.permanent_delete_out_of_scope(str(oos_f))
    assert not oos_f.exists()

    oos_d = tmp_path / "OutDir.aaxplugin"
    oos_d.mkdir()
    (oos_d / "inner").write_bytes(b"4")
    actions.permanent_delete_out_of_scope(str(oos_d))
    assert not oos_d.exists()

    with pytest.raises(actions.ActionError, match="Not found on disk"):
        actions.permanent_delete_out_of_scope(str(oos_d))


def test_apply_reorganize_replaces_existing_and_moves_sibling(tmp_path):
    with pytest.raises(actions.ActionError, match="without a known vendor"):
        actions.apply_reorganize(str(tmp_path / "x.vst3"), "   ")
    with pytest.raises(actions.ActionError, match="Source not found"):
        actions.apply_reorganize(str(tmp_path / "missing.vst3"), "Acme")

    root = tmp_path / "VST3"
    root.mkdir()
    # Pre-existing older organized bundle + sibling data dir should be replaced cleanly
    old_vendor_dir = root / "Acme Audio"
    old_vendor_dir.mkdir()
    old_bundle = old_vendor_dir / "Comp.vst3"
    old_bundle.mkdir()
    (old_bundle / "old.txt").write_text("old", encoding="utf-8")
    old_data = old_vendor_dir / "Comp data"
    old_data.mkdir()
    (old_data / "stale.txt").write_text("stale", encoding="utf-8")

    # Fresh incoming bundle + sibling data dir
    src_bundle = root / "Comp.vst3"
    src_bundle.mkdir()
    (src_bundle / "new.txt").write_text("new", encoding="utf-8")
    src_data = root / "Comp data"
    src_data.mkdir()
    (src_data / "fresh.txt").write_text("fresh", encoding="utf-8")

    # Vendor contains illegal filename characters that must be stripped
    moved = Path(actions.apply_reorganize(str(src_bundle), 'Acme: Audio?'))
    assert moved == old_vendor_dir / "Comp.vst3"
    assert (moved / "new.txt").exists() and not (moved / "old.txt").exists()
    assert (old_vendor_dir / "Comp data" / "fresh.txt").exists()
    assert not (old_vendor_dir / "Comp data" / "stale.txt").exists()
