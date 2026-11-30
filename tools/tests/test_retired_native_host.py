"""FL catalog entries remain discoverable; only standard plugin formats can run."""
import os
from pathlib import Path
import sys
import tempfile
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
WORK = tempfile.TemporaryDirectory(prefix='vext-retired-native-')
os.environ.setdefault('VEXT_ROOT', WORK.name)

from app import host_worker as worker, plugin_host as host


@pytest.mark.parametrize('fmt', ['FL-NATIVE', 'AAX'])
def test_unsupported_formats_cannot_start_any_host(fmt):
    row = dict(id=1, host_path='nonexistent.dll', format=fmt, name='Fixture',
               status='ok', status_reason=None, bitness=64)
    with mock.patch.object(host, '_spawn_worker') as spawn:
        assert host._host_issue(row, set(), {})['code'] == 'format'
        with pytest.raises(host.HostError, match="can't be hosted"):
            host.launch_target(row['host_path'], fmt)
        with pytest.raises(host.HostError, match="can't be hosted"):
            host.open_plugin(1, row['host_path'], fmt, row['name'])
        with pytest.raises(host.HostError, match="can't be hosted"):
            host.open_graph_instance(1, row['host_path'], fmt, row['name'])
        with mock.patch.dict(host._pictures, cancelled=False):
            assert host._capture_one(row)['code'] == 'format'
        spawn.assert_not_called()


@pytest.mark.parametrize('fmt', ['FL-NATIVE', 'AAX'])
@pytest.mark.parametrize('extra', [[], ['--probe'], ['--capture', 'preview.png'], ['--graph'],
                                   ['--capture', 'preview.png', '--native-capture']])
def test_worker_rejects_unsupported_formats_before_touching_dlls(fmt, extra):
    opts = worker._options(['--format', fmt, *extra])
    with mock.patch.object(worker, '_add_dll_dirs') as dll_dirs:
        with pytest.raises(worker.LoadError) as err:
            worker._load('nonexistent.dll', opts)
        assert err.value.code == 'format'
        dll_dirs.assert_not_called()


@pytest.mark.parametrize('fmt,path', [
    ('VST2', 'C:/VST/FL Studio VSTi.dll'),
    ('VST3', 'C:/VST3/FL Studio VSTi.vst3'),
])
def test_official_fl_studio_vsti_uses_standard_host(fmt, path):
    with mock.patch.object(host.os.path, 'exists', return_value=True), \
            mock.patch.object(host.os.path, 'isdir', return_value=False), \
            mock.patch.object(host, 'last_result', return_value=None):
        binary, args = host.launch_target(path, fmt, 'FL Studio VSTi')
        assert binary == path
        assert args[:4] == ['--format', fmt, '--hint', 'FL Studio VSTi']
        assert '--native-data' not in args
        row = dict(format=fmt, host_path=path, status='ok', status_reason=None, bitness=64)
        assert host._host_issue(row, set(), {}) is None


def test_vst3_launch_has_no_route_argument():
    path, args = host.launch_target('FL Studio VSTi.vst3', 'VST3')
    assert path == 'FL Studio VSTi.vst3'
    assert '--vst3-route' not in args and not hasattr(host, 'vst3_route')


def test_native_adapter_is_absent_from_build_and_package():
    for name in ['app/fl_native.py', 'app/fl_native_worker.py', 'app/hosting/fl_native.cpp',
                 'app/hosting/native_prompt.h', 'app/hosting/native_overlay.py',
                 'app/hosting/fl-native-compat.json', 'tools/build/build_fl_native.ps1']:
        assert not (ROOT / name).exists(), name
    for name in ['vext-backend.spec', 'tools/build/build_sidecar.ps1', 'tools/build/build_release.ps1']:
        text = (ROOT / name).read_text(encoding='utf-8')
        assert 'fl-native' not in text and 'fl_native' not in text
