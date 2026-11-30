"""Several AI investigations run at once and stop independently. A fake agent stands in for the CLI."""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-batches-tests-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from app import ai_agents, ai_batch, codex_research, db

CFG = ai_agents.AgentConfig('codex', 'model', None)


def test_plan_items_explicit_ids_retry_attempted_and_redo_requires_ids(monkeypatch):
    monkeypatch.setattr(ai_batch, '_visible', lambda conn, items, target: items)
    monkeypatch.setattr(ai_batch, 'needing_items', lambda conn, target, **kw: [{'id': 1}, {'id': 2}])
    monkeypatch.setattr(db, 'attempts_for', lambda conn, target: {'1'})
    assert ai_batch.plan_items(None, 'types') == ([{'id': 2}], [])
    assert ai_batch.plan_items(None, 'types', ['1']) == ([{'id': 1}], [])
    assert ai_batch.plan_items(None, 'types', []) == ([], [])
    with pytest.raises(ValueError, match='needs the items'):
        ai_batch.plan_items(None, 'types', mode='redo')


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    path = str(tmp_path / 'db.sqlite')
    db.init_db(path)
    with db.connect(path) as conn:
        for n in range(1, 7):
            conn.execute("INSERT INTO plugins(name, normalized_name, vendor, vendor_source, format, host_path, status, scanned_at, size_bytes) "
                         "VALUES(?,?,NULL,NULL,'VST3',?,'ok','today',1)", (f'P{n}', f'p{n}', rf'C:\x\P{n}.vst3'))
    ai_batch._batches.clear()
    return path


def fake_agent(monkeypatch, gate: threading.Event, started: list):
    """The agent blocks on `gate`; a Stop (cancel_scope) makes the waiting call raise like the real one."""
    def run(name, *args, **kwargs):
        scope = ai_agents._scope_var.get()
        started.append((name, scope))
        while not gate.is_set():
            if scope.cancelled:
                raise codex_research.ResearchCancelled('Stopped.')
            time.sleep(0.01)
        return {'vendor': 'V', 'confidence': 'high'}
    monkeypatch.setattr(codex_research, 'run_research', run)
    monkeypatch.setattr(codex_research, 'run_focused', lambda target, name, *a, **k: run(name))


def wait_for(cond, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def states(batch_id):
    return {b['id']: b for b in ai_batch.status()['batches']}[batch_id]['counts']


def test_two_batches_run_together_and_stop_independently(catalog, monkeypatch):
    gate, started = threading.Event(), []
    fake_agent(monkeypatch, gate, started)
    a, _ = ai_batch.start(catalog, 'metadata', CFG, None, 1, ids=[1, 2])
    b, _ = ai_batch.start(catalog, 'categories', CFG, None, 1, ids=[3, 4])
    assert wait_for(lambda: len(started) == 2)            # one call in flight in each batch
    assert ai_batch.status()['running'] and sum(x['running'] for x in ai_batch.status()['batches']) == 2
    ai_batch.stop(a)
    assert wait_for(lambda: not {x['id']: x for x in ai_batch.status()['batches']}[a]['running'])
    assert states(a)['skipped'] == 2
    assert {x['id']: x for x in ai_batch.status()['batches']}[b]['running']   # the other keeps going
    gate.set()
    assert wait_for(lambda: states(b)['done'] == 2)


def test_a_plugin_in_another_running_batch_of_the_same_target_is_left_out(catalog, monkeypatch):
    gate, started = threading.Event(), []
    fake_agent(monkeypatch, gate, started)
    first, queued = ai_batch.start(catalog, 'metadata', CFG, None, 1, ids=[1, 2, 3])
    assert queued == 3
    second, queued = ai_batch.start(catalog, 'metadata', CFG, None, 1, ids=[3, 4])
    assert queued == 1                                    # 3 is already being investigated
    with pytest.raises(RuntimeError, match='already being investigated'):
        ai_batch.start(catalog, 'metadata', CFG, None, 1, ids=[1, 2])
    ai_batch.stop()
    gate.set()


def test_the_number_of_batches_running_at_once_is_capped(catalog, monkeypatch):
    gate, started = threading.Event(), []
    fake_agent(monkeypatch, gate, started)
    monkeypatch.setattr(ai_batch, 'MAX_BATCHES', 2)
    ai_batch.start(catalog, 'metadata', CFG, None, 1, ids=[1])
    ai_batch.start(catalog, 'categories', CFG, None, 1, ids=[2])
    with pytest.raises(RuntimeError, match='already running'):
        ai_batch.start(catalog, 'links', CFG, None, 1, ids=[3])
    ai_batch.stop()
    gate.set()


def test_stopping_one_scope_does_not_cancel_another():
    one, two = ai_agents.CancelScope(), ai_agents.CancelScope()
    ai_agents.cancel_scope(one)
    assert one.cancelled and not two.cancelled


# ---------- redo mode (Actions > Metadata "Investigate again") ----------

def instant_agent(monkeypatch, answer=None):
    answer = {'vendor': 'V', 'confidence': 'high'} if answer is None else answer
    monkeypatch.setattr(codex_research, 'run_research', lambda *a, **k: dict(answer))
    monkeypatch.setattr(codex_research, 'run_focused', lambda *a, **k: dict(answer))


def finish(batch_id):
    return wait_for(lambda: not {b['id']: b for b in ai_batch.status()['batches']}[batch_id]['running'])


def item_states(batch_id):
    return {i['id']: i for i in {b['id']: b for b in ai_batch.status()['batches']}[batch_id]['items']}


def test_redo_selects_rows_that_already_have_a_value_and_new_mode_does_not(catalog):
    with db.connect(catalog) as conn:
        conn.execute("UPDATE plugins SET vendor='Acme', vendor_source='binary' WHERE id IN (1, 2)")
        assert [i['id'] for i in ai_batch.selected_items(conn, 'vendor', [1, 3])] == [3]
        redo = ai_batch.selected_items(conn, 'vendor', [1, 2, 3], mode='redo')
        assert [i['id'] for i in redo] == [1, 2, 3]
        with pytest.raises(ValueError):
            ai_batch.selected_items(conn, 'vendor', None, mode='redo')
        assert ai_batch.normalize_mode('missing') == 'new'


def test_redo_protects_the_owners_own_values_unless_included(catalog):
    with db.connect(catalog) as conn:
        conn.execute("UPDATE plugins SET vendor='Mine', vendor_source='manual' WHERE id=1")
        conn.execute("UPDATE plugins SET plugin_type='synth', plugin_type_source='manual' WHERE id=2")
        db.set_plugin_categories_manual(conn, 3, ['custom:mine'])
        items, skipped = ai_batch.plan_items(conn, 'vendor', [1, 2], mode='redo')
        assert [i['id'] for i in items] == [2] and skipped[0]['reason'] == ai_batch.SKIP_OWN_EDIT
        assert [i['id'] for i in ai_batch.plan_items(conn, 'vendor', [1, 2], mode='redo', include_manual=True)[0]] == [1, 2]
        assert [i['id'] for i in ai_batch.plan_items(conn, 'types', [1, 2], mode='redo')[0]] == [1]
        assert [i['id'] for i in ai_batch.plan_items(conn, 'categories', [3, 4], mode='redo')[0]] == [4]
        meta, meta_skipped = ai_batch.plan_items(conn, 'metadata', [1, 2, 3, 4], mode='redo')
        assert [i['id'] for i in meta] == [4] and len(meta_skipped) == 3
        links, _ = ai_batch.plan_items(conn, 'links', [1, 2, 3], mode='redo')
        assert [i['id'] for i in links] == [1, 2, 3]          # links have no owner marker


def test_redo_skips_flagged_quarantined_waves_and_default_vendors(catalog):
    with db.connect(catalog) as conn:
        conn.execute("UPDATE plugins SET status='needs_review' WHERE id=1")
        conn.execute("UPDATE plugins SET format='WAVES' WHERE id=2")
        conn.execute("UPDATE plugins SET vendor_source='default' WHERE id=3")
        aid = db.create_action(conn, 4, 'quarantine', 'dup')
        conn.execute("UPDATE action_log SET applied=1 WHERE id=?", (aid,))
        items, skipped = ai_batch.plan_items(conn, 'vendor', [1, 2, 3, 4, 5], mode='redo')
        why = {s['id']: s['reason'] for s in skipped}
        assert [i['id'] for i in items] == [5]
        assert why == {1: ai_batch.SKIP_FLAGGED, 2: ai_batch.SKIP_WAVES_VENDOR, 3: ai_batch.SKIP_DEFAULT_VENDOR,
                       4: ai_batch.SKIP_QUARANTINE}
        # a single quarantined row is allowed; Waves is fine for the other targets
        assert [i['id'] for i in ai_batch.plan_items(conn, 'types', [4], mode='redo')[0]] == [4]
        assert [i['id'] for i in ai_batch.plan_items(conn, 'types', [2], mode='redo')[0]] == [2]


def test_aax_without_pro_tools_is_never_selected(catalog, monkeypatch):
    from app import scan_service
    monkeypatch.setattr(scan_service, 'pro_tools_present', lambda conn: False)
    with db.connect(catalog) as conn:
        conn.execute("UPDATE plugins SET format='AAX' WHERE id=1")
        assert 1 not in [i['id'] for i in ai_batch.selected_items(conn, 'metadata')]
        assert ai_batch.selected_items(conn, 'metadata', [1]) == []
        assert ai_batch.selected_items(conn, 'metadata', [1], mode='redo') == []
    monkeypatch.setattr(scan_service, 'pro_tools_present', lambda conn: True)
    with db.connect(catalog) as conn:
        assert [i['id'] for i in ai_batch.selected_items(conn, 'metadata', [1], mode='redo')] == [1]


def test_redo_replaces_the_old_answer_instead_of_merging(catalog, monkeypatch):
    instant_agent(monkeypatch, {'plugin_type': None, 'confidence': 'low'})
    with db.connect(catalog) as conn:
        conn.execute("UPDATE plugins SET plugin_type='effect' WHERE id=1")
        db.upsert_enrichment_suggestion(conn, 1, {'plugin_type': 'synth', 'vendor': 'Old', 'confidence': 'high'})
    batch, queued = ai_batch.start(catalog, 'types', CFG, None, 1, ids=[1], mode='redo', section='type')
    assert queued == 1 and finish(batch)
    assert item_states(batch)[1]['state'] == 'done'
    with db.connect(catalog) as conn:
        sug = db.get_enrichment_suggestion(conn, 1)
        assert sug['plugin_type'] is None and sug['vendor'] == 'Old'      # only the asked question is cleared
        assert '1' in db.attempts_for(conn, 'types')                       # the attempt is recorded again
    snap = {b['id']: b for b in ai_batch.status()['batches']}[batch]
    assert snap['mode'] == 'redo' and snap['section'] == 'type'


def test_new_mode_keeps_merging_with_the_waiting_answer(catalog, monkeypatch):
    instant_agent(monkeypatch, {'plugin_type': None, 'confidence': 'low'})
    with db.connect(catalog) as conn:
        db.upsert_enrichment_suggestion(conn, 1, {'plugin_type': 'synth', 'confidence': 'high'})
    batch, _ = ai_batch.start(catalog, 'types', CFG, None, 1, ids=[1])
    assert finish(batch)
    with db.connect(catalog) as conn:
        assert db.get_enrichment_suggestion(conn, 1)['plugin_type'] == 'synth'


def test_start_reports_skipped_rows_and_refuses_when_nothing_is_left(catalog, monkeypatch):
    instant_agent(monkeypatch)
    with db.connect(catalog) as conn:
        conn.execute("UPDATE plugins SET status='needs_review' WHERE id IN (1, 2)")
    result = ai_batch.start(catalog, 'metadata', CFG, None, 1, ids=[1, 2, 3], mode='redo')
    batch, queued = result
    assert queued == 1 and result.skipped['count'] == 2
    assert result.skipped['reasons'] == {ai_batch.SKIP_FLAGGED: 2}
    assert finish(batch)
    with pytest.raises(RuntimeError, match='flagged in the catalog'):
        ai_batch.start(catalog, 'metadata', CFG, None, 1, ids=[1, 2], mode='redo')


def test_a_plugin_deleted_mid_batch_ends_failed_not_running(catalog, monkeypatch):
    def run(name, *args, **kwargs):
        with db.connect(catalog) as conn:
            conn.execute("DELETE FROM plugins WHERE id=2")
        return {'vendor': 'V', 'confidence': 'high'}
    monkeypatch.setattr(codex_research, 'run_research', run)
    monkeypatch.setattr(codex_research, 'run_focused', lambda target, name, *a, **k: run(name))
    batch, _ = ai_batch.start(catalog, 'vendor', CFG, None, 1, ids=[2])
    assert finish(batch)
    state = item_states(batch)[2]
    assert state['state'] == 'failed' and 'left the catalog' in state['error']


def test_an_unexpected_error_also_ends_the_item_failed(catalog, monkeypatch):
    def run(*args, **kwargs):
        raise KeyError('surprise')
    monkeypatch.setattr(codex_research, 'run_research', run)
    batch, _ = ai_batch.start(catalog, 'metadata', CFG, None, 1, ids=[1])
    assert finish(batch)
    assert item_states(batch)[1]['state'] == 'failed'


def test_a_running_batch_is_saved_and_a_restart_marks_it_interrupted(catalog, monkeypatch):
    from app import metadata_jobs
    gate, started = threading.Event(), []
    fake_agent(monkeypatch, gate, started)
    batch, _ = ai_batch.start(catalog, 'metadata', CFG, None, 1, ids=[1, 2], mode='redo', section='vendor',
                              include_manual=True)
    with db.connect(catalog) as conn:
        row = {j['id']: j for j in metadata_jobs.list_saved(conn)}[batch]
        assert (row['kind'], row['verb'], row['section'], row['target'], row['agent'], row['state']) == \
            ('ai', 'reinvestigate', 'vendor', 'metadata', 'codex', 'running')
        assert row['options']['mode'] == 'redo' and row['options']['include_manual'] is True
        assert [i['id'] for i in row['items']] == [1, 2]
        assert metadata_jobs.mark_interrupted(conn) == 1                # the "restart"
        assert metadata_jobs.list_saved(conn, 'interrupted')[0]['id'] == batch
    ai_batch.stop(batch)
    gate.set()
    assert finish(batch)
    with db.connect(catalog) as conn:
        done = {j['id']: j for j in metadata_jobs.list_saved(conn)}[batch]
        assert done['state'] == 'stopped' and done['finished_at']
        assert {i['state'] for i in done['items']} <= {'done', 'skipped'}


def test_a_finished_batch_is_saved_as_done(catalog, monkeypatch):
    from app import metadata_jobs
    instant_agent(monkeypatch)
    batch, _ = ai_batch.start(catalog, 'metadata', CFG, None, 2, ids=[1, 2])
    assert finish(batch)
    with db.connect(catalog) as conn:
        done = {j['id']: j for j in metadata_jobs.list_saved(conn)}[batch]
    assert done['state'] == 'done' and done['verb'] == 'investigate' and done['counts']['done'] == 2


def test_a_failing_history_write_never_breaks_a_batch(catalog, monkeypatch):
    from app import metadata_jobs
    instant_agent(monkeypatch)

    def broken(*args, **kwargs):
        raise OSError('disk')
    monkeypatch.setattr(metadata_jobs, '_save_items', broken)
    monkeypatch.setattr(metadata_jobs, 'prune', broken)
    batch, _ = ai_batch.start(catalog, 'metadata', CFG, None, 1, ids=[1])
    assert finish(batch)
    assert item_states(batch)[1]['state'] == 'done'


def test_waves_prompt_hint():
    hint = codex_research.waves_hint('WAVES', r'C:\Program Files (x86)\Waves\Plug-Ins V14\CLA-76.bundle')
    assert 'CLA-76' in hint and 'Waves product' in hint
    assert codex_research.waves_hint('VST3', r'C:\x\P1.vst3') == ''


def test_redo_picture_protection_uses_the_current_file(catalog, monkeypatch, tmp_path):
    from app import pictures, plugin_host
    image = tmp_path / 'current.png'
    monkeypatch.setattr(plugin_host, 'image_path', lambda host: str(image))
    with db.connect(catalog) as conn:
        image.write_bytes(b'picture')
        pictures.record_source(conn, r'C:\x\P1.vst3', 'auto-capture', owner_set=0)
        assert not ai_batch._owner_set_picture(conn, r'C:\x\P1.vst3')
        conn.execute('UPDATE picture_meta SET mtime=0')
        assert ai_batch._owner_set_picture(conn, r'C:\x\P1.vst3')  # replaced outside VEXT
        image.unlink()
        assert not ai_batch._owner_set_picture(conn, r'C:\x\P1.vst3')
