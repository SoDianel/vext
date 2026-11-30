import os,sys,tempfile,time,json
from pathlib import Path
os.environ['VEXT_ROOT']=tempfile.mkdtemp(prefix='vext-splash-fixture-')
os.environ['VEXT_VIRTUAL_MIDI']='0'
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from app import db,web
from app.config import DB_PATH
from fastapi import HTTPException
db.init_db(DB_PATH)
with db.connect(DB_PATH) as conn:
    db.set_setting(conn,'watch_plugin_folders','0')
    db.set_setting(conn,'fl_plugin_db_root',str(Path(os.environ['VEXT_ROOT'])/'Installed'))
    db.set_setting(conn,'fl_studio_root',str(Path(os.environ['VEXT_ROOT'])/'FL'))
web._start_midi_monitor=lambda:None
web._startup_housekeeping=lambda:None
snapshot={'total':918,'total_size_bytes':1024**3,'vendors_total':100,'last_scan_at':None,
          'by_format':[{'format':'VST3','count':918,'size_bytes':1024**3}],
          'by_category':[{'name':'Fixture category','count':918}],
          'by_vendor':[{'name':'Fixture Audio','count':918,'size_bytes':1024**3}],
          'by_type':[{'type':'effect','count':918}],'by_bitness':{'64':918,'32':0,'unknown':0},
          'health':{},'playground':{'hostable':918,'with_image':0,'catalog':918},
          'fl':{'installed':False,'detected':0,'fl_cloud':0},'usage':{'total':0,'week':0,'top':[],'top_week':[]}}
failed=False
def dashboard():
    time.sleep(3)
    if failed:raise HTTPException(500,'Fixture unavailable')
    return snapshot
for route in web.app.routes:
    if getattr(route,'path',None)=='/api/dashboard':route.dependant.call=dashboard
@web.app.get('/test/fail')
def fail():
    global failed
    failed=True
    return {'ok':True}
import uvicorn
@web.app.get('/test/reset')
def reset():
    global failed
    failed=False
    return {'ok':True}
uvicorn.run(web.app,host='127.0.0.1',port=int(sys.argv[1]) if len(sys.argv)>1 else 8137,log_level='warning')
