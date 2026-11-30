"""The change transaction (app/file_txn.py): success, rollback, crash recovery, and the rule that
nothing is ever created next to the files being changed. Every path lives in pytest's tmp_path;
the journal root is passed explicitly, so no test touches VEXT's real data folder."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ["VEXT_ROOT"] = tempfile.mkdtemp(prefix="vext-file-txn-tests-")   # before app.config is imported
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import file_txn  # noqa: E402
from app.file_txn import FileTransaction, recover  # noqa: E402

REPO = Path(__file__).resolve().parents[2]


def snapshot(folder: Path) -> dict[str, bytes | None]:
    """Every file and folder under `folder` with its bytes (None for a folder)."""
    out = {}
    for dirpath, dirs, files in os.walk(folder):
        for d in dirs:
            out[(Path(dirpath) / d).relative_to(folder).as_posix() + "/"] = None
        for f in files:
            p = Path(dirpath) / f
            out[p.relative_to(folder).as_posix()] = p.read_bytes()
    return out


def make_tree(base: Path) -> Path:
    """A small tree with distinct content per file, like an FL Plugin database."""
    folder = base / "Plugin database"
    (folder / "Effects" / "Vendor A").mkdir(parents=True)
    (folder / "Effects" / "Vendor B").mkdir(parents=True)
    (folder / "Effects" / "Vendor A" / "Alpha.fst").write_bytes(b"alpha preset")
    (folder / "Effects" / "Vendor A" / "Alpha.png").write_bytes(b"\x89PNG alpha picture")
    (folder / "Effects" / "Vendor B" / "Beta.fst").write_bytes(b"beta preset")
    (folder / "Effects" / "Vendor B" / "Beta.nfo").write_bytes(b"ps_name=Beta\r\nBitmap=Beta.png")
    return folder


def test_success_deletes_staging_and_leaves_only_the_intended_changes(tmp_path):
    folder = make_tree(tmp_path)
    journal_root = tmp_path / "journal"
    alpha = folder / "Effects" / "Vendor A" / "Alpha.png"
    with FileTransaction("ok", root=journal_root) as txn:
        txn.save(alpha)
        alpha.write_bytes(b"new picture")
    assert alpha.read_bytes() == b"new picture"
    assert list(journal_root.iterdir()) == []            # the staging folder is gone
    assert set(snapshot(folder)) == {"Effects/", "Effects/Vendor A/", "Effects/Vendor B/",
                                     "Effects/Vendor A/Alpha.fst", "Effects/Vendor A/Alpha.png",
                                     "Effects/Vendor B/Beta.fst", "Effects/Vendor B/Beta.nfo"}


def test_exception_restores_every_original_byte_for_byte_and_removes_created(tmp_path):
    folder = make_tree(tmp_path)
    journal_root = tmp_path / "journal"
    before = snapshot(folder)
    alpha = folder / "Effects" / "Vendor A" / "Alpha.png"
    beta = folder / "Effects" / "Vendor B" / "Beta.nfo"
    created_dir = folder / "Effects" / "New vendor"
    created_file = folder / "Effects" / "Vendor B" / "Gamma.fst"
    with pytest.raises(RuntimeError, match="boom"):
        with FileTransaction("fail", root=journal_root) as txn:
            txn.save(alpha)
            alpha.write_bytes(b"changed")
            txn.save(beta)
            beta.unlink()
            txn.ensure_dir(created_dir)
            txn.save(created_file)
            created_file.write_bytes(b"new")
            raise RuntimeError("boom")
    assert snapshot(folder) == before                    # tree identical, byte for byte
    assert not created_dir.exists() and not created_file.exists()
    assert list(journal_root.iterdir()) == []            # no staging left


def test_nested_paths_and_a_path_saved_twice_keep_the_first_state(tmp_path):
    folder = make_tree(tmp_path)
    journal_root = tmp_path / "journal"
    before = snapshot(folder)
    alpha = folder / "Effects" / "Vendor A" / "Alpha.fst"
    with pytest.raises(ValueError):
        with FileTransaction("nested", root=journal_root) as txn:
            txn.save(alpha)
            alpha.write_bytes(b"first change")
            txn.save(alpha)                              # the second save must not capture "first change"
            alpha.write_bytes(b"second change")
            txn.save(folder / "Effects" / "Vendor A")    # a folder above the saved file
            txn.save(folder / "Effects" / ".." / "Effects" / "Vendor A" / "Alpha.fst")   # same path, other spelling
            raise ValueError("stop")
    assert snapshot(folder) == before


def test_crashed_process_is_rolled_back_by_recover(tmp_path):
    folder = make_tree(tmp_path)
    journal_root = tmp_path / "journal"
    before = snapshot(folder)
    target = folder / "Effects" / "Vendor A" / "Alpha.fst"
    script = (
        "import os, sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from app.file_txn import FileTransaction\n"
        "txn = FileTransaction('crash', root=Path(sys.argv[1])).__enter__()\n"
        "txn.save(Path(sys.argv[2]))\n"
        "txn.save(Path(sys.argv[2]).parent / 'New.fst')\n"
        "Path(sys.argv[2]).write_bytes(b'half written')\n"
        "Path(sys.argv[2]).parent.joinpath('New.fst').write_bytes(b'new')\n"
        "os._exit(3)\n"                                   # no commit, no rollback: a crash
    )
    done = subprocess.run([sys.executable, "-c", script, str(journal_root), str(target)], cwd=str(REPO),
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 3, done.stderr
    assert target.read_bytes() == b"half written"
    assert recover(journal_root) == 1
    assert snapshot(folder) == before
    assert list(journal_root.iterdir()) == []


def test_recover_leaves_a_running_transaction_alone(tmp_path):
    """Another live VEXT process (here, a child that is still working) keeps its journal."""
    folder = make_tree(tmp_path)
    journal_root = tmp_path / "journal"
    target = folder / "Effects" / "Vendor B" / "Beta.fst"
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from app.file_txn import FileTransaction\n"
        "txn = FileTransaction('busy', root=Path(sys.argv[1])).__enter__()\n"
        "txn.save(Path(sys.argv[2]))\n"
        "Path(sys.argv[2]).write_bytes(b'being changed')\n"
        "print('ready', flush=True)\n"
        "time.sleep(120)\n"
    )
    child = subprocess.Popen([sys.executable, "-c", script, str(journal_root), str(target)], cwd=str(REPO),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "ready"
        assert recover(journal_root) == 0
        assert target.read_bytes() == b"being changed"
        assert len(list(journal_root.iterdir())) == 1
    finally:
        child.kill()
        child.wait(timeout=30)
    assert recover(journal_root) == 1
    assert target.read_bytes() == b"beta preset"


def test_recover_leaves_this_process_open_transaction_alone(tmp_path):
    folder = make_tree(tmp_path)
    journal_root = tmp_path / "journal"
    target = folder / "Effects" / "Vendor A" / "Alpha.fst"
    txn = FileTransaction("open", root=journal_root).__enter__()
    txn.save(target)
    target.write_bytes(b"in progress")
    assert recover(journal_root) == 0
    assert target.read_bytes() == b"in progress"
    txn.rollback()
    assert target.read_bytes() == b"alpha preset"


def test_a_leftover_folder_of_a_finished_transaction_is_deleted(tmp_path):
    journal_root = tmp_path / "journal"
    leftover = journal_root / "20261101T000000Z-finished"
    leftover.mkdir(parents=True)
    (leftover / "saved").mkdir()
    (leftover / "saved" / "00000000").write_bytes(b"old copy")
    old = time.time() - 3600
    os.utime(leftover, (old, old))
    assert recover(journal_root) == 0
    assert not leftover.exists()


def test_directories_are_recreated_and_created_ones_removed(tmp_path):
    folder = make_tree(tmp_path)
    journal_root = tmp_path / "journal"
    before = snapshot(folder)
    vendor = folder / "Effects" / "Vendor B"
    deeper = folder / "Effects" / "Sub" / "Deeper"
    with pytest.raises(KeyError):
        with FileTransaction("dirs", root=journal_root) as txn:
            txn.save(vendor)                             # an existing folder: recorded, still there after
            txn.ensure_dir(deeper)                       # two folders it creates: removed again
            txn.save(deeper / "Made.fst")
            (deeper / "Made.fst").write_bytes(b"made")
            raise KeyError("dirs")
    assert snapshot(folder) == before
    assert vendor.is_dir() and not (folder / "Effects" / "Sub").exists()


def test_a_saved_folder_that_is_gone_again_is_recreated(tmp_path):
    folder = make_tree(tmp_path)
    journal_root = tmp_path / "journal"
    vendor = folder / "Effects" / "Vendor A"
    with pytest.raises(KeyError):
        with FileTransaction("gone", root=journal_root) as txn:
            txn.save(vendor)
            for child in vendor.iterdir():
                txn.save(child)
            for child in list(vendor.iterdir()):
                child.unlink()
            vendor.rmdir()
            raise KeyError("gone")
    assert sorted(p.name for p in vendor.iterdir()) == ["Alpha.fst", "Alpha.png"]


def test_nothing_is_created_beside_the_originals_after_success_or_failure(tmp_path):
    folder = make_tree(tmp_path)
    journal_root = tmp_path / "journal"
    expected = set(snapshot(folder))
    target = folder / "Effects" / "Vendor A" / "Alpha.fst"
    with FileTransaction("success", root=journal_root) as txn:
        txn.save(target)
        target.write_bytes(b"changed")
    assert set(snapshot(folder)) == expected
    with pytest.raises(OSError):
        with FileTransaction("failure", root=journal_root) as txn:
            txn.save(target)
            target.write_bytes(b"changed again")
            raise OSError("disk full")
    assert set(snapshot(folder)) == expected
    assert target.read_bytes() == b"changed"             # restored to what the successful change left


def test_restore_leaves_no_temporary_names_in_the_folder(tmp_path):
    folder = make_tree(tmp_path)
    journal_root = tmp_path / "journal"
    target = folder / "Effects" / "Vendor A" / "Alpha.png"
    with pytest.raises(RuntimeError):
        with FileTransaction("temp", root=journal_root) as txn:
            txn.save(target)
            target.unlink()
            raise RuntimeError("gone")
    assert target.read_bytes() == b"\x89PNG alpha picture"
    assert sorted(p.name for p in (folder / "Effects" / "Vendor A").iterdir()) == ["Alpha.fst", "Alpha.png"]


@pytest.mark.skipif(os.name != "nt", reason="file attributes are a Windows concept")
def test_hidden_and_read_only_attributes_come_back(tmp_path):
    import ctypes

    folder = make_tree(tmp_path)
    journal_root = tmp_path / "journal"
    target = folder / "Effects" / "Vendor B" / "Beta.nfo"
    ctypes.windll.kernel32.SetFileAttributesW(str(target), 0x2)   # hidden
    before_attrs = os.stat(target).st_file_attributes & 0x27
    with pytest.raises(RuntimeError):
        with FileTransaction("attrs", root=journal_root) as txn:
            txn.save(target)
            file_txn._clear_attrs(target)
            target.write_bytes(b"x")
            raise RuntimeError("stop")
    assert os.stat(target).st_file_attributes & 0x27 == before_attrs
    assert target.read_bytes() == b"ps_name=Beta\r\nBitmap=Beta.png"


def test_a_finished_transaction_cannot_record_more(tmp_path):
    journal_root = tmp_path / "journal"
    txn = FileTransaction("done", root=journal_root)
    with txn:
        pass
    with pytest.raises(RuntimeError):
        txn.save(tmp_path / "anything")
    txn.rollback()                                       # a second end is harmless
    txn.commit()
