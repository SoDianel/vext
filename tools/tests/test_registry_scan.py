from contextlib import nullcontext
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import registry_scan as scan


def test_uninstall_inaccessible_keys_missing_names_and_match_priority(monkeypatch, tmp_path):
    monkeypatch.setattr(scan, '_UNINSTALL_ROOTS', [('HKLM', 1, 'missing'), ('HKCU', 2, 'base')])
    def open_key(hive, name):
        if name in ('missing', 'locked'):
            raise OSError('denied')
        return nullcontext(name)
    keys = ['locked', 'empty', 'name', 'publisher', 'other']
    def enum(key, index):
        if index >= len(keys):
            raise OSError('end')
        return keys[index]
    values = {'name': {'DisplayName': 'Super Synth', 'Publisher': 'Acme', 'InstallLocation': str(tmp_path)},
              'publisher': {'DisplayName': 'Other instrument', 'Publisher': 'Acme'},
              'other': {'DisplayName': 'Unrelated', 'Publisher': 'Elsewhere'}}
    monkeypatch.setattr(scan.winreg, 'OpenKey', open_key)
    monkeypatch.setattr(scan.winreg, 'EnumKey', enum)
    monkeypatch.setattr(scan, '_read_value', lambda key, field: values.get(key.enter_result, {}).get(field))
    out = scan.find_uninstall_entries('Acme', 'Super-Synth')
    assert [r['match_reason'] for r in out] == ['name', 'vendor']
    assert [r['install_location_exists'] for r in out] == [True, None]
    assert [r['key_path'] for r in out] == ['base\\name', 'base\\publisher']
    assert scan.find_uninstall_entries('', '') == []
