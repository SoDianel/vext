"""Alphabetical index tests use temporary FL files only."""
from test_fl_database import catalog, record
from app import fl_index
import json
from pathlib import Path
import pytest


def test_scan_change_during_copy_never_replaces_current_index(catalog, monkeypatch):
    conn, root, _ = catalog
    nfo = record(root, 'Effects', 'Alpha', r'C:\Alpha.vst3')
    fl_index.rebuild(conn)
    marker = (root / 'VEXT' / fl_index._MARKER).read_bytes()
    copy = fl_index.shutil.copy2
    def changing_copy(src, dst):
        result = copy(src, dst)
        nfo.write_text(nfo.read_text() + '\nchanged=1\n')
        return result
    monkeypatch.setattr(fl_index.shutil, 'copy2', changing_copy)
    with pytest.raises(ValueError, match='scan changed'):
        fl_index.rebuild(conn, force=True)
    assert (root / 'VEXT' / fl_index._MARKER).read_bytes() == marker
    assert not list(root.glob('.vext-index-*'))


def test_groups_and_duplicate_names(catalog):
    conn, root, _ = catalog
    for n in reversed(range(65)):
        record(root, 'Effects', f'Plugin {n:02}', f'C:\\Plugins\\{n}.vst3')
    record(root, 'Effects', 'Plugin 00', 'C:\\Other\\0.dll', sub='VST')
    record(root, 'Generators', 'Synth', 'C:\\Plugins\\Synth.vst3')
    record(root, 'Effects', 'Ignore me', 'C:\\New.dll', sub='New')
    result = fl_index.rebuild(conn)
    assert result['plugins'] == 67 and result['groups'] == 4
    folders = sorted((root / 'VEXT' / 'Effects').iterdir())
    assert [len(list(p.glob('*.fst'))) for p in folders] == [30, 30, 6]
    assert len(list((root / 'VEXT').rglob('Plugin 00*.fst'))) == 2
    assert not list((root / 'VEXT').rglob('Ignore me.fst'))
    assert (root / 'Installed' / 'Effects' / 'VST3' / 'Plugin 00.fst').is_file()


def test_checksum_skips_unchanged_and_repairs_deleted_output(catalog):
    conn, root, _ = catalog
    nfo = record(root, 'Effects', 'Alpha', 'C:\\Alpha.vst3')
    first = fl_index.rebuild(conn)
    marker = root / 'VEXT' / fl_index._MARKER
    before = marker.stat().st_mtime_ns
    assert fl_index.rebuild(conn)['updated_at'] == first['updated_at']
    assert marker.stat().st_mtime_ns == before
    next((root / 'VEXT').rglob('*.fst')).unlink()
    fl_index.rebuild(conn)
    assert len(list((root / 'VEXT').rglob('*.fst'))) == 1
    nfo.with_suffix('.fst').write_bytes(b'Changed preset')
    assert fl_index.rebuild(conn)['signature'] != first['signature']
    nfo.unlink(); nfo.with_suffix('.fst').unlink()
    assert fl_index.rebuild(conn)['plugins'] == 0
    assert not list((root / 'VEXT').rglob('*.fst'))


def test_does_not_overwrite_unmanaged_folder(catalog):
    conn, root, _ = catalog
    record(root, 'Effects', 'Alpha', 'C:\\Alpha.vst3')
    custom = root / 'VEXT' / 'My preset.fst'
    custom.parent.mkdir(); custom.write_bytes(b'User preset')
    with pytest.raises(ValueError, match='not a managed index'):
        fl_index.rebuild(conn)
    assert custom.read_bytes() == b'User preset'


def test_failed_replacement_restores_previous_index(catalog, monkeypatch):
    conn, root, _ = catalog
    record(root, 'Effects', 'Alpha', 'C:\\Alpha.vst3')
    fl_index.rebuild(conn)
    record(root, 'Effects', 'Beta', 'C:\\Beta.vst3')
    from pathlib import Path
    rename = Path.rename
    def fail_stage(self, destination):
        if self.name.startswith('.vext-index-') and not self.name.endswith('-previous'):
            raise OSError('Locked folder')
        return rename(self, destination)
    monkeypatch.setattr(Path, 'rename', fail_stage)
    with pytest.raises(OSError, match='Locked folder'):
        fl_index.rebuild(conn)
    assert len(list((root / 'VEXT').rglob('*.fst'))) == 1
    assert json.loads((root / 'VEXT' / fl_index._MARKER).read_text())['plugins'] == 1


def test_background_subprocess_returns_status(catalog):
    conn, root, database = catalog
    record(root, 'Effects', 'Alpha', 'C:\\Alpha.vst3')
    conn.commit()
    fl_index.start(database=database)
    import time
    deadline = time.monotonic() + 20
    while fl_index.status()['state'] == 'indexing' and time.monotonic() < deadline:
        time.sleep(.05)
    assert fl_index.status()['state'] == 'current', fl_index.status()
    assert fl_index.status()['plugins'] == 1


def test_loading_and_dragging_resolve_to_indexed_copy(catalog):
    from app import fl_launch
    from test_fl_database import plugin
    conn,root,_=catalog
    binary=root/'binaries'/'Alpha.vst3';binary.parent.mkdir(parents=True);binary.write_bytes(b'fixture')
    pid=plugin(conn,binary,name='Alpha')
    record(root,'Effects','Alpha',binary)
    manifest=fl_index.rebuild(conn)
    key='Installed/Effects/VST3/Alpha.fst'
    mapped=manifest['entries'][key]['path']
    resolved=fl_launch.select_preset(conn,pid,key)
    assert resolved['key']==key
    assert resolved['path']==str(root/mapped)
    assert resolved['browser_key']==mapped
    assert resolved['route']==[root.name,*Path(mapped).parts[:-1],'Alpha']
    assert resolved['route'][1]=='VEXT'
    assert fl_launch.presets(conn,pid)[0]['path']==resolved['path']
    assert resolved['source_path']==str(root/key)


def test_index_mapping_preserves_duplicate_format_identity(catalog):
    from app import fl_launch
    conn,root,_=catalog
    record(root,'Effects','Same','C:\\Plugins\\First.vst3',sub='VST3')
    record(root,'Effects','Same','C:\\Plugins\\Second.dll',sub='VST')
    fl_index.rebuild(conn)
    a=fl_launch.preset_by_key(conn,'Installed/Effects/VST3/Same.fst')
    b=fl_launch.preset_by_key(conn,'Installed/Effects/VST/Same.fst')
    assert a['path']!=b['path']
    from app import fl_records
    assert fl_records.fields(Path(a['path']).with_suffix('.nfo'))['ps_file_filename_0'].endswith('First.vst3')
    assert fl_records.fields(Path(b['path']).with_suffix('.nfo'))['ps_file_filename_0'].endswith('Second.dll')


def test_changed_or_missing_index_copy_requires_reindex(catalog):
    from app import fl_launch
    conn,root,_=catalog
    source=record(root,'Effects','Alpha','C:\\Alpha.vst3')
    fl_index.rebuild(conn)
    key='Installed/Effects/VST3/Alpha.fst'
    target=Path(fl_launch.preset_by_key(conn,key)['path'])
    target.write_bytes(b'Changed copy')
    with pytest.raises(ValueError,match='Re-index'):
        fl_launch.preset_by_key(conn,key)
    fl_index.rebuild(conn,force=True)
    assert fl_launch.preset_by_key(conn,key)['route'][1]=='VEXT'
    source.write_text(source.read_text()+'ps_name=Different\n')
    with pytest.raises(ValueError,match='Re-index'):
        fl_launch.preset_by_key(conn,key)


def test_index_mapping_cannot_escape_managed_tree(catalog):
    from app import fl_launch
    conn,root,_=catalog
    record(root,'Effects','Alpha','C:\\Alpha.vst3')
    fl_index.rebuild(conn)
    marker=root/'VEXT'/fl_index._MARKER
    data=json.loads(marker.read_text())
    data['entries']['Installed/Effects/VST3/Alpha.fst']['path']='VEXT/../Installed/Effects/VST3/Alpha.fst'
    marker.write_text(json.dumps(data))
    with pytest.raises(ValueError,match='Invalid VEXT index'):
        fl_launch.preset_by_key(conn,'Installed/Effects/VST3/Alpha.fst')
