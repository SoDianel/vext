from contextlib import nullcontext
from pathlib import Path
import sys
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import review


def test_suggestion_distinguishes_missing_changed_and_settled_links():
    sug = dict(store_url='https://new.example', kvr_url=None, equipboard_url='https://equipboard.com/p', links_checked=1)
    row = dict(store_url='https://old.example', kvr_url=None, equipboard_url=None,
               no_store=0, no_kvr=1, no_equipboard=0)
    assert review._suggestion('links', sug, row) == {
        'found': {'equipboard_url': sug['equipboard_url']}, 'none': [],
        'changed': {'store_url': sug['store_url']}}
    assert review._suggestion('links', sug)['none'] == ['kvr_url']
    assert review._suggestion('categories', {'categories': ',a,,b,'}) == ['a', 'b']
    assert review._suggestion('type', {'plugin_type': ''}) is None
    assert review._suggestion('links', None) is None


def test_review_apply_skips_changed_only_and_invalid_types(monkeypatch):
    conn = Mock()
    monkeypatch.setattr(review.db, 'connect', lambda path: nullcontext(conn))
    update, drop, sync = Mock(), Mock(), Mock()
    monkeypatch.setattr(review.db, 'update_plugin_manual', update)
    monkeypatch.setattr(review, '_drop_if_empty', drop)
    monkeypatch.setattr(review.db, 'sync_plugin_vendor_info', sync)
    monkeypatch.setattr(review, '_targets', lambda *a: [
        ({'id': 1}, {}, {'found': {}, 'none': [], 'changed': {'store_url': 'new'}}),
        ({'id': 2}, {}, {'found': {'kvr_url': 'url'}, 'none': ['store_url'], 'changed': {}})])
    assert review.review_apply('links', review.ReviewIds(ids=[1, 2])) == {'ok': True, 'applied': 1}
    update.assert_called_once_with(conn, 2, {'kvr_url': 'url', 'no_store': True})
    drop.assert_called_once_with(conn, 2)
    sync.assert_called_once_with(conn)
    monkeypatch.setattr(review, '_targets', lambda *a: [({'id': 3}, {}, 'invalid')])
    monkeypatch.setattr(review.db, 'is_plugin_type', lambda *a: False)
    assert review.review_apply('type', review.ReviewIds(ids=[3]))['applied'] == 0


def test_review_apply_new_vendor_reference_and_categories(monkeypatch):
    conn = Mock()
    monkeypatch.setattr(review.db, 'connect', lambda path: nullcontext(conn))
    monkeypatch.setattr(review, '_targets', lambda *a: [({'id': 1}, {
        'vendor_url': 'https://vendor.example', 'vendor_status': 'active', 'vendor_status_note': 'note'}, 'Acme')])
    monkeypatch.setattr(review.db, 'get_vendor_info', lambda *a: None)
    monkeypatch.setattr(review.db, 'update_plugin_manual', Mock())
    upsert = Mock()
    monkeypatch.setattr(review.db, 'upsert_vendor_reference', upsert)
    monkeypatch.setattr(review.db, 'sync_plugin_vendor_info', Mock())
    monkeypatch.setattr(review, '_drop_if_empty', Mock())
    assert review.review_apply('vendor', review.ReviewIds(ids=[1]))['applied'] == 1
    upsert.assert_called_once_with(conn, 'Acme', 'https://vendor.example', 'active', 'note', source='manual')
    monkeypatch.setattr(review.db, 'get_vendor_info', lambda *a: {'exists': True})
    review.review_apply('vendor', review.ReviewIds(ids=[1]))
    assert upsert.call_count == 1
    categories = Mock()
    monkeypatch.setattr(review.db, 'set_plugin_categories_manual', categories)
    monkeypatch.setattr(review, '_targets', lambda *a: [({'id': 1}, {}, ['custom:Air'])])
    assert review.review_apply('categories', review.ReviewIds(ids=[1]))['applied'] == 1
    categories.assert_called_once_with(conn, 1, ['custom:Air'])
