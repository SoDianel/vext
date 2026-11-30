"""Deterministic watcher characterization: no threads, native handles or real database."""
from contextlib import contextmanager
from types import SimpleNamespace
import threading

import pytest

from app import plugin_watch as watch


class WatchHarness:
    def __init__(self, monkeypatch, tmp_path, steps, *, native=True):
        self.now = 100.0
        self.steps = iter(steps)
        self.calls = []
        self.enabled = True
        self.busy = False
        self.finished = 0.0
        self.listing = {'root': {'root/plugin': 1}}
        self.known = {'root/plugin'}
        self.resources = {'installed': {}, 'browser': {}, 'pictures': {}}
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.force = threading.Event()
        self.wake.set()
        root = SimpleNamespace(host_path=str(tmp_path))
        self.roots = [root]
        harness = self

        class Watches:
            def __init__(self, kernel):
                self.paths = None

            def set(self, paths):
                changed = self.paths != paths
                self.paths = paths
                return changed

            def close(self):
                harness.calls.append(('close', harness.now))
                self.paths = None

            def wait(self):
                return harness.advance()

        @contextmanager
        def connect(path):
            self.calls.append(('db', self.now))
            yield object()

        def snapshot(roots):
            self.calls.append(('listing', self.now))
            return {key: dict(value) for key, value in self.listing.items()}

        def scan():
            self.calls.append(('scan', self.now))
            self.known = set().union(*[set(v) for v in self.listing.values()])

        def kernel():
            if not native:
                raise OSError('no notifications')
            return object()

        monkeypatch.setattr(watch, '_kernel32', kernel)
        monkeypatch.setattr(watch, '_Watches', Watches)
        monkeypatch.setattr(watch, '_stop', self.stop)
        monkeypatch.setattr(watch, '_wake', self.wake)
        monkeypatch.setattr(watch, '_force', self.force)
        monkeypatch.setattr(watch, 'STARTUP_DELAY_S', 0)
        monkeypatch.setattr(watch.time, 'monotonic', lambda: self.now)
        monkeypatch.setattr(watch.db, 'connect', connect)
        monkeypatch.setattr(watch.db, 'get_setting', lambda *args: str(tmp_path / 'Installed'))
        monkeypatch.setattr(watch.db, 'scan_roots_as_objects', lambda conn: self.roots)
        monkeypatch.setattr(watch, '_enabled', lambda conn: self.enabled)
        monkeypatch.setattr(watch, '_listing', snapshot)
        monkeypatch.setattr(watch, '_resources', lambda conn: {k: dict(v) for k, v in self.resources.items()})
        monkeypatch.setattr(watch, '_catalog_paths', lambda conn: (self.known, set(), set()))
        monkeypatch.setattr(watch, '_auto_scan', scan)
        monkeypatch.setattr(watch, '_changed_resources', lambda: self.calls.append(('resources', self.now)))
        monkeypatch.setattr(watch.scan_service, 'scan_running', lambda: self.busy)
        monkeypatch.setattr(watch.scan_service, 'last_scan_finished', 0.0)
        monkeypatch.setattr(self.wake, 'wait', lambda timeout: self.advance())
        self.monkeypatch = monkeypatch

    def advance(self):
        try:
            delta, notified, action = next(self.steps)
        except StopIteration:
            self.stop.set()
            return False
        self.now += delta
        if action:
            action(self)
        self.monkeypatch.setattr(watch.scan_service, 'last_scan_finished', self.finished)
        return notified

    def times(self, kind):
        return [time for call, time in self.calls if call == kind]


def test_startup_install_and_busy_settle_preserve_database_order(monkeypatch, tmp_path):
    h = WatchHarness(monkeypatch, tmp_path, [
        (1, False, lambda h: setattr(h, 'busy', True)),
        (1, False, None),
        (1, False, lambda h: setattr(h, 'busy', False)),
    ])
    h.known = set()
    watch._run()
    assert h.times('scan') == [103]
    assert h.times('listing') == [100, 103, 103]
    assert h.calls[:3] == [('db', 100), ('listing', 100), ('db', 100)]
    assert h.calls[-1] == ('close', 103)


def test_burst_settle_maximum_and_poll_fallback(monkeypatch, tmp_path):
    def install(h):
        h.listing['root']['root/new'] = 2
    h = WatchHarness(monkeypatch, tmp_path, [(2, False, None)] +
                     [(1, True, install)] * 9 + [(10, False, None)])
    watch._run()
    assert h.times('scan') == [111]
    assert h.times('listing') == [100, 102, 111, 111, 121]


@pytest.mark.parametrize('area,expected', [('installed', 'scan'), ('browser', 'resources'), ('pictures', 'resources')])
def test_resource_database_transitions(monkeypatch, tmp_path, area, expected):
    def change(h):
        h.resources[area]['file'] = (1, 2)
    h = WatchHarness(monkeypatch, tmp_path, [(2, False, None), (1, True, change), (2, False, None)])
    watch._run()
    assert h.times(expected) == [105]
    assert h.times('scan' if expected == 'resources' else 'resources') == []


def test_recent_scan_suppresses_update_but_not_new_install(monkeypatch, tmp_path):
    def update(h):
        h.listing['root']['root/plugin'] = 2
        h.finished = h.now
    def install(h):
        h.listing['root']['root/new'] = 3
        h.finished = h.now
    h = WatchHarness(monkeypatch, tmp_path, [(2, False, update), (1, True, install), (2, False, None)])
    watch._run()
    assert h.times('resources') == [102]
    assert h.times('scan') == [105]


def test_disable_reenable_retains_forced_scan_until_idle(monkeypatch, tmp_path):
    def disable(h):
        h.enabled = False
        h.force.set()
        h.wake.set()
    def enable(h):
        h.enabled = True
        h.busy = True
        h.wake.set()
    h = WatchHarness(monkeypatch, tmp_path, [(2, False, disable), (1, False, enable),
                     (1, False, lambda h: setattr(h, 'busy', False))])
    watch._run()
    assert h.times('scan') == [104]
    assert not h.force.is_set()
    assert h.times('close') == [102, 104]


def test_fallback_stop_and_exception_cleanup(monkeypatch, tmp_path):
    h = WatchHarness(monkeypatch, tmp_path, [(2, False, None)], native=False)
    watch._run()
    assert h.times('listing') == [100, 102]
    assert h.times('close') == []
    h = WatchHarness(monkeypatch, tmp_path, [(2, False, None)])
    monkeypatch.setattr(watch, '_catalog_paths', lambda conn: (_ for _ in ()).throw(RuntimeError('database')))
    with pytest.raises(RuntimeError, match='database'):
        watch._run()
    assert h.calls[-1] == ('close', 102)


def test_stop_during_startup_never_opens_database(monkeypatch, tmp_path):
    h = WatchHarness(monkeypatch, tmp_path, [])
    h.stop.set()
    watch._run()
    assert h.calls == []


def test_new_root_refresh_restarts_settle_interval(monkeypatch, tmp_path):
    second = tmp_path / 'second'
    second.mkdir()
    def add_root(h):
        h.roots.append(SimpleNamespace(host_path=str(second)))
        h.wake.set()
    h = WatchHarness(monkeypatch, tmp_path, [(2, False, None), (1, False, add_root),
                                          (1, False, None), (1, False, None)])
    watch._run()
    assert h.times('listing') == [100, 102, 105]
    assert ('db', 103) in h.calls
    assert h.times('scan') == []


def test_fallback_periodic_poll_and_notification_stop(monkeypatch, tmp_path):
    h = WatchHarness(monkeypatch, tmp_path, [(2, False, None), (10, False, None)], native=False)
    watch._run()
    assert h.times('listing') == [100, 102, 112]
    h = WatchHarness(monkeypatch, tmp_path, [(1, False, lambda h: h.stop.set())])
    watch._run()
    assert h.times('listing') == [100]
    assert h.calls[-1] == ('close', 101)
