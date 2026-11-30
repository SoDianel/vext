"""Capture budgets, reusable-worker lifecycle, and real Windows taskbar styles. No installed plugin."""
import atexit
import ctypes
import json
import io
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
WORK = tempfile.mkdtemp(prefix='vext-capture-optimizations-')
os.environ['VEXT_ROOT'] = WORK
atexit.register(shutil.rmtree, WORK, ignore_errors=True)
from app import capture_capacity as capacity, host_worker as hw, plugin_host as ph


def test_capacity_scales_and_caps():
    assert capacity.plan(16 * capacity.GIB, 24)['lanes'] == 8
    assert capacity.plan(8 * capacity.GIB, 12)['lanes'] == 6
    assert capacity.plan(5 * capacity.GIB, 12)['lanes'] == 4
    assert capacity.plan(2 * capacity.GIB, 12)['lanes'] == 1
    assert capacity.plan(8 * capacity.GIB, 12, worker_gb=4)['lanes'] == 1
    assert capacity.plan(400 * capacity.MIB, 12)['lanes'] == 1
    assert capacity.plan(16 * capacity.GIB, 1)['lanes'] == 1


def test_waves_pool_reuses_replaces_and_closes():
    made = []
    def spawn(*args):
        p = SimpleNamespace(dead=False)
        p.poll = lambda: 1 if p.dead else None
        made.append(p)
        return p, None
    with mock.patch.object(ph, '_spawn_worker', side_effect=spawn), mock.patch.object(ph, '_stop_spare') as stop:
        pool = ph._Spares(1)
        first, reused = pool.waves_worker('C:/Fixture/Shell.vst3')
        assert not reused
        same, reused = pool.waves_worker('c:/fixture/shell.vst3')
        assert reused and same is first and len(made) == 1
        first[0].dead = True
        replacement, reused = pool.waves_worker('C:/Fixture/Shell.vst3')
        assert not reused and replacement is not first and len(made) == 2
        pool.close()
        assert stop.call_count == 2
        try:
            pool.waves_worker('C:/Fixture/Shell.vst3')
        except RuntimeError:
            pass
        else:
            raise AssertionError('Closed pool accepted a worker')


def test_capture_window_never_becomes_a_taskbar_app():
    from app.hosting import win_editor
    old_hold, old_editor = hw._hold, hw._editor
    hw._hold, hw._editor = hw._Hold(), hw._Editor()
    window = None
    before = hw._user32.GetForegroundWindow()
    try:
        hw._hold.start(forever=True)
        assert hw._hold.active
        window = win_editor.EditorWindow('VEXT capture fixture', 200, 120, False, on_close=lambda: None)
        window.show()
        style = hw._get_window_long(window.hwnd, hw.GWL_EXSTYLE)
        assert style & hw.WS_EX_TOOLWINDOW
        assert style & hw.WS_EX_NOACTIVATE
        assert not style & hw.WS_EX_APPWINDOW
        assert hw._hold.cloaked(window.hwnd)
        hw._hold.uncloak_all(bottom=True)
        style = hw._get_window_long(window.hwnd, hw.GWL_EXSTYLE)
        assert style & hw.WS_EX_TOOLWINDOW and not style & hw.WS_EX_APPWINDOW
        assert hw._user32.GetForegroundWindow() != window.hwnd
    finally:
        if window:
            window.destroy()
        if hw._hold._hook:
            hw._user32.UnhookWindowsHookEx(hw._hold._hook)
        hw._hold, hw._editor = old_hold, old_editor


def test_warm_spare_reservations_prevent_oversubscription():
    started = threading.Event()
    release = threading.Event()
    def spawn(*args):
        started.set(); release.wait(2)
        return SimpleNamespace(poll=lambda: None), None
    with mock.patch.object(ph, '_spawn_worker', side_effect=spawn) as make, mock.patch.object(ph, '_stop_spare'):
        pool = ph._Spares(1)
        worker = threading.Thread(target=pool.fill)
        worker.start(); assert started.wait(1)
        pool.fill()
        assert make.call_count == 1
        pool.close(); release.set(); worker.join(2)
        assert not worker.is_alive() and not pool._items


def test_reused_worker_has_no_leftover_watchdog():
    messages = []
    class Pipe:
        def write(self, text):
            messages[:] = [json.dumps(m)+'\n' for m in (
                {'event':'loaded','load_s':.01}, {'event':'captured_auto','seconds':.01,'method':'print'},
                {'event':'capture_ready'})]
        def flush(self): pass
    class Reader:
        def __iter__(self): return iter(messages)
    proc=mock.Mock(stdin=Pipe(),stdout=Reader())
    proc.poll.return_value=None
    row={'id':1,'name':'Fixture','format':'WAVES','host_path':'C:/Fixture/Plugin.bundle/Fixture'}
    spares=SimpleNamespace(waves_worker=lambda path:((proc,None),True))
    with mock.patch.object(ph,'launch_target',return_value=('C:/Fixture/Shell.vst3',['--format','VST3','--waves','Fixture'])), \
         mock.patch.object(ph,'worker_arch',return_value='x64'), mock.patch.object(ph,'record_result'), \
         mock.patch.object(ph,'kill_tree') as kill, mock.patch.object(ph,'PICTURE_DRAW_TIMEOUT_S',.01):
        first=ph._capture_one(row,spares)
        second=ph._capture_one(row,spares)
        time.sleep(.3)
        assert first['ok'] and second['ok'] and second['timings']['shell_reused']
        kill.assert_not_called()


def test_memory_pressure_delays_new_capture_admission():
    row={'id':2,'name':'Fixture','format':'CLAP','vendor':'Fixture','host_path':'C:/fixture.clap'}
    with mock.patch.object(ph.capture_capacity,'available_memory',return_value=100*capacity.MIB) as available:
        job=ph._PictureJob('fixture',None,None)
        job.pending=[row];job.busy={'other-vendor'}
        found=[]
        waiter=threading.Thread(target=lambda:found.append(job.next_row()))
        waiter.start();time.sleep(.05)
        assert not found and job.pending == [row]
        available.return_value=4*capacity.GIB
        with job.turn:job.turn.notify_all()
        waiter.join(1)
        assert found == [row]


def test_direct_controller_failure_uses_existing_capture_path():
    row={'id':3,'name':'Fixture','format':'WAVES','host_path':'C:/fixture.bundle/Fixture'}
    failed={'ok':False,'code':'failed','timings':{'capture_host':'waves'}}
    captured={'ok':True,'timings':{}}
    spares=object()
    with mock.patch.object(ph,'_capture_one',side_effect=[failed,captured]) as capture, \
         mock.patch.object(ph,'_swap_in',side_effect=lambda row,result:result), mock.patch.object(ph,'_discard_tmp') as cleanup:
        result=ph._picture_one(row,spares,{})
        assert result['ok'] and result['timings']['capture_fallback']
        assert capture.call_args_list[0].args[1] is spares
        assert capture.call_args_list[1].args[1] is None
        cleanup.assert_called_once()


def test_capture_server_initializes_factory_once():
    from app.hosting import vst3, win_editor
    requests=[{'cmd':'load','path':'C:/fixture.vst3','args':['--format','VST3','--waves','Fixture','--capture','fixture.png']}]*3
    stdin=io.StringIO('\n'.join(json.dumps(r) for r in requests+[{'cmd':'quit'}])+'\n')
    factory=SimpleNamespace(names=['Fixture'])
    plugin=SimpleNamespace(name='Fixture',show_editor=lambda done:done.wait(1),close=lambda:None)
    old_editor,old_hold=hw._editor,hw._hold
    try:
        with mock.patch('sys.stdin',stdin), mock.patch.object(vst3,'CaptureModule',return_value=factory) as make, \
             mock.patch.object(vst3,'Vst3Plugin',return_value=plugin) as create, \
             mock.patch.object(win_editor,'MainThread'), mock.patch.object(hw,'_add_dll_dirs'), \
             mock.patch.object(hw,'_Editor',return_value=SimpleNamespace(owner=None)), \
             mock.patch.object(hw,'_Hold',return_value=SimpleNamespace(start=lambda forever:None,_hook=None,active=True,stop_own_hook=lambda:None)), \
             mock.patch.object(hw,'_watch_loading',side_effect=lambda done:done.wait(1)), \
             mock.patch.object(hw,'_watch_editor'), mock.patch.object(hw,'_auto_capture',side_effect=lambda path,done,screen:done.set()), \
             mock.patch.object(hw,'emit') as emit, mock.patch.object(hw,'_exit_now',side_effect=SystemExit(0)):
            try:hw._capture_server()
            except SystemExit:pass
            assert make.call_count==1 and create.call_count==3
            assert sum(c.args[0]=='capture_ready' for c in emit.call_args_list)==3
    finally:
        hw._editor,hw._hold=old_editor,old_hold
