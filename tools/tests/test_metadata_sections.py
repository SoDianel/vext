"""Metadata filters, server-resolved scopes, safe Apply and repair, using temporary data only."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time

os.environ["VEXT_ROOT"] = tempfile.mkdtemp(prefix="vext-metadata-tests-")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app import ai_batch, db, metadata_api as api, metadata_jobs, metadata_sections as sections, pictures, plugin_host
from app.hosting import waves


def test_plan_rescan_missing_busy_quarantine_precedence(monkeypatch):
    from types import SimpleNamespace
    rows = {i: {'id': i, 'name': str(i), 'host_path': str(i)} for i in (1, 2, 3)}
    monkeypatch.setattr(sections, 'context', lambda *a, **kw: SimpleNamespace(by_id=rows, quarantined={'1', '2'}))
    monkeypatch.setattr(sections, '_running_local_items', lambda: {1})
    out = sections.plan(None, 'type', 'rescan', [99, 1, 2, 3])
    assert out.eligible == [3]
    assert [(s['id'], s['reason']) for s in out.skipped] == [(99, sections.SKIP_GONE), (1, sections.SKIP_BUSY), (2, sections.SKIP_QUARANTINE)]


def test_plan_ai_new_rejects_answers_attempts_claims_and_preserves_request_order(monkeypatch):
    from types import SimpleNamespace
    rows = {i: {'id': i, 'name': str(i)} for i in range(1, 7)}
    ctx = SimpleNamespace(by_id=rows, attempts=lambda target: {'2'})
    monkeypatch.setattr(sections, 'context', lambda *a, **kw: ctx)
    monkeypatch.setattr(sections, '_answer_waiting', lambda ctx, target, pid: pid == 1)
    monkeypatch.setattr(ai_batch, '_claimed', lambda target: {'3'})
    monkeypatch.setattr(ai_batch, 'plan_items', lambda *a: ([{'id': i, 'name': str(i)} for i in (1, 2, 3, 5, 6)], []))
    out = sections.Plan('type', 'investigate', [6, 5, 4, 3, 2, 1, 99])
    sections._plan_ai(None, out, {})
    assert out.eligible == [6, 5] and out.targets == {'types': [5, 6]}
    assert {s['reason'] for s in out.skipped} == {sections.SKIP_GONE, sections.SKIP_ANSWER_WAITING, sections.SKIP_TRIED, sections.SKIP_BUSY, 'nothing is missing'}


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    path = str(tmp_path / "plugins.db")
    db.init_db(path)
    with db.connect(path) as conn:
        db.seed_categories(conn)
        db.seed_plugin_types(conn)
    monkeypatch.setattr(api, "DB_PATH", path)
    monkeypatch.setattr(plugin_host, "host_issue", lambda *args, **kwargs: None)
    monkeypatch.setattr(sections, "capture_queued_ids", lambda: [])
    metadata_jobs._jobs.clear()
    ai_batch._batches.clear()
    yield path, tmp_path
    end = time.monotonic() + 10
    while metadata_jobs.running() and time.monotonic() < end:
        time.sleep(.01)
    assert not metadata_jobs.running()


def add(conn, folder, name, **fields):
    values = {"name": name, "normalized_name": name.lower(), "format": "VST3",
              "host_path": str(folder / f"{name}.vst3"), "status": "ok", "scanned_at": "today",
              "size_bytes": 10, **fields}
    keys = list(values)
    return conn.execute(f"INSERT INTO plugins ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
                        [values[k] for k in keys]).lastrowid


def client():
    app = FastAPI()
    app.include_router(api.router)
    return TestClient(app, base_url="http://127.0.0.1")


def test_wave5_picture_check_tracks_new_external_and_inherited_bytes(catalog, monkeypatch):
    import hashlib
    path, folder = catalog
    variant = str(folder / 'bundle') + '|variant'
    own, bundle = folder / 'own.png', folder / 'bundle.png'
    own.write_bytes(b'same'); bundle.write_bytes(b'same')
    monkeypatch.setattr(plugin_host, 'image_path', lambda host: str(own if host == variant else bundle))
    monkeypatch.setattr(plugin_host, 'picture_capture_result', lambda host: {'ok': True})
    monkeypatch.setattr(waves, 'is_variant', lambda host: True)
    monkeypatch.setattr(waves, 'bundle_path', lambda host: str(folder / 'bundle'))
    with db.connect(path) as conn:
        pid = add(conn, folder, 'Inherited', format='WAVES', host_path=variant)
        changes = {}
        assert api._picture_check_one(conn, pid, changes) == ['sha1', 'provenance']
        assert changes == {pid: ['sha1', 'provenance']}
        key = pictures._key(variant)
        rec = conn.execute('SELECT provenance, owner_set, sha1 FROM picture_meta WHERE key=?', (key,)).fetchone()
        assert tuple(rec) == ('bundle', 0, hashlib.sha1(b'same').hexdigest())
        assert api._picture_check_one(conn, pid) == []
        conn.execute("UPDATE picture_meta SET provenance='own',sha1='wrong' WHERE key=?", (key,))
        assert api._picture_check_one(conn, pid) == ['sha1', 'provenance']
        conn.execute('UPDATE picture_meta SET mtime=0 WHERE key=?', (key,))
        assert api._picture_check_one(conn, pid) == ['sha1', 'provenance']
        assert tuple(conn.execute('SELECT provenance, owner_set FROM picture_meta WHERE key=?', (key,)).fetchone()) == ('own', 1)
        own.unlink()
        with pytest.raises(metadata_jobs.ItemSkipped, match='no picture'):
            api._picture_check_one(conn, pid)
        with pytest.raises(metadata_jobs.ItemSkipped, match='catalog'):
            api._picture_check_one(conn, 99999)


def test_wave5_local_runner_laziness_sorted_changes_and_finalization(monkeypatch):
    calls = []
    class Rescan:
        def __init__(self, conn): calls.append(('init', conn))
        def one(self, conn, pid): return {'vendor': 1, 'name': 2}
        def finish(self, conn, done): calls.append(('finish', done))
    monkeypatch.setattr(api.scan_service, 'Rescan', Rescan)
    runner, final, changes = api._local_runner('rescan', 'vendor')
    final('conn', [])
    assert calls == []
    assert runner('conn', 2) == ['name', 'vendor']
    runner('conn', 3); final('conn', [2, 3])
    assert calls == [('init', 'conn'), ('finish', [2, 3])]
    assert changes == {2: ['name', 'vendor'], 3: ['name', 'vendor']}
    monkeypatch.setattr(db, 'get_plugin', lambda conn, pid: {} if pid != 9 else None)
    snapshots = {2: {'name': 'before'}, 3: {'name': 'same'}}
    monkeypatch.setattr(api, '_snapshot', lambda conn, pid: dict(snapshots[pid]))
    monkeypatch.setattr(api.scan_service, 'refresh_analysis', lambda conn, done: snapshots[2].update(name='after'))
    runner, final, changes = api._local_runner('reanalyze', 'type')
    runner(None, 2); runner(None, 3)
    assert final(None, [2, 3]) == {2: ['name']}
    assert changes == {2: ['name']}
    with pytest.raises(metadata_jobs.ItemSkipped): runner(None, 9)
    monkeypatch.setattr(pictures, 'picture_info', lambda conn, host: {'provenance': 'bundle', 'owner_set': False})
    monkeypatch.setattr(db, 'get_plugin', lambda conn, pid: {'format': 'WAVES', 'host_path': 'fixture'} if pid == 2 else None)
    monkeypatch.setattr(pictures, 'remove_picture', lambda *args: calls.append(args))
    runner, final, changes = api._local_runner('waves_repair', 'pictures')
    assert final is None and runner(None, 2) == ['picture'] and changes == {2: ['picture']}
    with pytest.raises(metadata_jobs.ItemSkipped): runner(None, 9)
    monkeypatch.setattr(api, '_picture_check_one', lambda conn, pid, changed: changed.update({pid: ['sha1']}) or ['sha1'])
    runner, final, changes = api._local_runner('picture_check', 'pictures')
    assert runner(None, 5) == ['sha1'] and changes == {5: ['sha1']} and final is None


@pytest.mark.parametrize('agent, verb, expected', [(None, 'investigate', None), (None, 'reinvestigate', True), ('', 'reinvestigate', False)])
def test_wave5_start_ai_options_partial_failure_and_no_jobs(catalog, monkeypatch, agent, verb, expected):
    from types import SimpleNamespace
    monkeypatch.setattr(api, '_resolve_agent', lambda conn, agent_id: 'cfg')
    calls = []
    def start(*args, **kwargs):
        calls.append((args, kwargs))
        if args[1] == 'metadata': raise RuntimeError('busy')
        return 'b-fixture', 2
    monkeypatch.setattr(ai_batch, 'start', start)
    plan = SimpleNamespace(targets={'metadata': [1], 'image': [2, 3]})
    jobs = api._start_ai('pictures', verb, plan, {'limit': 4, 'include_manual': True}, agent)
    assert jobs == [{'kind': 'ai', 'id': 'b-fixture', 'target': 'image', 'queued': 2, 'errors': ['busy']}]
    assert calls[-1][1]['ask_ai'] is expected
    assert calls[-1][1]['mode'] == ('redo' if verb == 'reinvestigate' else 'new')
    assert calls[-1][1]['include_manual'] and calls[-1][1]['limit'] == 4
    assert calls[-1][0][2] == (None if agent == '' else 'cfg')
    with pytest.raises(api.HTTPException) as exc:
        api._start_ai('vendor', verb, plan, {}, '')
    assert exc.value.status_code == 400
    with pytest.raises(api.HTTPException) as exc:
        api._start_ai('pictures', verb, SimpleNamespace(targets={'metadata': [1]}), {}, agent)
    assert exc.value.status_code == 409 and exc.value.detail == 'busy'


def test_wave5_apply_links_preserves_changed_links_and_only_fills_waves_siblings(monkeypatch):
    from app import review
    from types import SimpleNamespace
    found = {'store_url': 'https://store.test/new'}
    monkeypatch.setattr(review, '_suggestion', lambda *args: {'found': found, 'none': ['kvr_url'],
                                                          'changed': {'equipboard_url': 'https://changed.test'}})
    monkeypatch.setattr(waves, 'bundle_path', lambda host: host.split('|')[0])
    updates, clears = [], []
    monkeypatch.setattr(db, 'update_plugin_manual', lambda conn, pid, values: updates.append((pid, values)))
    monkeypatch.setattr(api, '_clear', lambda conn, pid, sql: clears.append(sql))
    siblings = [dict(id=2, host_path='BUNDLE|other', store_url='', kvr_url='', equipboard_url='',
                     no_store=0, no_kvr=0, no_equipboard=0),
                dict(id=3, host_path='elsewhere|other')]
    conn = SimpleNamespace(execute=lambda *a: SimpleNamespace(fetchall=lambda: siblings))
    row = {'id': 1, 'format': 'WAVES', 'host_path': 'bundle|mine'}
    assert api._apply_links(conn, row, {}, api.ApplyBody()) is True
    assert updates == [(1, {**found, 'no_kvr': True}), (2, {**found, 'no_kvr': True})]
    assert clears == ['store_url=NULL', 'links_checked=0']
    updates.clear(); clears.clear()
    assert api._apply_links(conn, row, {}, api.ApplyBody(replace_links=True, siblings=False)) is True
    assert updates == [(1, {**found, 'no_kvr': True, 'equipboard_url': 'https://changed.test'})]
    assert clears == [', '.join(f'{f}=NULL' for f in api.LINK_FIELDS), 'links_checked=0']
    monkeypatch.setattr(review, '_suggestion', lambda *a: {'found': {}, 'none': [], 'changed': {'store_url': 'new'}})
    assert api._apply_links(conn, row, {}, api.ApplyBody()) == 'only different links, tick Replace changed links'


def test_wave5_metadata_apply_picture_choice_errors_and_success(catalog, monkeypatch):
    monkeypatch.setattr(api, '_scope_ids', lambda *a: [1, 2, 3, 4, 5])
    monkeypatch.setattr(pictures, 'list_suggestions', lambda *a: {
        1: [{'id': 11}], 2: [{'id': 22}], 3: [{'id': 33}], 4: [{'id': 44, 'origin': 'link'}]})
    calls = []
    def apply(conn, sid, replace):
        calls.append((sid, replace))
        if sid == 22: raise FileExistsError()
        if sid == 33: raise ValueError('bad candidate')
    monkeypatch.setattr(pictures, 'apply_suggestion', apply)
    result = api.metadata_apply('pictures', api.ApplyBody(choices={1: 99}))
    assert result == {'ok': True, 'applied': 1, 'skipped': [
        {'id': 1, 'reason': "the chosen picture isn't one of its candidates"},
        {'id': 2, 'reason': 'a picture you chose'}, {'id': 3, 'reason': 'bad candidate'}]}
    assert calls == [(22, False), (33, False), (44, True)]


@pytest.mark.parametrize('section', ['links', 'vendor', 'pictures', 'vendors'])
def test_wave5_metadata_discard_counts_only_waiting_rows(catalog, monkeypatch, section):
    from types import SimpleNamespace
    monkeypatch.setattr(api, '_scope_ids', lambda *a: [1, 2, 3])
    removed, clears = [], []
    monkeypatch.setattr(api, '_clear', lambda conn, pid, sql: clears.append((pid, sql)))
    monkeypatch.setattr(api, '_drop_if_empty', lambda conn, pid: removed.append(pid))
    monkeypatch.setattr(api, '_suggestion_row', lambda conn, pid: None if pid == 3 else {
        'store_url': '', 'kvr_url': None, 'equipboard_url': '', 'links_checked': pid == 1,
        'vendor': 'Acme' if pid == 1 else ''})
    if section == 'pictures':
        monkeypatch.setattr(pictures, 'list_suggestions', lambda *a: {1: ['candidate']})
        monkeypatch.setattr(pictures, 'discard_suggestions', lambda conn, pid: removed.append(pid))
    if section == 'vendors':
        monkeypatch.setattr(db, 'connect', lambda path: SimpleConnection())
        monkeypatch.setattr(db, 'delete_vendor_suggestion', lambda conn, pid: removed.append(pid))
    class SimpleConnection:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def execute(self, sql, args): return SimpleNamespace(fetchone=lambda: (1,) if args == (1,) else None)
    assert api.metadata_discard(section, api.DiscardBody()) == {'ok': True, 'discarded': 1}
    assert removed == [1]
    if section in ('links', 'vendor'): assert len(clears) == 1 and clears[0][0] == 1


def save_picture(conn, host_path, color="red", **kwargs):
    from io import BytesIO
    buf = BytesIO()
    Image.new("RGB", (30, 20), color).save(buf, "PNG")
    return pictures.set_picture(conn, host_path, buf.getvalue(), source="auto-capture", owner_set=0,
                                reason="capture", **kwargs)


def wait_done(job_id):
    end = time.monotonic() + 10
    while time.monotonic() < end:
        state = metadata_jobs.snapshot(job_id)
        if state and not state["running"]:
            return state
        time.sleep(.01)
    raise AssertionError("job did not finish")


def test_vendor_filters_and_attention_do_not_double_count(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        missing = add(conn, folder, "Missing")
        ambiguous = add(conn, folder, "Ambiguous", vendor_note="Two candidates")
        inferred = add(conn, folder, "Inferred", vendor="Acme", vendor_source="inferred")
        manual = add(conn, folder, "Manual", vendor="Mine", vendor_source="manual")
        db.upsert_enrichment_suggestion(conn, manual, {"vendor": "Mine", "confidence": "high"})
        assert [r["id"] for r in sections.list_rows(conn, "vendor", "missing")["rows"]] == [missing]
        assert sections.list_rows(conn, "vendor", "ambiguous")["rows"][0]["id"] == ambiguous
        assert sections.list_rows(conn, "vendor", "inferred")["rows"][0]["id"] == inferred
        assert sections.list_rows(conn, "vendor", "waiting")["total"] == 0
        summary = sections.summary(conn)
        assert summary["sections"]["vendor"]["attention"] == 3
        expected = 3 + summary["sections"]["type"]["filters"]["missing"] + 4 + 4
        assert summary["metadata_total"] == expected


def test_type_categories_and_link_filters(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        conflict = add(conn, folder, "Conflict", plugin_type="effect", fl_type="synth", plugin_type_basis="root_default")
        guessed = add(conn, folder, "Guessed", plugin_type="effect")
        db.set_plugin_categories(conn, guessed, ["custom:Air"], source="heuristic")
        complete = add(conn, folder, "Complete", store_url="https://example.test", no_kvr=1, no_equipboard=1)
        assert sections.list_rows(conn, "type", "conflicting")["rows"][0]["id"] == conflict
        assert sections.list_rows(conn, "categories", "inferred")["rows"][0]["id"] == guessed
        assert sections.list_rows(conn, "categories", "nonstandard")["rows"][0]["id"] == guessed
        assert sections.list_rows(conn, "links", "complete")["rows"][0]["id"] == complete
        assert sections.list_rows(conn, "links", "none_marked", sub={"link": "store"})["total"] == 0
        assert sections.list_rows(conn, "links", "none_marked", sub={"link": "kvr"})["total"] == 1


def test_scope_matches_filter_search_and_all_pages(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        a = add(conn, folder, "Alpha", vendor="Acme", vendor_source="inferred")
        b = add(conn, folder, "Beta", vendor="Acme", vendor_source="inferred")
        add(conn, folder, "Gamma")
        scope = {"kind": "filter", "filter": "inferred", "q": "ALPha"}
        assert sections.resolve(conn, "vendor", scope) == [a]
        assert sections.resolve(conn, "vendor", {"kind": "ids", "ids": [b, a, a]}) == [a, b]
        assert len(sections.resolve(conn, "vendor", {"kind": "section"})) == 3
        page = sections.list_rows(conn, "vendor", "all", limit=1)
        assert len(page["rows"]) == 1 and page["total"] == 3
        assert sections.matches({"name": "A", "vendor": "Acme", "host_path": "P"}, "acME")
        with pytest.raises(ValueError, match="must be a list"):
            sections.resolve(conn, "vendor", {"kind": "ids", "ids": "123"})


def test_redo_plan_reports_manual_flagged_and_format_skips(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        own = add(conn, folder, "Own", vendor="Mine", vendor_source="manual")
        broken = add(conn, folder, "Broken", status="corrupted")
        wave = add(conn, folder, "C1 comp Stereo", format="WAVES", vendor="Waves Audio", vendor_source="default")
        native = add(conn, folder, "Native", vendor="Image-Line", vendor_source="default")
        normal = add(conn, folder, "Normal")
        plan = sections.plan(conn, "vendor", "reinvestigate", [own, broken, wave, native, normal])
        assert plan.eligible == [normal]
        assert plan.optional["include_manual"] == 1
        assert {s["reason"] for s in plan.skipped} == {ai_batch.SKIP_OWN_EDIT, ai_batch.SKIP_FLAGGED,
                                                       ai_batch.SKIP_WAVES_VENDOR, ai_batch.SKIP_DEFAULT_VENDOR}
        again = sections.plan(conn, "vendor", "reinvestigate", [own], {"include_manual": True})
        assert again.eligible == [own]


def test_pictures_duplicate_filter_excludes_layout_siblings(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        bundle = str(folder / "C1.bundle")
        pids = []
        for name in ("C1 comp Mono", "C1 comp Stereo", "C1 gate Stereo"):
            hp = waves.variant_path(bundle, name)
            pids.append(add(conn, folder, name, format="WAVES", host_path=hp))
            save_picture(conn, hp)
        # A different plugin in the bundle matches: all three are duplicates.
        assert sections.list_rows(conn, "pictures", "duplicate")["total"] == 3
        conn.execute("DELETE FROM plugins WHERE id=?", (pids[-1],))
        assert sections.list_rows(conn, "pictures", "duplicate")["total"] == 0


def test_apply_is_membership_independent_and_protects_manual_edits(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        pid = add(conn, folder, "Already", vendor="Mine", vendor_source="manual")
        db.upsert_enrichment_suggestion(conn, pid, {"vendor": "Suggested", "confidence": "high"})
    body = {"scope": {"kind": "ids", "ids": [pid]}}
    c = client()
    first = c.post("/api/metadata/vendor/apply", json=body).json()
    assert first["applied"] == 0 and first["skipped"][0]["reason"] == "your own edit"
    second = c.post("/api/metadata/vendor/apply", json={**body, "overwrite_manual": True}).json()
    assert second["applied"] == 1
    with db.connect(path) as conn:
        assert db.get_plugin(conn, pid)["vendor"] == "Suggested"


def test_relook_links_require_replace_and_keep_unapplied_changes(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        pid = add(conn, folder, "Relook", store_url="https://old.test", no_kvr=1)
        db.upsert_enrichment_suggestion(conn, pid, {"store_url": "https://new.test", "kvr_url": "https://kvr.test",
                                                  "equipboard_url": "https://equip.test", "links_checked": True})
    c = client()
    body = {"scope": {"kind": "ids", "ids": [pid]}}
    assert c.post("/api/metadata/links/apply", json=body).json()["applied"] == 1
    with db.connect(path) as conn:
        row = db.get_plugin(conn, pid)
        assert row["store_url"] == "https://old.test" and row["no_kvr"] == 1 and not row["kvr_url"]
        assert row["equipboard_url"] == "https://equip.test"
        assert db.get_enrichment_suggestion(conn, pid)["store_url"] == "https://new.test"
    assert c.post("/api/metadata/links/apply", json={**body, "replace_links": True}).json()["applied"] == 1
    with db.connect(path) as conn:
        row = db.get_plugin(conn, pid)
        assert row["store_url"] == "https://new.test" and row["kvr_url"] == "https://kvr.test" and row["no_kvr"] == 0


def test_discard_works_when_field_is_no_longer_missing(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        pid = add(conn, folder, "Filled", vendor="Already")
        db.upsert_enrichment_suggestion(conn, pid, {"vendor": "Old suggestion", "plugin_type": "effect"})
    result = client().post("/api/metadata/vendor/discard", json={"scope": {"kind": "ids", "ids": [pid]}}).json()
    assert result["discarded"] == 1
    with db.connect(path) as conn:
        e = db.get_enrichment_suggestion(conn, pid)
        assert not e["vendor"] and e["plugin_type"] == "effect"


def test_use_fl_values_and_route_validation(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        pid = add(conn, folder, "Known by FL", fl_vendor="Acme", fl_type="synth")
    c = client()
    body = {"scope": {"kind": "ids", "ids": [pid]}}
    assert c.post("/api/metadata/vendor/use-fl", json=body).json()["applied"] == 1
    assert c.post("/api/metadata/type/use-fl", json=body).json()["applied"] == 1
    assert c.get("/api/metadata/vendor?filter=bad").status_code == 400
    assert c.get("/api/metadata/unknown").status_code == 404
    assert c.post("/api/metadata/preview", json={"section": "links", "verb": "rescan"}).status_code == 400
    assert c.post("/api/metadata/run", json={"section": "vendor", "verb": "reanalyze", "scope": {"kind": "ids", "ids": []}}).status_code == 409
    with db.connect(path) as conn:
        row = db.get_plugin(conn, pid)
        assert row["vendor_source"] == "manual" and row["plugin_type_basis"] == "manual"


def test_capture_preview_and_run_use_same_eligible_rows(catalog, monkeypatch):
    path, folder = catalog
    with db.connect(path) as conn:
        pid = add(conn, folder, "Capture me")
    seen = []
    def enqueue(rows, **kwargs):
        seen.extend(r["id"] for r in rows)
        assert kwargs["replace"] and "include_native" not in kwargs
        return {"id": "c99"}
    monkeypatch.setattr(plugin_host, "pictures_enqueue", enqueue)
    c = client()
    body = {"section": "pictures", "verb": "recapture", "scope": {"kind": "ids", "ids": [pid]}}
    assert c.post("/api/metadata/preview", json=body).json()["eligible"] == 1
    result = c.post("/api/metadata/run", json=body)
    assert result.status_code == 200 and result.json()["jobs"][0]["queued"] == 1 and seen == [pid]


def test_picture_check_finds_legacy_bundle_copy_but_keeps_owner_choice(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        bundle = str(folder / "C1.bundle")
        host = waves.variant_path(bundle, "C1 comp Stereo")
        pid = add(conn, folder, "C1 comp Stereo", format="WAVES", host_path=host)
        save_picture(conn, bundle)
        Path(plugin_host.image_path(host)).write_bytes(Path(plugin_host.image_path(bundle)).read_bytes())
        assert "provenance" in api._picture_check_one(conn, pid)
        assert pictures.picture_info(conn, host)["provenance"] == "bundle"
        pictures.record_source(conn, host, "capture", owner_set=1)
        api._picture_check_one(conn, pid)
        assert pictures.picture_info(conn, host)["provenance"] == "own"
        assert pictures.picture_info(conn, host)["owner_set"] == 1


def test_waves_repair_removes_only_carried_over_and_keeps_backup(catalog):
    path, folder = catalog
    with db.connect(path) as conn:
        bundle = str(folder / "C1.bundle")
        host = waves.variant_path(bundle, "C1 comp Stereo")
        pid = add(conn, folder, "Carried", format="WAVES", host_path=host)
        other = add(conn, folder, "Owner choice")
        save_picture(conn, host, provenance="bundle", copied_from=pictures._key(bundle))
        save_picture(conn, db.get_plugin(conn, other)["host_path"])
    c = client()
    result = c.post("/api/pictures/waves-repair", json={"action": "remove", "ids": [pid, other]})
    assert result.status_code == 200
    job = wait_done(result.json()["jobs"][0]["id"])
    assert job["counts"]["done"] == 1
    with db.connect(path) as conn:
        assert not pictures.has_picture(host)
        assert len(pictures.picture_history(conn, host)) == 1
        assert pictures.has_picture(db.get_plugin(conn, other)["host_path"])


def test_resume_queues_only_unfinished_items_and_dismisses_old_record(catalog, monkeypatch):
    path, folder = catalog
    with db.connect(path) as conn:
        done = add(conn, folder, "Done")
        remaining = add(conn, folder, "Remaining")
    writer = metadata_jobs.JobWriter(path, "m99")
    writer.start("local", "reanalyze", "vendor", None, None, {},
                 [{"id": done, "state": "done"}, {"id": remaining, "state": "queued"}], "today")
    with db.connect(path) as conn:
        metadata_jobs.mark_interrupted(conn)
    seen = []
    monkeypatch.setattr(api, "_local_runner", lambda *args: (lambda conn, pid: seen.append(pid), None, {}))
    result = client().post("/api/metadata/jobs/m99/resume", json={})
    assert result.status_code == 200
    wait_done(result.json()["jobs"][0]["id"])
    assert seen == [remaining]
    with db.connect(path) as conn:
        assert "m99" not in {j["id"] for j in metadata_jobs.list_saved(conn)}


def test_metadata_router_is_installed_in_web_app(catalog):
    from app import web
    assert "/api/metadata/summary" in {route.path for route in web.app.routes}

