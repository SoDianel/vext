# File safety: no visible backups

## Policy

VEXT never creates a backup, copy or duplicate that the user can see. That covers FL Studio's
Plugin database (`Effects`, `Generators`, the browse tree), plugin folders and Documents. A change
to those files either succeeds and leaves nothing behind, or is rolled back to the exact previous
state.

## The transaction (`app/file_txn.py`)

A multi-file change runs inside `FileTransaction`:

```python
with FileTransaction("fl-organize") as txn:
    txn.save(path)          # before the first change to `path` (file, folder, or a path not yet made)
    path.write_bytes(new)
```

- `save(path)` copies the file's bytes to a blob and records its attributes and modification time in
  a journal, then fsyncs the journal, all before the change. A path that does not exist yet is recorded
  as created. Saving the same path twice keeps the first state.
- `ensure_dir(path)` creates missing folders and records each one.
- Leaving the block normally commits: the journal is deleted first, then the staging folder.
- An exception rolls back: each saved path is written back to a temporary name in its own folder and
  replaced over the original (so every path is restored atomically); created paths are removed (a
  folder only when empty); the staging folder is deleted; the exception is re-raised. If a path cannot
  be restored, its journal is kept and retried at the next start.
- A folder that is saved is recorded as existing. Its contents are not copied: save each file the
  change will touch.

## Crash recovery

The journal lives in `PROJECT_ROOT\tmp\txn\<id>\journal.jsonl` (`PROJECT_ROOT` is VEXT's data folder,
`%APPDATA%\com.vext.app` in the desktop app). If VEXT dies mid-change, the next start calls
`file_txn.recover()` (in `app/web.py`, `_deferred_services`, before any service reads the plugin
database). It rolls back journals whose process is gone. Journals of transactions still running,
in this process or another live VEXT, are left alone. A folder with no readable journal, and older than
ten minutes, is junk and is deleted.

## What uses it

| Operation | Function (`app/fl_reorganize.py`) |
|---|---|
| Organize (move/file entries, pictures) | `apply` |
| Repair browse-tree entries | `repair` |
| Fix one or all pictures | `fix_pictures`, `fix_all_pictures` |
| Resize one or all thumbnails | `resize_pictures`, `resize_all_pictures` |
| Refresh thumbnails of changed or removed pictures | `refresh_for_plugins` |
| Add a detected plugin to the browse tree | `add_detected` |

## Thumbnails

- A replaced thumbnail is replaced in place. No copy of it is kept, except:
- **FL-native plugins** (their `.nfo` binary path is `%FLPath%\...`): their original thumbnail is
  copied once to `PROJECT_ROOT\data\originals\native\` before VEXT first replaces it, keyed by the plugin's
  binary path and preset name. It is never shown in FL's folder.
- A resize of a native thumbnail is derived from that original while the thumbnail is still FL's
  picture or a resize VEXT made. If the owner put another picture there, the resize uses that picture.
- A plugin with no VEXT picture keeps its native original if one exists.

## Legacy folders

Earlier versions left `Organization.vext-backup-…` and `Thumbnails.vext-backup-…` folders in FL's
Plugin database. They are not deleted automatically, since one may be the only copy of an earlier
organization. Configuration > Storage lists them as "Old VEXT backups (from earlier versions)" and
deletes them only when asked.

## What the user can see

- Organized and resized entries in `Effects` and `Generators`, as before.
- Nothing named `*backup*` (or left as a `.vext-restore` or journal file) beside them. A restore uses a
  temporary name for a moment, and that name is removed by the replace.
- Picture history for plugin pictures (Undo picture change) lives under `PROJECT_ROOT\backups\pictures`,
  outside FL's folders and not part of this change.

## Tests

`tools/tests/test_file_txn.py` covers the transaction contract, crash recovery and the rule that nothing
is created beside the originals. `tools/tests/test_fl_database.py` runs forced failures in the middle of
the organization, thumbnail and resize operations and checks that the tree is identical afterwards, and
that no backup-named item exists after success.
