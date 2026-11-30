from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import codex_research as research


def test_sanitize_links_mutates_and_explains_each_rejection():
    data = dict(kvr_url='https://wrong.example/p', equipboard_url='https://equipboard.com/p',
                store_url='file:///local', url='https://kvraudio.com/p',
                vendor_url='https://www.pluginboutique.com/p', notes='Existing.')
    assert research.sanitize_links(data) is data
    assert data['equipboard_url'] == 'https://equipboard.com/p'
    assert all(data[k] is None for k in ('kvr_url', 'store_url', 'url', 'vendor_url'))
    assert data['notes'].startswith('Existing. Dropped:')
    assert all(s in data['notes'] for s in ("isn't on kvraudio.com", "isn't a web address", 'database page', 'reseller'))
    good = {'store_url': 'https://vendor.example/p', 'kvr_url': 'https://www.kvraudio.com/p'}
    assert research.sanitize_links(good) == good and 'notes' not in good
