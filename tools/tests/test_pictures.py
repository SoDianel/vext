"""Picture discovery and HTTP policy, with fake transports and temporary catalogs."""
import html
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-picture-discovery-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from app import pictures as p


@pytest.mark.parametrize('value, expected', [
    ('', None), ('a.png, b.png', 'a.png'), ('a.png badw, b.png 2x', 'b.png'),
    ('a.png 2000w, b.png 2x, c.png 1999w', 'a.png'),
    ('a.png 100w, b.png 1.5x', 'b.png'), ('a.png 10z, b.png 2w', 'b.png'),
])
def test_largest_srcset_descriptors_and_stable_ties(value, expected):
    assert p._largest_from_srcset(value) == expected


class Response:
    def __init__(self, status=200, headers=None, chunks=(b'body', b'')):
        self.status, self.reason = status, 'fixture'
        self.headers, self.chunks, self.closed = headers or {}, iter(chunks), False
    def getheader(self, key):
        return self.headers.get(key)
    def read(self, size):
        assert size == 65536
        return next(self.chunks)
    def close(self):
        self.closed = True


def transport(monkeypatch, responses):
    requests, connections, addresses = [], [], []
    def address(host, port):
        addresses.append((host, port))
        return '93.184.216.34'
    class Connection:
        def __init__(self, *args):
            self.response, self.closed = responses.pop(0), False
            connections.append(self)
        def request(self, *args, **kwargs):
            requests.append((args, kwargs))
        def getresponse(self):
            return self.response
        def close(self):
            self.closed = True
    monkeypatch.setattr(p, '_public_address', address)
    monkeypatch.setattr(p, '_PinnedHTTP', Connection)
    monkeypatch.setattr(p, '_PinnedHTTPS', Connection)
    return requests, connections, addresses


def test_download_redirect_revalidates_host_and_closes_every_connection(monkeypatch):
    redirect = Response(302, {'Location': 'https://second.test/file?q=1'})
    req, conns, addresses = transport(monkeypatch, [redirect, Response(headers={'Content-Type': 'IMAGE/PNG; charset=x'})])
    assert p._download('http://first.test/start', 'https://ref.test/') == (b'body', 'https://second.test/file?q=1')
    assert addresses == [('first.test', 80), ('second.test', 443)]
    assert req[1][0] == ('GET', '/file?q=1')
    assert req[1][1]['headers']['Referer'] == 'https://ref.test/'
    assert req[1][1]['headers']['Accept-Encoding'] == 'identity'
    assert redirect.closed and all(c.closed for c in conns)


@pytest.mark.parametrize('want, response, reason', [
    ('image', Response(headers={'Content-Type': 'image/svg+xml'}), 'SVG'),
    ('image', Response(headers={'Content-Type': 'text/html'}), "isn't an image"),
    ('html', Response(headers={'Content-Type': 'image/png'}), "isn't a web page"),
    ('json', Response(headers={'Content-Type': 'image/png'}), 'not results'),
    ('image', Response(headers={'Content-Length': '9'}), 'too large'),
    ('image', Response(chunks=(b'12345', b'')), 'larger than'),
    ('image', Response(302), 'without a new address'),
    ('image', Response(404), '404'),
])
def test_download_refusal_closes_connection(monkeypatch, want, response, reason):
    monkeypatch.setattr(p, 'MAX_BYTES', 4)
    _, conns, _ = transport(monkeypatch, [response])
    with pytest.raises(p.FetchRefused, match=reason):
        p._download('https://public.test/', 'file://ignored', want)
    assert all(c.closed for c in conns)


@pytest.mark.parametrize('url', ['file:///tmp/x', 'https://user:pass@public.test/x', 'https:///x', 'https://public.test:bad/x'])
def test_download_rejects_invalid_address_before_transport(monkeypatch, url):
    _, conns, addresses = transport(monkeypatch, [])
    with pytest.raises(p.FetchRefused):
        p._download(url, None)
    assert not conns and not addresses


def test_page_images_ranks_filters_deduplicates_and_reads_jsonld():
    markup = '''<meta property="og:image" content="/share.png">
    <meta name="twitter:image" content="/share.png"><link rel="image_src" href="/linked.png">
    <meta property="og:image" content="/logo.png">
    <script type="application/ld+json">{"@graph":[{"image":[{"contentUrl":"/product.png"}]}]}</script>
    <script type="application/ld+json">broken</script>
    <header><img src="/header.png"></header><main>
    <img src="/small.png" width="1"><img src="/bad.svg"><img src="/favicon.png">
    <img src="/fallback.png" srcset="/small-copy.png 1x, /named.png 2x" alt="Super Synth GUI" width="800" height="600">
    <img data-src="/lazy.png" alt="generic"><img src="data:image/png,abc">
    <iframe src="https://www.youtube.com/embed/abcdefghijk"></iframe></main>'''
    result = p.page_images(markup, 'https://vendor.test/page', 'Super Synth')
    urls = [r['image_url'] for r in result]
    assert urls == ['https://vendor.test/share.png', 'https://vendor.test/linked.png',
                    'https://vendor.test/named.png', 'https://vendor.test/product.png',
                    p.youtube_thumbnail('abcdefghijk'), 'https://vendor.test/lazy.png', 'https://vendor.test/header.png']
    assert result[2]['named'] is True and result[-1]['named'] is False


def test_vendor_patterns_requires_evidence_excludes_current_and_deduplicates(monkeypatch):
    class Conn:
        def execute(self, sql, args):
            assert args == ('Acme',)
            return SimpleNamespace(fetchall=lambda: [
                ('Alpha One', 'a', 'https://vendor.test/product/alpha-one', None),
                ('Beta Two', 'b', 'https://vendor.test/product/beta-two', None),
                ('Current', 'CURRENT', 'https://other.test/Current', None),
                ('Lonely', None, 'https://one.test/Lonely', None)])
    monkeypatch.setattr(p, 'picture_info', lambda conn, host: {
        'source': 'web', 'url': 'https://vendor.test/img/AlphaOne.png', 'page_url': None} if host == 'a' else None)
    result = p.vendor_patterns(Conn(), 'Acme', 'current')
    assert result == {'images': [{'template': 'https://vendor.test/img/{nospace}.png', 'pictures': 1, 'links': 0}],
                      'pages': [{'template': 'https://vendor.test/product/{slug}', 'pictures': 0, 'links': 2}]}
    assert p.vendor_patterns(None, None) == {'images': [], 'pages': []}


def test_bing_batch_filters_invalid_urls_and_decodes_fields(monkeypatch):
    rows = [{'murl': 'https://vendor.test/a.png', 'purl': 'file://invalid', 'turl': 'https://thumb.test/a', 't': 'A &amp; B'},
            {'murl': 'https://vendor.test/b.svg', 'turl': 'https://thumb.test/b'},
            {'murl': 'https://vendor.test/c.png', 'turl': 'http://thumb.test/c'},
            {'murl': 'file://bad', 'turl': 'https://thumb.test/d'}]
    body = 'm="{bad}" ' + ' '.join('m="' + html.escape(json.dumps(row), quote=True) + '"' for row in rows)
    seen = []
    monkeypatch.setattr(p, '_download', lambda *a, **kw: (seen.append((a, kw)) or body.encode(), 'ignored'))
    result = p._bing_batch('Synth & FX', 35)
    assert result == [{'image_url': 'https://vendor.test/a.png', 'thumb_url': 'https://thumb.test/a',
                       'page_url': None, 'title': 'A & B', 'site': 'invalid'}]
    assert 'first=35' in seen[0][0][0] and seen[0][1] == {'want': 'html'}
