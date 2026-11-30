from pathlib import Path
import tempfile, contextlib, threading
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from app import patcher_service as svc

ROOT = Path.cwd()
TEMP = tempfile.TemporaryDirectory(prefix='vext-real-router-ui-')
svc._root = Path(TEMP.name)
svc._graph = None
svc._revision = 0
svc._mode = 'patcher'
svc.plugin_host._midi_settings = lambda: {'reserved': []}
ROWS = {1: {'id':1, 'name':'Fixture EQ', 'vendor':'Fixture', 'format':'VST3', 'host_path':'fixture.vst3', 'plugin_type':'effect'}, 2: {'id':2, 'name':'FL Studio', 'vendor':'Image-Line', 'format':'VST3', 'host_path':'fl.vst3', 'plugin_type':'synth'}, 3: {'id':3, 'name':'Direct FL', 'vendor':'Image-Line', 'format':'FL-NATIVE', 'host_path':'native.fst', 'plugin_type':'effect'}}
svc.db.connect = lambda _: contextlib.nullcontext(object())
svc.db.get_plugin = lambda conn, id: ROWS.get(id)
svc.db.catalog_plugins = lambda conn: list(ROWS.values())
class Proxy:
    def snapshot(self): return {}
    def get_state(self): return {'complete': True, 'format':'fixture', 'data':'AA=='}
class Engine:
    def __init__(self):
        self.instances={}; self.loading={}; self.errors={}; self.proxies={}; self.midi_status={}; self.render_lock=threading.RLock()
        self.adapter=type('Adapter',(),{'runtime':type('Runtime',(),{'errors':{}})()})()
    def update(self, graph):
        self._graph=graph
        ids=[n['id'] for n in graph['nodes'] if n['kind']=='plugin']
        self.instances={id:i+1 for i,id in enumerate(ids)}; self.proxies={id:Proxy() for id in ids}
    def status(self): return {'processing_available':True, 'playing':False, 'source':None, 'output_peak':1.2, 'output_clipping':True}
svc._engine=Engine()
app=FastAPI()
app.mount('/static', StaticFiles(directory=ROOT / 'app/static'), name='static')
app.include_router(svc.router)
@app.get('/api/playground/plugins')
def catalog(): return [dict(row,categories=['Instrument' if row['plugin_type']=='synth' else 'Effect'],has_image=False) for row in ROWS.values()]
@app.get('/api/midi/devices')
def midi(): return {'inputs':[],'reserved_inputs':[]}
@app.get('/playground-patcher.js')
def js(): return FileResponse(ROOT / 'app/static/js/playground-patcher.js',media_type='text/javascript')
@app.get('/playground.css')
def css(): return FileResponse(ROOT / 'app/static/css/playground.css',media_type='text/css')
@app.get('/')
def index():
    return HTMLResponse('''<!doctype html><html><head><meta charset="utf-8"><link rel="stylesheet" href="playground.css"><style>:root{--bg-control:#242832;--bg-subtle:#191c24;--bg-hover:#333947;--separator:#444;--separator-strong:#777;--accent:#66b8ed;--accent-text:#8bd4ff;--accent-soft:#273e50;--fg:#eee;--fg-3:#aaa;--warn:#eca;--shadow-2:0 4px 16px #0007}body{color:var(--fg);background:#101218;font:14px sans-serif}button,select,input{background:#333b48;color:#eee;border:1px solid #596171;border-radius:4px;padding:6px}.pg-plugins{height:600px;width:650px;background:var(--bg-control)}</style></head><body><section class="pg-plugins"><div class="pg-processing-switch"><button data-mode="single">Single</button><button data-mode="patcher">Patcher</button></div><div class="pg-single">Single plugin list</div><div class="pg-patcher" hidden></div></section><script>window.VEXT={escHtml:s=>String(s).replace(/[&<>\"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;'}[c])), promptDialog:async()=> 'Fixture preset',api:async(path,opts)=>{const r=await fetch(path,opts);const body=await r.json();if(!r.ok){const e=new Error(body.detail);e.status=r.status;throw e}return body}};</script><script src="playground-patcher.js"></script><script>window.component=VEXT.PlaygroundPatcher.create(document.querySelector('.pg-plugins'),{onLayout(){}})</script></body></html>''')
