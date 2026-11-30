from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import full_scan


def test_scan_prunes_known_ignored_bundles_and_filters_dlls(tmp_path, monkeypatch):
    monkeypatch.setattr(full_scan, 'FULL_C_ROOT', str(tmp_path))
    for name in ('known', 'ignored', 'Synth.vst3', 'VstPlugins', 'ordinary'):
        (tmp_path / name).mkdir()
        (tmp_path / name / 'test.dll').write_bytes(b'123')
    (tmp_path / 'Effect.clap').write_bytes(b'12')
    known = {str(tmp_path).lower() + '\\known'}
    ignored = {str(tmp_path).lower() + '\\ignored'}
    out = full_scan.scan_full_c(known, ignored)
    assert {(r['name'], r['format_guess']) for r in out} == {('Synth', 'VST3'), ('Effect', 'CLAP'), ('test', 'VST2?')}
    assert next(r for r in out if r['name'] == 'Effect')['size_bytes'] == 2
    assert next(r for r in out if r['name'] == 'test')['host_path'].endswith('VstPlugins\\test.dll')
