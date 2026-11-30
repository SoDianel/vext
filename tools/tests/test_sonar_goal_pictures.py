"""End-to-end picture discovery with a real temporary catalog and fake network/AI."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-picture-goal-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest
from PIL import Image
from app import db, pictures as p


@pytest.fixture
def search_catalog(tmp_path, monkeypatch):
    database = tmp_path / 'catalog.sqlite'
    db.init_db(database)
    with db.connect(database) as conn:
        pid = conn.execute(
            "INSERT INTO plugins(name, normalized_name, vendor, format, host_path, status, scanned_at) "
            "VALUES('Goal Synth','goal synth','Acme','VST3','goal.vst3','ok','today')"
        ).lastrowid
    monkeypatch.setattr(p, 'SUGGESTIONS_DIR', tmp_path / 'suggestions')
    return database, dict(id=pid, name='Goal Synth', vendor='Acme', format='VST3',
                          host_path='goal.vst3', store_url='https://acme.test/goal',
                          kvr_url='https://kvr.test/goal')


def png(size=(640, 480)):
    output = io.BytesIO()
    Image.new('RGB', size, 'blue').save(output, 'PNG')
    return output.getvalue()


def fake_download(monkeypatch, pages, pictures):
    calls = []

    def download(url, referer=None, want='image'):
        calls.append((url, referer, want))
        if want == 'html':
            if url not in pages:
                raise p.FetchRefused('missing page')
            return pages[url].encode(), url
        if url not in pictures:
            raise p.FetchRefused('it is too small: synthetic badge')
        return pictures[url], url

    monkeypatch.setattr(p, '_download', download)
    return calls


def test_discovery_persists_verified_largest_twin_and_reuses_download(search_catalog, monkeypatch):
    database, item = search_catalog
    small, large = 'https://acme.test/small.png', 'https://acme.test/large.png'
    calls = fake_download(monkeypatch, {
        item['store_url']: f'<meta property="og:image" content="{small}">',
        item['kvr_url']: '<p>No screenshot</p>',
        'https://review.test/goal': '<meta property="og:image" content="https://acme.test/badge.png">',
    }, {small: png(), large: png((1280, 960))})
    prompts = []

    def ai(*args, **kwargs):
        prompts.append((args, kwargs))
        return dict(images=[
            dict(image_url=small, page_url=item['store_url'], tier='verified', reason='official'),
            dict(image_url=large, page_url=item['store_url'], tier='possible', reason='large copy'),
            dict(image_url='file:///bad.png', reason='invalid'),
        ], pages=[item['store_url'], 'https://review.test/', 'https://review.test/goal',
                  'https://www.youtube.com/watch?v=abcdefghijk'],
                    confidence='high', notes='Checked official page', sources=[item['store_url']])

    monkeypatch.setattr(p.codex_research, 'run_image_search', ai)
    result = p.investigate(database, item, SimpleNamespace(agent='codex'), ask_ai=True)
    assert result['found'] == 1 and result['verified'] == 1
    assert result['ai'] == 'codex' and result['confidence'] == 'high'
    assert result['pages_read'] == 4
    assert result['notes'] == 'Checked official page.'
    assert sum(url == small and want == 'image' for url, _, want in calls) == 1
    assert prompts[0][1]['known'][0]['image_url'] == small
    with db.connect(database) as conn:
        row = conn.execute('SELECT file,image_url,tier,note,agent FROM picture_suggestions').fetchone()
        assert tuple(row[1:]) == (large, 'verified', 'official', 'codex')
        assert p.suggestion_file(row[0]) and Path(p.suggestion_file(row[0])).read_bytes() == png((1280, 960))
        record = conn.execute('SELECT found,rejected,pages,ai_used FROM picture_searches').fetchone()
        assert record[0] == 1 and record[3] == 'codex'
        assert 'not a web address' in record[1]
        assert len(json.loads(record[2])) == 4


def test_empty_search_preserves_old_suggestions_and_reports_no_ai(search_catalog, monkeypatch):
    database, item = search_catalog
    url = 'https://acme.test/previous.png'
    fake_download(monkeypatch, {item['store_url']: '', item['kvr_url']: ''}, {url: png()})
    with db.connect(database) as conn:
        previous = p.add_link_candidate(conn, item['id'], url)['id']
    result = p.investigate(database, item, None)
    assert result['found'] == 0 and result['ai'] is None
    assert 'No AI agent was used' in result['notes']
    with db.connect(database) as conn:
        assert conn.execute('SELECT id FROM picture_suggestions').fetchone()[0] == previous


def test_ai_failure_keeps_official_screenshot_but_empty_failure_propagates(search_catalog, monkeypatch):
    database, item = search_catalog
    url = 'https://acme.test/gui.png'
    pages = {item['store_url']: f'<img src="{url}" alt="Goal Synth">', item['kvr_url']: ''}
    fake_download(monkeypatch, pages, {url: png()})

    def fail(*args, **kwargs):
        raise p.codex_research.ResearchError('synthetic AI unavailable')

    monkeypatch.setattr(p.codex_research, 'run_image_search', fail)
    config = SimpleNamespace(agent='claude')
    found = p.investigate(database, item, config, ask_ai=True)
    assert found['found'] == 1 and found['ai_error'] == 'synthetic AI unavailable'
    assert "AI couldn't help" in found['notes']
    pages[item['store_url']] = ''
    with pytest.raises(p.codex_research.ResearchError, match='synthetic AI unavailable'):
        p.investigate(database, item, config)


def test_learned_guesses_are_silent_on_failure_and_hints_are_forwarded(search_catalog, monkeypatch):
    database, item = search_catalog
    learned = dict(images=[dict(template='https://acme.test/{nospace}.png', pictures=2, links=0)],
                   pages=[dict(template='https://acme.test/manual/{slug}', pictures=0, links=3)])
    monkeypatch.setattr(p, 'vendor_patterns', lambda *args: learned)
    calls = fake_download(monkeypatch, {item['store_url']: '', item['kvr_url']: ''}, {})
    captured = []
    monkeypatch.setattr(p.codex_research, 'run_image_search',
                        lambda *args, **kwargs: captured.append(kwargs) or {})
    result = p.investigate(database, item, SimpleNamespace(agent='codex'))
    assert result['rejected'] == 0
    assert result['pages_read'] == 2
    assert result['notes'] is None
    assert any('GoalSynth.png' in url for url, _, _ in calls)
    assert any('manual/goal-synth' in url for url, _, _ in calls)
    assert '<name without spaces>' in captured[0]['hints'][0]


@pytest.mark.parametrize('error', [p.FetchRefused('refused'), RuntimeError('bad markup')])
def test_page_candidate_failures_are_descriptive(monkeypatch, error):
    def fail(*args):
        raise error
    monkeypatch.setattr(p, 'fetch_page', fail)
    candidates, note = p.page_candidates('https://acme.test/product', 'official page', 'Goal')
    assert candidates == [] and "couldn't be read" in note
    assert 'acme.test' in note


def test_image_search_reuses_pages_deduplicates_and_expires_cache(monkeypatch):
    monkeypatch.setattr(p, '_searches', {'stale': {'at': 0}})
    monkeypatch.setattr(p, '_thumbs', {'https://old.test/thumb': 0})
    clock = [100_000]
    monkeypatch.setattr(p.time, 'time', lambda: clock[0])
    first = dict(image_url='https://acme.test/one', thumb_url='https://acme.test/t1')
    second = dict(image_url='https://acme.test/two', thumb_url='https://acme.test/t2')
    batches, calls = [[first], [first, second], []], []

    def batch(query, offset):
        calls.append((query, offset))
        return batches.pop(0)

    monkeypatch.setattr(p, '_bing_batch', batch)
    page = p.image_search('  Goal   Synth ', -2, 1)
    assert page['query'] == 'Goal Synth' and page['results'] == [first]
    assert p.image_search('goal synth', 0, 1)['results'] == [first]
    assert len(calls) == 1
    page = p.image_search('Goal Synth', 1, 1)
    assert page['results'] == [second]
    assert p.image_search('Goal Synth', 2, 1)['more'] is False
    assert [offset for _, offset in calls] == [0, p.SEARCH_BATCH, p.SEARCH_BATCH * 2]
    assert 'stale' not in p._searches and 'https://old.test/thumb' not in p._thumbs
    assert set(p._thumbs) == {first['thumb_url'], second['thumb_url']}
    clock[0] += p.SEARCH_TTL_S + 1
    batches.append([])
    with pytest.raises(p.FetchRefused, match='no results'):
        p.image_search('Goal Synth')
    with pytest.raises(p.FetchRefused, match='type what'):
        p.image_search('  ')


def test_thumbnail_requires_search_result_and_converts_to_bounded_jpeg(monkeypatch):
    url = 'https://acme.test/thumb.png'
    monkeypatch.setattr(p, '_thumbs', {url: 1})
    calls = []
    body = [png((800, 400))]
    monkeypatch.setattr(p, '_download', lambda *args: (calls.append(args) or body[0], url))
    with pytest.raises(p.FetchRefused, match='not a thumbnail'):
        p.search_thumbnail('https://untrusted.test/image')
    assert not calls
    with Image.open(io.BytesIO(p.search_thumbnail(url))) as image:
        assert image.format == 'JPEG' and image.size == (360, 180)
    assert calls == [(url, 'https://www.bing.com/')]
    body[0] = b'not an image'
    with pytest.raises(p.FetchRefused, match="isn't a picture"):
        p.search_thumbnail(url)


def test_search_summary_filters_ids_and_survives_malformed_json(search_catalog):
    database, item = search_catalog
    with db.connect(database) as conn:
        conn.execute('INSERT INTO picture_searches(plugin_id,at,found,rejected,pages) VALUES(?,?,?,?,?)',
                     (item['id'], 'today', 0, 'broken', '{broken'))
        assert p.last_search(conn, []) == {}
        summary = p.last_search(conn, [item['id']])[item['id']]
        assert summary['rejected'] == [] and summary['pages'] == []
        assert summary['at'] == 'today' and summary['found'] == 0
