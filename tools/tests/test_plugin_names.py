"""Display-name normalization and conservative cross-format grouping. Synthetic records only."""
import atexit
import os
from pathlib import Path
import shutil
import sys
import tempfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
WORK = tempfile.mkdtemp(prefix='vext-plugin-names-')
os.environ['VEXT_ROOT'] = WORK
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
from app import db, dedup, scanner


@pytest.mark.parametrize('name,key', [
    ('GTR Solo Tool Rack Mono/Stereo','gtrsolotoolrackmonostereo'),
    ('H-Delay Mono/Stereo','hdelaymonostereo'),
    ('LoAir 5.0/5.1','loair5.05.1'), ('LoAir 5.1','loair5.1'),
    ('MasterComp Compressor v3.1','mastercompcompressorv3.1'),
    ('Plugin v3.2','pluginv3.2'), ('Plugin 2.0','plugin2.0'),
    ('Twin','twin'), ('Darwin','darwin'), ('Synth64','synth64'), ('Synth 64','synth64'),
    ('Model32','model32'), ('Win','win'), ('CLAP','clap'),
    ('Master EQ-432','mastereq432'),
    ('Example (x64)','example'), ('Example_x86.dll','example'),
    ('Example.VST3','example'), ('Example [AAX]','example'), ('Example-CLAP','example'),
    ('Example (64)','example64'), ('Example [32]','example32'), ('Example 64-bit','example'),
    ('Example [VST3] (x64)','example'), ('Example.dll (x64)','example'),
    ('Example_win64.dll','example'), ('Example Win','examplewin'), ('Example WIN','example'),
    ('Hand Clap','handclap'), ('Example CLAP','example'), ('Example_clap','example'),
    ('L1+ Ultramaximizer','l1+ultramaximizer'), ('EQ+','eq+'), ('C# Synth','c#synth'),
    ('Écho','écho'), ('E\u0301cho','écho'), ('音楽合成器','音楽合成器'),
    ('Синтезатор','синтезатор'), ('ＡＢＣ１２３','abc123'),
    ('संगीत','संगीत'), ('संगत','संगत'),
    ('Example\\Layer','examplelayer'), ('  Example  ','example'),
])
def test_names_preserve_identity_and_strip_only_explicit_tags(name,key):
    assert scanner.normalize_name(name) == key


def row(pid,name,vendor='Fixture',fmt='VST3',**extra):
    return {'id':pid,'name':name,'normalized_name':'stale-key','vendor':vendor,'format':fmt,
            'host_path':f'C:/fixture/{pid}.{fmt.lower()}','bitness':64, 'link_group':None,**extra}


@pytest.mark.parametrize('left,right', [
    ('GTR Solo Tool Rack Mono/Stereo','H-Delay Mono/Stereo'),
    ('LoAir 5.0/5.1','LoAir 5.1'), ('Example v3.1','Example v3.2'),
    ('Twin','T'), ('Synth64','Synth'), ('Example (64)','Example'), ('Hand Clap','Hand'),
    ('Example Win','Example'), ('EQ+','EQ'), ('音楽合成器','別の合成器'), ('संगीत','संगत'),
    ('!!!','???'), ('???','???'),
])
def test_different_products_never_collapse_or_generate_cleanup_proposals(left,right):
    rows=[row(1,left,fmt='CLAP'),row(2,right)]
    grouped=dedup.unify_groups(rows)
    assert grouped[1] != grouped[2]
    assert not dedup.superseded_candidates(rows)


def test_normal_format_aliases_and_vendor_prefixes_still_group():
    rows=[row(1,'Fixture Audio Example',vendor='Fixture Audio',fmt='CLAP'),
          row(2,'Example (x64)',vendor='Fixture Audio Ltd'),row(3,'Example_VST2.dll',vendor=None,fmt='VST2')]
    assert len(set(dedup.unify_groups(rows).values()))==1


def test_explicit_owner_links_still_override_name_differences():
    rows=[row(1,'Custom name',link_group='owner-link'),row(2,'Original name',link_group='owner-link')]
    assert len(set(dedup.unify_groups(rows).values()))==1


@pytest.mark.parametrize('a,b,match', [
    ('Waves','Waves Audio',True),('FabFilter','FabFilter Software Instruments',True),
    ('Image-Line','Image Line',True),('Fixture','Fixture Ltd',True),
    ('Art','Arturia',False),('Waves','NewWaves',False),('Xfer','SuperXfer',False),
    ('音楽会社','別会社',False),('東京音楽','東京音楽',True),
    ('कंपनी','कपनी',False),
    ('Vendor+','Vendor',False),('Vendor',None,False), (None,None,True),
])
def test_vendor_aliases_require_a_known_qualifier_not_arbitrary_substrings(a,b,match):
    assert dedup.vendor_match(a,b) == match


@pytest.mark.parametrize('name',[None,'','   ','  nuw  ','Pro tools\0'])
def test_empty_or_shared_engine_product_names_use_the_real_filename(name):
    assert scanner._clean_name(name,'Actual Product')=='Actual Product'


def test_legacy_keys_are_refreshed_once_without_changing_manual_names(tmp_path):
    path=str(tmp_path/'plugins.db')
    db.init_db(path)
    with db.connect(path) as conn:
        conn.execute("DELETE FROM settings WHERE key='normalized_name_rules'")
        conn.execute("INSERT INTO plugins(name,normalized_name,name_source,vendor,format,host_path,description,scanned_at) "
                     "VALUES(?,?,'manual','Fixture','WAVES','C:/fixture','Owner notes','now')",
                     ('Example Mono/Stereo','stereo'))
        assert db.backfill_normalized_names(conn)==1
        got=conn.execute('SELECT name,normalized_name,name_source,description FROM plugins').fetchone()
        assert tuple(got)==('Example Mono/Stereo','examplemonostereo','manual','Owner notes')
        assert db.backfill_normalized_names(conn)==0


def test_browse_api_splits_slash_names_even_before_cached_keys_are_refreshed(tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    from app import web
    path=str(tmp_path/'browse.db')
    db.init_db(path)
    with db.connect(path) as conn:
        for i,name in enumerate(('Rack Mono/Stereo','Delay Mono/Stereo','Phaser Mono/Stereo')):
            conn.execute("INSERT INTO plugins(name,normalized_name,vendor,format,host_path,scanned_at) "
                         "VALUES(?,'stereo','Fixture','WAVES',?,'now')",(name,f'C:/fixture/{i}.bundle'))
    monkeypatch.setattr(web,'DB_PATH',path)
    response=TestClient(web.app,base_url='http://127.0.0.1').get('/api/plugins',params={'unify':'1'})
    assert response.status_code==200
    rows=response.json()
    assert len(rows)==3
    assert all(len(r['copies'])==1 for r in rows)
