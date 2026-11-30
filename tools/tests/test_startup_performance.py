"""Startup/cache regressions with isolated data and no real MIDI or plugins."""
import asyncio
import os
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-startup-test-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import db, fl_launch, web


def test_optional_device_start_does_not_block_readiness_and_shutdown_waits():
    started, release = threading.Event(), threading.Event()
    calls = []
    def slow_device():
        started.set()
        assert release.wait(3)
        calls.append('opened')
    async def scenario():
        await web._schedule_services()
        assert await asyncio.to_thread(started.wait, 2)
        assert web.backend_ready() == {'ready': True}
        shutdown = asyncio.create_task(web._stop_midi_monitor())
        await asyncio.sleep(0)
        assert not shutdown.done(), 'Do not close devices while startup is still opening them'
        release.set()
        await shutdown
    with patch.object(web, '_check_runtime_startup', lambda: None), \
         patch.object(web, '_start_midi_monitor', slow_device), \
         patch.object(web, '_start_plugin_watch', lambda: calls.append('watch')), \
         patch.object(web, '_start_waves_watch', lambda: calls.append('waves')), \
         patch.object(web, '_startup_housekeeping', lambda: calls.append('housekeeping')), \
         patch.object(web.plugin_watch, 'stop'), patch.object(web.waves_watch, 'stop'), \
         patch.object(web.midi_watch, 'shutdown', lambda: calls.append('closed')), \
         patch.object(web.virtual_midi_service, 'stop'):
        asyncio.run(scenario())
    assert calls == ['opened', 'closed']


def test_bubble_snapshot_reuse_database_invalidation_and_expiry(tmp_path):
    path = str(tmp_path / 'plugins.db')
    db.init_db(path)
    fl_launch._library_cache.clear()
    with db.connect(path) as conn:
        db.set_setting(conn, 'fl_plugin_db_root', str(tmp_path / 'Installed'))
    with patch.object(fl_launch, '_library_plugins', return_value=[{'name': 'Fixture'}]) as build, \
         patch.object(fl_launch.time, 'monotonic', return_value=10) as clock:
        with db.connect(path) as conn:
            result = fl_launch.library_plugins(conn)
        result[0]['name'] = 'Changed by caller'
        with db.connect(path) as conn:
            assert fl_launch.library_plugins(conn)[0]['name'] == 'Fixture'
        assert build.call_count == 1
        with db.connect(path) as conn:
            db.set_setting(conn, 'fixture_change', '1')
        with db.connect(path) as conn:
            fl_launch.library_plugins(conn)
        assert build.call_count == 2
        clock.return_value = 16
        with db.connect(path) as conn:
            fl_launch.library_plugins(conn)
        assert build.call_count == 3
