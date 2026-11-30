"""Exercise the browser's patcher transport payloads against the real HTTP router."""
from fastapi import FastAPI
from fastapi.testclient import TestClient

def test_frontend_transport_contract(monkeypatch, tmp_path):
    from app import patcher_service as svc, playground_audio, web
    calls=[]
    class Player:
        def play(self,*a,**kw): calls.append(('play',a,kw))
        def pause(self): calls.append(('pause',))
        def resume(self): calls.append(('resume',))
        def seek(self,n): calls.append(('seek',n))
        def set_loop(self,n): calls.append(('loop',n))
        def set_mix(self,a,b): calls.append(('mix',a,b))
        def record_on(self,*args): calls.append(('record',args))
    class Runtime: errors={}
    class Adapter:
        runtime=Runtime()
        def set_transport(self, **kwargs): pass
    class Engine:
        adapter=Adapter(); midi_status={}
        loading={}; errors={}; instances={}; proxies={}
        def __init__(self): self.player=Player();self.source=None
        def broadcast_transport(self): pass
        def status(self): return {'playing':False,'paused':False,'processing_available':True,'source':self.source}
        def record_off(self): calls.append(('record_off',))
        def required_loading(self): return False
    monkeypatch.setattr(svc,'_root',tmp_path)
    monkeypatch.setattr(svc,'_graph',None)
    monkeypatch.setattr(svc,'_revision',0)
    monkeypatch.setattr(svc,'_mode','patcher')
    monkeypatch.setattr(svc,'_engine',Engine())
    monkeypatch.setattr(web,'_playback_settings',lambda:{})
    monkeypatch.setattr(playground_audio,'source_for_play',lambda:('fixture.wav',[],1))
    monkeypatch.setattr(playground_audio,'recording_path',lambda:'recording.wav')
    monkeypatch.setattr(playground_audio,'on_record',lambda value:None)
    app=FastAPI();app.include_router(svc.router);client=TestClient(app)
    for payload in [dict(action='play',source='audio',which='source',start_s=0.25,loop=[0.2,0.8]),dict(action='seek',source='audio',seconds=.4),dict(action='loop',source='audio',loop=[.2,.7]),dict(action='mix',source='audio',mute_source=True,mute_recording=False),dict(action='record',source='audio',on=True),dict(action='record',source='audio',on=False),dict(action='pause',source='audio'),dict(action='resume',source='audio')]:
        response=client.post('/api/playground/patcher/transport',json=payload)
        assert response.status_code==200, response.text
        assert response.json()['graph']['version']==1
    assert [c[0] for c in calls]==['play','seek','loop','mix','record','record_off','pause','resume']
    assert calls[1]==('seek',.4) and calls[3]==('mix',0,1)


def test_frontend_layout_revision_conflict(monkeypatch, tmp_path):
    from app import patcher_service as svc
    monkeypatch.setattr(svc.plugin_host, '_midi_settings', lambda: {'reserved': []})
    monkeypatch.setattr(svc, '_root', tmp_path)
    monkeypatch.setattr(svc, '_graph', None)
    monkeypatch.setattr(svc, '_revision', 0)
    monkeypatch.setattr(svc, '_mode', 'single')
    monkeypatch.setattr(svc, '_engine', None)
    app = FastAPI(); app.include_router(svc.router); client = TestClient(app)
    original = client.get('/api/playground/patcher').json()
    graph = original['graph']
    graph['viewport']['x'] = 42
    saved = client.put('/api/playground/patcher/graph', json={'graph':graph, 'revision':original['revision']})
    assert saved.status_code == 200, saved.text
    graph['viewport']['x'] = 99
    rejected = client.put('/api/playground/patcher/graph', json={'graph':graph, 'revision':original['revision']})
    assert rejected.status_code == 409
    assert client.get('/api/playground/patcher').json()['graph']['viewport']['x'] == 42

