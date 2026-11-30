"""Isolated real-page fixture for test_metadata_ui.mjs. No installed plugins or real AI is used."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-metadata-ui-')
os.environ['VEXT_BACKEND_PORT'] = sys.argv[1] if len(sys.argv) > 1 else '8127'
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from PIL import Image
from app import ai_agents, codex_research, db, fl_reorganize, metadata_api, pictures, plugin_host, scan_service, web
from app.config import DB_PATH, PROJECT_ROOT
from app.hosting import waves
import uvicorn

db.init_db(DB_PATH)
folder = PROJECT_ROOT / 'fixture-plugins'
folder.mkdir(parents=True, exist_ok=True)


def png(color):
    buf = io.BytesIO()
    Image.new('RGB', (160, 100), color).save(buf, 'PNG')
    return buf.getvalue()


def add(conn, name, **kw):
    hp = kw.pop('host_path', str(folder / (name + '.vst3')))
    Path(hp).parent.mkdir(parents=True, exist_ok=True)
    Path(hp).touch()
    rec = {'name': name, 'normalized_name': name.lower(), 'host_path': hp, 'format': 'VST3', 'status': 'ok',
           'scanned_at': 'today', 'plugin_type': 'effect', 'plugin_type_basis': 'root_default', 'size_bytes': 2048}
    rec.update(kw)
    keys = list(rec)
    return conn.execute(f"INSERT INTO plugins ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
                        list(rec.values())).lastrowid


with db.connect(DB_PATH) as conn:
    db.seed_categories(conn)
    db.seed_plugin_types(conn)
    missing = add(conn, 'A Missing')
    ambiguous = add(conn, 'B Ambiguous', vendor_note='Two candidates')
    inferred = add(conn, 'C Inferred', vendor='Acme', vendor_source='inferred')
    owner = add(conn, 'D Owner', vendor='Owner', vendor_source='manual')
    db.upsert_enrichment_suggestion(conn, owner, {'vendor': 'Suggested', 'confidence': 'high'})
    for n in range(205):
        add(conn, f'Extra {n:03}', vendor='Acme', vendor_source='moduleinfo')
    bundle = str(folder / 'Plug-Ins V13' / 'C1.bundle')
    flroot = PROJECT_ROOT / 'fixture-fl'
    db.set_setting(conn, 'fl_plugin_db_root', str(flroot / 'Installed'))
    for name in ['C1 comp Mono', 'C1 comp Stereo', 'C1 gate Stereo']:
        hp = waves.variant_path(bundle, name)
        pid = add(conn, name, format='WAVES', host_path=hp, vendor='Waves Audio', vendor_source='default')
        pictures.set_picture(conn, hp, png('red'), source='auto-capture', provenance='bundle',
                             copied_from=pictures._key(bundle), owner_set=0, reason='fixture')
        # A VEXT-owned FL thumbnail, matched by the .nfo binary path.
        fst = flroot / 'Effects' / 'Waves' / (name + '.fst')
        fst.parent.mkdir(parents=True, exist_ok=True)
        fst.write_bytes(b'Fixture preset')
        fst.with_suffix('.nfo').write_text(f'ps_name={name}\nps_files=1\nps_file_filename_0={hp}\n')
        installed = flroot / 'Installed' / 'Effects' / 'VST3' / (name + '.nfo')
        installed.parent.mkdir(parents=True, exist_ok=True)
        installed.write_bytes(fst.with_suffix('.nfo').read_bytes())
        installed.with_suffix('.fst').write_bytes(b'Fixture scanned preset')
        fl_reorganize._Pictures(flroot, True, False, height=128).place(fst, plugin_host.image_path(hp))
    conn.execute("INSERT INTO metadata_jobs(id,kind,verb,section,target,agent,options,items,state,created_at) "
                 "VALUES('b900','ai','reinvestigate','links','links','codex','{}',?,'interrupted','today')",
                 (json.dumps([{'id': missing, 'name': 'A Missing', 'state': 'queued'}]),))

plugin_host.host_issue = lambda *a, **kw: None

@web.app.post('/test/hold-scan')
def hold_scan():
    scan_service._scan_lock.acquire()
    threading.Timer(2, scan_service._scan_lock.release).start()
    return {'ok': True}


def research(*args, **kwargs):
    time.sleep(.2)
    return {'vendor': 'Test Vendor', 'plugin_type': 'effect', 'confidence': 'high'}


codex_research.run_focused = research
codex_research.run_research = research
metadata_api._resolve_agent = lambda conn, agent: ai_agents.AgentConfig('codex', 'fixture', None)


def fake_capture(row, *args, **kwargs):
    time.sleep(.15)
    tmp = Path(plugin_host._capture_tmp(row['host_path']))
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(png('blue'))
    return {'ok': True, 'method': 'print', 'timings': {'total_s': .15}}


class NoSpares:
    def __init__(self, *args):
        pass  # Fixture captures do not launch spare worker processes.
    def fill(self):
        pass  # Fixture captures need no worker pool to refill.
    def take(self): return None
    def close(self):
        pass  # No spare workers were allocated by this fixture.


plugin_host._capture_one = fake_capture
plugin_host._Spares = NoSpares
# Serve the production routes without startup hooks that inspect the real machine.
uvicorn.run(web.app, host='127.0.0.1', port=int(os.environ['VEXT_BACKEND_PORT']), lifespan='off', log_level='warning')
