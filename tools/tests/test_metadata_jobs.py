"""Local metadata jobs: one at a time, scan lock, Stop, per-item states, saved history. Fake runners."""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-metajobs-tests-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from app import db, metadata_jobs, scan_service


@pytest.fixture
def path(tmp_path):
    p = str(tmp_path / 'db.sqlite')
    db.init_db(p)
    metadata_jobs._jobs.clear()
    return p


def wait_for(cond, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def finished(job_id):
    return wait_for(lambda: not metadata_jobs.snapshot(job_id)['running'])


def saved(path, job_id):
    with db.connect(path) as conn:
        return {j['id']: j for j in metadata_jobs.list_saved(conn)}.get(job_id)


def test_items_run_in_order_and_failures_do_not_end_the_job(path):
    seen = []

    def runner(conn, item):
        seen.append(item)
        if item == 2:
            raise ValueError('not found: the next scan removes it')
        if item == 3:
            raise metadata_jobs.ItemSkipped('in quarantine')

    job = metadata_jobs.start('rescan', 'vendor', [1, 2, 3, 4], runner, {'x': 1}, db_path=path)
    assert finished(job)
    snap = metadata_jobs.snapshot(job)
    assert seen == [1, 2, 3, 4]
    assert snap['kind'] == 'local' and snap['verb'] == 'rescan' and snap['section'] == 'vendor'
    assert snap['state'] == 'done' and snap['total'] == 4 and not snap['waiting_for_scan']
    assert snap['counts'] == {'queued': 0, 'running': 0, 'done': 2, 'failed': 1, 'skipped': 1}
    by_id = {i['id']: i for i in snap['items']}
    assert by_id[2]['state'] == 'failed' and 'not found' in by_id[2]['error']
    assert by_id[3]['state'] == 'skipped' and by_id[3]['error'] == 'in quarantine'
    row = saved(path, job)
    assert row['state'] == 'done' and row['kind'] == 'local' and row['options'] == {'x': 1}
    assert row['counts']['failed'] == 1


def test_a_failed_item_rolls_back_its_writes_but_earlier_ones_stay(path):
    with db.connect(path) as conn:
        conn.execute("CREATE TABLE t(v)")

    def runner(conn, item):
        conn.execute("INSERT INTO t VALUES (?)", (item,))
        if item == 2:
            raise RuntimeError('boom')

    job = metadata_jobs.start('reanalyze', None, [1, 2, 3], runner, db_path=path)
    assert finished(job)
    with db.connect(path) as conn:
        assert [r[0] for r in conn.execute("SELECT v FROM t ORDER BY v")] == [1, 3]


def test_only_one_local_job_at_a_time_and_stop_skips_the_rest(path):
    gate = threading.Event()
    seen = []

    def runner(conn, item):
        seen.append(item)
        gate.wait(5)

    job = metadata_jobs.start('rescan', None, [1, 2, 3], runner, db_path=path)
    assert wait_for(lambda: seen == [1])
    with pytest.raises(metadata_jobs.JobBusy, match='A re-scan is running. Wait for it or stop it.'):
        metadata_jobs.start('reanalyze', None, [9], runner, db_path=path)
    metadata_jobs.stop(job)
    assert metadata_jobs.snapshot(job)['stop_requested']
    gate.set()
    assert finished(job)
    snap = metadata_jobs.snapshot(job)
    assert seen == [1] and snap['state'] == 'stopped'
    assert snap['counts']['done'] == 1 and snap['counts']['skipped'] == 2
    assert saved(path, job)['state'] == 'stopped'
    again = metadata_jobs.start('reanalyze', None, [9], lambda c, i: None, db_path=path)   # free again
    assert finished(again)


def test_the_job_waits_for_the_scan_lock(path):
    ran = []
    assert scan_service._scan_lock.acquire(timeout=2)
    try:
        job = metadata_jobs.start('rescan', None, [1], lambda c, i: ran.append(i), db_path=path)
        assert wait_for(lambda: metadata_jobs.snapshot(job)['waiting_for_scan'])
        time.sleep(0.4)
        assert ran == []
    finally:
        scan_service._scan_lock.release()
    assert finished(job)
    assert ran == [1] and not metadata_jobs.snapshot(job)['waiting_for_scan']


def test_stop_while_waiting_for_the_scan_runs_nothing(path):
    ran = []
    assert scan_service._scan_lock.acquire(timeout=2)
    try:
        job = metadata_jobs.start('rescan', None, [1, 2], lambda c, i: ran.append(i), db_path=path)
        assert wait_for(lambda: metadata_jobs.snapshot(job)['waiting_for_scan'])
        metadata_jobs.stop()
        assert finished(job)
    finally:
        scan_service._scan_lock.release()
    snap = metadata_jobs.snapshot(job)
    assert ran == [] and snap['state'] == 'stopped' and snap['counts']['skipped'] == 2


def test_commits_every_25_items(path, monkeypatch):
    commits = []
    monkeypatch.setattr(metadata_jobs, 'COMMIT_EVERY', 5)
    real = metadata_jobs._process

    def spy(job, runner, conn, finalize=None):
        class Spy:
            def __getattr__(self, name):
                return getattr(conn, name)

            def commit(self):
                commits.append(1)
                conn.commit()
        return real(job, runner, Spy(), finalize)
    monkeypatch.setattr(metadata_jobs, '_process', spy)
    job = metadata_jobs.start('rescan', None, list(range(12)), lambda c, i: None, db_path=path)
    assert finished(job)
    assert len(commits) >= 3          # after items 5 and 10, and at the end


def test_item_states_are_saved_throttled_and_at_the_end(path, monkeypatch):
    monkeypatch.setattr(metadata_jobs, 'FLUSH_INTERVAL', 0.05)
    gate = threading.Event()

    def runner(conn, item):
        if item == 2:
            gate.wait(5)
        time.sleep(0.08)

    real = metadata_jobs.JobWriter.__init__

    def init(self, db_path, job_id, interval=0.05):
        real(self, db_path, job_id, interval)
    monkeypatch.setattr(metadata_jobs.JobWriter, '__init__', init)
    job = metadata_jobs.start('rescan', 'vendor', [1, 2, 3], runner, db_path=path)
    assert saved(path, job)['state'] == 'running'          # written on start
    assert wait_for(lambda: saved(path, job)['counts']['done'] >= 1)
    gate.set()
    assert finished(job)
    assert saved(path, job)['counts']['done'] == 3


def test_restart_marks_running_jobs_interrupted_and_dismiss_forgets_them(path):
    with db.connect(path) as conn:
        conn.execute("INSERT INTO metadata_jobs (id, kind, verb, items, state, created_at) "
                     "VALUES ('b1','ai','investigate','[]','running','t1'), "
                     "('m1','local','rescan','[]','done','t2')")
        assert metadata_jobs.mark_interrupted(conn) == 1
    with db.connect(path) as conn:
        states = {j['id']: j['state'] for j in metadata_jobs.list_saved(conn)}
        assert states == {'b1': 'interrupted', 'm1': 'done'}
        assert [j['id'] for j in metadata_jobs.list_saved(conn, 'interrupted')] == ['b1']
    assert metadata_jobs.dismiss('b1', db_path=path) is True
    assert metadata_jobs.dismiss('b1', db_path=path) is False
    assert saved(path, 'b1') is None
    # ids stay unique after a restart
    with db.connect(path) as conn:
        conn.execute("INSERT INTO metadata_jobs (id, kind, verb, items, state, created_at) "
                     "VALUES ('m7','local','rescan','[]','done','t3')")
    job = metadata_jobs.start('rescan', None, [1], lambda c, i: None, db_path=path)
    assert int(job[1:]) > 7
    assert finished(job)


def test_only_the_last_20_finished_jobs_are_kept_interrupted_ones_stay(path):
    with db.connect(path) as conn:
        for n in range(25):
            conn.execute("INSERT INTO metadata_jobs (id, kind, verb, items, state, created_at) VALUES (?,?,?,?,?,?)",
                         (f'm{n}', 'local', 'rescan', '[]', 'done', f'2026-01-01T00:00:{n:02d}'))
        conn.execute("INSERT INTO metadata_jobs (id, kind, verb, items, state, created_at) "
                     "VALUES ('b0','ai','investigate','[]','interrupted','2025-01-01')")
        metadata_jobs.prune(conn)
        ids = {r[0] for r in conn.execute("SELECT id FROM metadata_jobs")}
    assert len(ids) == 21 and 'b0' in ids and 'm0' not in ids and 'm24' in ids


def test_a_running_job_cannot_be_dismissed(path):
    gate = threading.Event()
    job = metadata_jobs.start('rescan', None, [1], lambda c, i: gate.wait(5), db_path=path)
    assert wait_for(lambda: metadata_jobs.snapshot(job)['counts']['running'] == 1)
    assert metadata_jobs.dismiss(job, db_path=path) is False
    gate.set()
    assert finished(job)


def test_bad_calls(path):
    with pytest.raises(ValueError):
        metadata_jobs.start('recapture', None, [1], lambda c, i: None, db_path=path)
    with pytest.raises(ValueError):
        metadata_jobs.start('rescan', None, [], lambda c, i: None, db_path=path)


def test_changes_are_saved_and_duplicate_items_run_once(path):
    seen = []

    def runner(conn, item):
        seen.append(item)
        return {'vendor': [None, 'Acme']}

    job = metadata_jobs.start('rescan', 'vendor', [1, 1, 2], runner, db_path=path)
    assert finished(job)
    assert wait_for(lambda: saved(path, job)['state'] == 'done')
    assert seen == [1, 2]
    assert saved(path, job)['items'][0]['changed'] == {'vendor': [None, 'Acme']}


def test_finalize_changes_are_in_the_result_and_saved_history(path):
    job = metadata_jobs.start('reanalyze', 'type', [1], lambda c, i: None,
                              db_path=path, finalize=lambda c, ids: {1: ['plugin_type']})
    assert finished(job)
    assert wait_for(lambda: saved(path, job)['state'] == 'done')
    assert metadata_jobs.snapshot(job)['items'][0]['changed'] == ['plugin_type']
    assert saved(path, job)['items'][0]['changed'] == ['plugin_type']


def test_startup_hashes_only_current_unhashed_pictures_without_changing_them(path, monkeypatch, tmp_path):
    import hashlib
    from app import pictures, plugin_host
    image_paths = {}
    monkeypatch.setattr(plugin_host, 'image_path', lambda host: str(image_paths[host]))
    with db.connect(path) as conn:
        for i in range(1, 4):
            host = rf'C:\x\P{i}.vst3'
            image = tmp_path / f'image-{i}.png'
            image.write_bytes(f'picture {i}'.encode())
            image_paths[host] = image
            conn.execute("INSERT INTO plugins(name, normalized_name, format, host_path, status, scanned_at) "
                         "VALUES (?,?,'VST3',?,'ok','today')", (f'P{i}', f'p{i}', host))
            pictures.record_source(conn, host, 'capture', owner_set=1,
                                   sha1='already-known' if i == 3 else None)
        # A stale metadata record is not the current picture and must stay protected.
        conn.execute("UPDATE picture_meta SET mtime=0 WHERE key='image-2'")
    job = metadata_jobs.start_picture_backfill(path)
    assert job and finished(job)
    with db.connect(path) as conn:
        got = {r[0]: (r[1], r[2]) for r in conn.execute('SELECT key, sha1, owner_set FROM picture_meta')}
    assert got == {'image-1': (hashlib.sha1(b'picture 1').hexdigest(), 1),
                   'image-2': (None, 1), 'image-3': ('already-known', 1)}
    assert image_paths[r'C:\x\P1.vst3'].read_bytes() == b'picture 1'
    assert metadata_jobs.start_picture_backfill(path) is None
