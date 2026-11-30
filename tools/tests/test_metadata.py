"""PE and bundle behavior before complexity extraction; no real DLLs loaded."""
from pathlib import Path
import sys
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import metadata


def test_bundle_known_architecture_precedes_recursive_fallback(tmp_path):
    assert metadata.find_bundle_binary(tmp_path, 'a.vst3') is None
    fallback = tmp_path / 'Contents' / 'other' / 'a.VST3'
    fallback.parent.mkdir(parents=True)
    fallback.write_bytes(b'fallback')
    assert metadata.find_bundle_binary(tmp_path, 'a.vst3') == fallback
    preferred = tmp_path / 'Contents' / 'x86_64-win' / 'b.vst3'
    preferred.parent.mkdir()
    preferred.write_bytes(b'preferred')
    assert metadata.find_bundle_binary(tmp_path, 'a.vst3') == preferred
    assert metadata.find_bundle_binary(tmp_path, 'a.dll') is None


def test_pe_tables_keep_prior_nonempty_values_and_close(monkeypatch):
    closed = []
    tables = [NS(entries={b'CompanyName': b'Acme', b'ProductVersion': b'1'}),
              NS(entries={b'CompanyName': b'', b'ProductName': b'Synth'})]
    pe = NS(FILE_HEADER=NS(Machine=0xAA64),
            FileInfo=[[NS(Key=b'Other'), NS(Key=b'StringFileInfo', StringTable=tables)]],
            parse_data_directories=lambda **kw: None, close=lambda: closed.append(True))
    monkeypatch.setattr(metadata.pefile, 'PE', lambda *a, **kw: pe)
    out = metadata.parse_pe_version_info(Path('fake.dll'))
    assert (out['company'], out['product_name'], out['product_version'], out['bitness']) == ('Acme', 'Synth', '1', 64)
    assert out['file_version'] is None and closed == [True]
    pe.FileInfo = [[NS(Key=b'StringFileInfo', StringTable=[NS(entries=None)])]]
    assert metadata.parse_pe_version_info(Path('fake.dll'))['company'] is None
    assert closed == [True, True]


def test_export_decoration_unwrapping(monkeypatch):
    metadata._lacks_vst2_entry.cache_clear()
    names = [b'_VSTPluginMain@24']
    pe = NS(parse_data_directories=lambda **kw: None, close=lambda: None,
            DIRECTORY_ENTRY_EXPORT=NS(symbols=[NS(name=n) for n in names]))
    monkeypatch.setattr(metadata.pefile, 'PE', lambda *a, **kw: pe)
    assert metadata._lacks_vst2_entry('fake', 1, 1) is False
    pe.DIRECTORY_ENTRY_EXPORT.symbols = [NS(name=b'Helper')]
    assert metadata._lacks_vst2_entry('fake', 2, 1) is True
    metadata._lacks_vst2_entry.cache_clear()
