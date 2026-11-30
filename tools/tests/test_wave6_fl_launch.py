"""Wave 6 characterization: fl_launch.send/_library_plugins, fl_index.rebuild, waves_watch._run.

Fakes replace threads, MIDI, the controller queue, the catalog and the filesystem
predicates that need privileges (symlinks), so each branch runs deterministically.
"""
import contextlib
import hashlib
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import wave6_fl_support  # noqa: F401  (isolation before app imports)
import pytest

from app import fl_index, fl_launch, midi_protocol, virtual_midi_service, waves_watch
from app.hosting import midi_output


# ---------------------------------------------------------------- fl_launch.send

class Threads:
    """Runs the MIDI transport thread inline; records the redelivery thread without running it."""

    def __init__(self):
        self.started = []

    def Thread(self, target, name=None, daemon=None):
        owner = self

        class Fake:
            def start(self):
                owner.started.append((name, target))
                if name == 'fl-midi-stream':
                    target()
        return Fake()


@pytest.fixture
def sender(monkeypatch):
    s = SimpleNamespace(queued=[], streamed=[], authorized=[], revoked=[], logged=[], sleeps=[],
                        info={'installed': True, 'update_available': False, 'port': 'Port A'},
                        connected=True, threads=Threads(), queue_error=None, stream_error=None,
                        on_message=None, connection_calls=0)
    monkeypatch.setattr(fl_launch, '_result', {'state': 'idle'})
    monkeypatch.setattr(fl_launch, 'status', lambda: dict(fl_launch._result))
    monkeypatch.setattr(fl_launch, 'setup_info', lambda conn: dict(s.info))

    def connection(conn):
        s.connection_calls += 1
        return {'connected': s.connected}
    monkeypatch.setattr(fl_launch, 'connection', connection)
    monkeypatch.setattr(fl_launch, '_read_json', lambda path: {'secret': 'fixture-secret'})

    def enqueue(request):
        s.queued.append(request)
        if s.queue_error:
            raise s.queue_error
    monkeypatch.setattr(fl_launch, '_enqueue_controller_request', enqueue)
    monkeypatch.setattr(fl_launch, '_log_once', lambda key, text, level='error': s.logged.append((key, text, level)))
    monkeypatch.setattr(fl_launch, 'threading', SimpleNamespace(Thread=s.threads.Thread, Event=threading.Event))
    monkeypatch.setattr(fl_launch.time, 'sleep', lambda seconds: s.sleeps.append(seconds))
    monkeypatch.setattr(virtual_midi_service, 'authorize_for_port', lambda port, rid: s.authorized.append((port, rid)))
    monkeypatch.setattr(virtual_midi_service, 'revoke_for_port', lambda port, rid: s.revoked.append((port, rid)))

    def stream(port, messages, before_send=None, keep_open=False):
        assert keep_open is True
        for n, message in enumerate(messages):
            if n == 0 and before_send:
                before_send(message)
            s.streamed.append((port, message))
            if s.on_message:
                s.on_message(n)
        if s.stream_error:
            raise s.stream_error
    monkeypatch.setattr(midi_output, 'stream_sysex', stream)
    return s


@pytest.mark.parametrize('state', ['pending', 'accepted', 'activating'])
def test_wave6_send_refuses_while_a_request_runs(sender, state):
    fl_launch._result = {'state': state}
    with pytest.raises(ValueError, match='Wait for the current FL request'):
        fl_launch.send(None)
    assert sender.queued == []


@pytest.mark.parametrize('info, connected, preset, message', [
    ({'installed': False}, True, None, 'Install the VEXT controller'),
    ({'installed': False, 'update_available': True}, True, None, 'Install the VEXT controller'),
    ({'update_available': True}, True, None, 'Update the VEXT controller'),
    ({}, False, {'name': 'P'}, 'Connect the VEXT controller'),
])
def test_wave6_send_preflight_errors_in_order(sender, info, connected, preset, message):
    sender.info.update(info)
    sender.connected = connected
    with pytest.raises(ValueError, match=message):
        fl_launch.send(None, preset)
    assert sender.queued == [] and fl_launch._result == {'state': 'idle'}


def test_wave6_send_ping_skips_connection_and_streams_one_command(sender):
    sender.connected = False  # a ping never requires an existing connection
    result = fl_launch.send(None)
    assert sender.connection_calls == 0
    request = sender.queued[0]
    assert request['command'] == 'ping' and request['preset'] is None and request['secret'] == 'fixture-secret'
    assert request['revision'] == fl_launch.CONTROLLER_REVISION and len(request['id']) == 32
    assert request['expires'] == pytest.approx(request['created_at'] + 25, abs=1)
    assert result == {'id': request['id'], 'state': 'pending', 'expires': request['expires'], 'plugin': '',
                      'message': 'Waiting for FL Studio acknowledgement...'}
    assert sender.streamed == [('Port A', midi_protocol.command(request['id'], request))]
    assert sender.authorized == [('Port A', request['id'])] and sender.revoked == []
    assert [name for name, _ in sender.threads.started] == ['fl-local-delivery', 'fl-midi-stream']


@pytest.mark.parametrize('navigate_only, command', [(False, 'load'), (True, 'locate')])
def test_wave6_send_load_streams_ticks_until_request_settles(sender, navigate_only, command):
    preset = {'name': 'Fixture Synth', 'route': ['a', 'b', 'c']}

    def progress(n):
        if n == 1:
            fl_launch._result['state'] = 'accepted'   # still running: ticks continue
        elif n == 3:
            fl_launch._result['state'] = 'sent'       # settled: the generator stops
    sender.on_message = progress
    result = fl_launch.send(None, preset, navigate_only=navigate_only)
    request = sender.queued[0]
    assert request['command'] == command and request['preset'] == preset
    tick = midi_protocol.tick(request['id'])
    assert [m for _, m in sender.streamed] == [midi_protocol.command(request['id'], request), tick, tick, tick]
    assert sender.sleeps == [.04, .04, .04, .04]
    assert result['plugin'] == 'Fixture Synth' and result['state'] == 'sent'


def test_wave6_send_ticks_stop_when_another_request_replaces_it(sender):
    sender.on_message = lambda n: fl_launch._result.update(id='other') if n == 0 else None
    fl_launch.send(None, {'name': 'X'})
    assert len(sender.streamed) == 1


def test_wave6_send_queue_failure_marks_error_without_threads(sender):
    sender.queue_error = OSError('disk full')
    with pytest.raises(ValueError, match='Could not queue the FL controller request: disk full'):
        fl_launch.send(None)
    assert fl_launch._result['state'] == 'error'
    assert sender.threads.started == [] and sender.streamed == []


def test_wave6_send_midi_failure_revokes_and_keeps_local_queue(sender):
    sender.stream_error = ValueError('no port')
    result = fl_launch.send(None)
    request = sender.queued[0]
    assert result['state'] == 'pending'
    assert sender.revoked == [('Port A', request['id'])]
    assert sender.logged == [(('midi-fallback', 'Port A'),
                              'MIDI wake-up unavailable; the signed local controller queue remains active: no port',
                              'warning')]


def test_wave6_send_redelivery_repeats_same_nonce_only_while_pending(sender):
    fl_launch.send(None)
    deliver = dict(sender.threads.started)['fl-local-delivery']
    request = sender.queued[0]
    deliver()
    assert sender.queued == [request] * 4 and sender.sleeps == [.25, .5, 1]
    sender.queued.clear(); sender.sleeps.clear()
    fl_launch._result['state'] = 'accepted'
    deliver()
    assert sender.queued == [] and sender.sleeps == [.25]
    fl_launch._result.update(state='pending', id='replaced')
    sender.sleeps.clear()
    deliver()
    assert sender.queued == [] and sender.sleeps == [.25]
    fl_launch._result['id'] = request['id']
    sender.queue_error = OSError('busy')
    sender.sleeps.clear()
    deliver()
    assert len(sender.queued) == 1 and sender.sleeps == [.25]  # stops after the first failed redelivery


# ---------------------------------------------------------------- fl_launch._library_plugins

def _write(path, data=b'fixture'):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding='utf-8')
    else:
        path.write_bytes(data)
    return path


@pytest.fixture
def library(tmp_path, monkeypatch):
    root = tmp_path / 'Plugin database'
    installed = root / 'Installed'
    eff, gen = installed / 'Effects', installed / 'Generators'
    matched = _write(eff / 'VST3' / 'Acme' / 'Matched.fst')
    plain = _write(eff / 'VST3' / 'Plain.fst')
    unmatched = _write(gen / 'CLAP' / 'Unmatched.fst')
    _write(unmatched.with_suffix('.nfo'), 'ps_name=Nice Name\nps_vendor=Nfo Vendor\n')
    _write(unmatched.with_suffix('.png'), b'png')
    nonfo = _write(eff / 'Fruity' / 'b nonfo.fst')
    _write(eff / 'VST' / 'New' / 'Staged.fst')
    _write(eff / 'VST' / 'NEW' / 'deeper' / 'Staged2.fst')
    linked = _write(eff / 'VST' / 'Linked.fst')
    inside = _write(eff / 'VST' / 'LinkedDir' / 'Inside.fst')
    outside = _write(eff / 'VST' / 'Outside.fst')
    dup = _write(gen / 'VST' / 'Duplicate.fst')
    bad_nfo = _write(gen / 'VST3' / 'BadNfo.fst')
    raising = _write(gen / 'VST3' / 'Raising.fst')
    _write(installed / 'Effects' / 'Other' / 'NotScanned.fst')
    elsewhere = _write(tmp_path / 'elsewhere' / 'Outside.fst')
    fake_links = {linked, eff / 'VST' / 'LinkedDir', bad_nfo.with_suffix('.nfo')}
    real_is_symlink, real_resolve = Path.is_symlink, Path.resolve

    def is_symlink(self):
        return self in fake_links or real_is_symlink(self)

    def resolve(self, strict=False):
        if self == outside:
            return elsewhere
        if self == dup:
            return real_resolve(matched)
        return real_resolve(self, strict)
    monkeypatch.setattr(Path, 'is_symlink', is_symlink)
    monkeypatch.setattr(Path, 'resolve', resolve)
    rows = {1: {'id': 1, 'vendor': 'Acme Rows', 'host_path': 'h1'}, 2: {'id': 2, 'vendor': '', 'host_path': 'h2'}}
    records = [
        {'fst': matched, 'id': 1, 'fields': {'ps_name': 'Matched Name', 'Bitmap': 'x.png'}},
        {'fst': plain, 'id': 2, 'fields': {}},
        {'fst': bad_nfo, 'id': 1, 'fields': {'ps_name': 'never used'}},
        {'fst': raising, 'id': 'raise', 'fields': {'ps_name': 'never used'}},
        {'fst': dup, 'id': 2, 'fields': {}},
    ]

    def match(conn, record, index):
        if record['id'] == 'raise':
            raise ValueError('ambiguous')
        return rows[record['id']]
    monkeypatch.setattr(fl_launch, 'roots', lambda conn: (installed, root))
    monkeypatch.setattr(fl_launch.fl_records, 'context', lambda conn: {'records': records})
    monkeypatch.setattr(fl_launch.fl_records, 'match', match)
    monkeypatch.setattr(fl_launch.db, 'category_tags_by_plugin', lambda conn: {1: [('Reverb', 'reverb', 'x'), ('Delay', 'delay', 'y')]})
    monkeypatch.setattr(fl_launch.pictures, 'picture_index', lambda: {'h1': 7})
    monkeypatch.setattr(fl_launch.pictures, 'picture_stamp', lambda host, index: index.get(host))
    manifest = {'entries': {'Installed/Effects/VST3/Acme/Matched.fst': {'path': 'VEXT/Effects/01 A-M/Matched.fst'},
                            'Installed/Effects/VST3/Plain.fst': {'path': 'VEXT/Effects/Plain.fst'}}}
    box = {'manifest': manifest}

    def index_manifest(root_arg):
        assert root_arg == root
        if isinstance(box['manifest'], Exception):
            raise box['manifest']
        return box['manifest']
    monkeypatch.setattr(fl_launch, '_index_manifest', index_manifest)
    return SimpleNamespace(root=root, box=box, nonfo=nonfo)


LIBRARY_EXPECTED = [
    {'id': None, 'key': 'Installed/Effects/Fruity/b nonfo.fst', 'browser_key': None, 'index_group': None,
     'name': 'b nonfo', 'vendor': 'Unassigned', 'plugin_type': 'effect', 'format': 'Fruity',
     'categories': [{'name': 'Effects'}], 'has_image': False, 'has_preset_image': False},
    {'id': None, 'key': 'Installed/Generators/VST3/BadNfo.fst', 'browser_key': None, 'index_group': None,
     'name': 'BadNfo', 'vendor': 'Unassigned', 'plugin_type': 'synth', 'format': 'VST3',
     'categories': [{'name': 'Generators'}], 'has_image': False, 'has_preset_image': False},
    {'id': 1, 'key': 'Installed/Effects/VST3/Acme/Matched.fst', 'browser_key': 'VEXT/Effects/01 A-M/Matched.fst',
     'index_group': '01 A-M', 'name': 'Matched Name', 'vendor': 'Acme Rows', 'plugin_type': 'effect',
     'format': 'VST3', 'categories': [{'name': 'Effects'}, {'name': 'Reverb'}, {'name': 'Delay'}],
     'has_image': True, 'has_preset_image': True},
    {'id': None, 'key': 'Installed/Generators/CLAP/Unmatched.fst', 'browser_key': None, 'index_group': None,
     'name': 'Nice Name', 'vendor': 'Nfo Vendor', 'plugin_type': 'synth', 'format': 'CLAP',
     'categories': [{'name': 'Generators'}], 'has_image': False, 'has_preset_image': True},
    {'id': 2, 'key': 'Installed/Effects/VST3/Plain.fst', 'browser_key': 'VEXT/Effects/Plain.fst',
     'index_group': None, 'name': 'Plain', 'vendor': 'Unassigned', 'plugin_type': 'effect', 'format': 'VST3',
     'categories': [{'name': 'Effects'}], 'has_image': False, 'has_preset_image': False},
    {'id': None, 'key': 'Installed/Generators/VST3/Raising.fst', 'browser_key': None, 'index_group': None,
     'name': 'Raising', 'vendor': 'Unassigned', 'plugin_type': 'synth', 'format': 'VST3',
     'categories': [{'name': 'Generators'}], 'has_image': False, 'has_preset_image': False},
]


def test_wave6_library_plugins_filters_enriches_and_sorts(library):
    result = fl_launch._library_plugins(None)
    # Linked file/dir, New (any case, any depth), outside-root resolution, the unscanned
    # format folder and the second path resolving to Matched.fst are all absent.
    assert result == LIBRARY_EXPECTED


def test_wave6_library_plugins_invalid_manifest_keeps_listing(library):
    library.box['manifest'] = ValueError('needs re-index')
    result = fl_launch._library_plugins(None)
    assert [r['key'] for r in result] == [r['key'] for r in LIBRARY_EXPECTED]
    assert all(r['browser_key'] is None and r['index_group'] is None for r in result)
    library.box['manifest'] = None
    assert [r['browser_key'] for r in fl_launch._library_plugins(None)] == [None] * len(LIBRARY_EXPECTED)


def test_wave6_library_plugins_skips_entries_whose_reads_fail(library, monkeypatch):
    real = fl_launch.fl_records.fields

    def fields(path):
        if Path(path).stem == 'b nonfo':
            raise OSError('locked')
        return real(path)
    monkeypatch.setattr(fl_launch.fl_records, 'fields', fields)
    keys = [r['key'] for r in fl_launch._library_plugins(None)]
    assert 'Installed/Effects/Fruity/b nonfo.fst' not in keys and len(keys) == len(LIBRARY_EXPECTED) - 1


# ---------------------------------------------------------------- fl_index.rebuild

@pytest.fixture
def index_source(tmp_path, monkeypatch):
    source = tmp_path / 'Plugin database' / 'Installed'
    records = []
    for section, name in (('Effects', 'Alpha'), ('Effects', 'beta'), ('Generators', 'Gamma'), ('Effects', 'Gone')):
        nfo = _write(source / section / 'VST3' / (name + '.nfo'), f'ps_name={name}\n')
        fst = nfo.with_suffix('.fst')
        if name != 'Gone':
            _write(fst, name.encode() * 3)
        records.append({'nfo': nfo, 'fst': fst, 'section': section, 'name': name,
                        'fields': {'ps_name': name, 'bitmap': 'x.png'}})
    box = {'records': records, 'calls': 0}

    def installed(conn):
        box['calls'] += 1
        if box.get('mutate') and box['calls'] == 2:
            records[0]['nfo'].write_text('ps_name=changed\n', encoding='utf-8')
        return list(box['records'])
    monkeypatch.setattr(fl_index.fl_records, 'installed', installed)
    monkeypatch.setattr(fl_index.db, 'get_setting', lambda conn, key, default=None: str(source))
    return SimpleNamespace(source=source, records=records, box=box, target=source.parent / 'VEXT')


def _expected_signature(records, source):
    digest = hashlib.sha256(b'vext-alphabetical-v2:30')
    for record in records:
        if not record['fst'].is_file():
            continue
        for path in (record['nfo'], record['fst']):
            digest.update(path.relative_to(source).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def test_wave6_rebuild_unavailable_source(tmp_path, monkeypatch):
    monkeypatch.setattr(fl_index.db, 'get_setting', lambda conn, key, default=None: str(tmp_path / 'missing'))
    assert fl_index.rebuild(None) == {'state': 'unavailable',
                                      'message': 'Set the FL Installed database folder in Configuration > DAWs.'}


def test_wave6_rebuild_signature_commit_current_and_force(index_source):
    s = index_source
    first = fl_index.rebuild(None)
    assert first['state'] == 'current' and first['message'] == 'FL plugin index is up to date'
    assert first['signature'] == _expected_signature(s.records, s.source)
    assert (first['plugins'], first['groups']) == (3, 2)
    assert first['group_names'] == {'Effects': ['01 Alp-bet'], 'Generators': ['01 Gam-Gam']}
    marker = json.loads((s.target / '.vext-index.json').read_text(encoding='utf-8'))
    assert marker['output'] == fl_index._digest(s.target) and marker['managed_by_vext'] is True
    assert marker == {k: v for k, v in first.items() if k not in ('state', 'message')}
    again = fl_index.rebuild(None)
    assert again == {**marker, 'state': 'current', 'message': 'FL plugin index is up to date'}
    assert s.box['calls'] == 3  # second call: only the pre-check listing, no staging
    forced = fl_index.rebuild(None, force=True)
    assert forced['signature'] == first['signature'] and forced['updated_at'] >= first['updated_at']
    assert not list(s.source.parent.glob('.vext-index-*'))


def test_wave6_rebuild_changed_output_or_scan_is_rebuilt_or_refused(index_source):
    s = index_source
    fl_index.rebuild(None)
    (s.target / 'Effects' / '01 Alp-bet' / 'Alpha.fst').write_bytes(b'tampered')
    repaired = fl_index.rebuild(None)
    assert (s.target / 'Effects' / '01 Alp-bet' / 'Alpha.fst').read_bytes() == b'AlphaAlphaAlpha'
    assert repaired['output'] == fl_index._digest(s.target)
    s.box['calls'] = 0
    s.box['mutate'] = True
    before = (s.target / '.vext-index.json').read_text(encoding='utf-8')
    with pytest.raises(ValueError, match='FL scan changed during indexing'):
        fl_index.rebuild(None, force=True)
    assert (s.target / '.vext-index.json').read_text(encoding='utf-8') == before
    assert not list(s.source.parent.glob('.vext-index-*'))


def test_wave6_rebuild_refuses_unmanaged_or_linked_target(index_source, monkeypatch):
    s = index_source
    s.target.mkdir()
    with pytest.raises(ValueError, match='not a managed index'):
        fl_index.rebuild(None)
    real = Path.is_symlink
    monkeypatch.setattr(Path, 'is_symlink', lambda self: self == s.target or real(self))
    with pytest.raises(ValueError, match='symbolic link'):
        fl_index.rebuild(None)


def test_wave6_rebuild_failed_swap_restores_previous(index_source, monkeypatch):
    s = index_source
    fl_index.rebuild(None)
    before = (s.target / '.vext-index.json').read_text(encoding='utf-8')
    real = Path.rename

    def rename(self, target):
        if Path(target) == s.target and self.name.startswith('.vext-index-') and not self.name.endswith('-previous'):
            raise OSError('swap failed')
        return real(self, target)
    monkeypatch.setattr(Path, 'rename', rename)
    with pytest.raises(OSError, match='swap failed'):
        fl_index.rebuild(None, force=True)
    assert (s.target / '.vext-index.json').read_text(encoding='utf-8') == before
    assert not list(s.source.parent.glob('.vext-index-*'))


# ---------------------------------------------------------------- waves_watch._run

class Wake:
    def __init__(self, stop, passes):
        self.stop, self.passes, self.delays = stop, passes, []

    def wait(self, delay):
        self.delays.append(delay)
        if len(self.delays) > self.passes:
            self.stop.set()

    def clear(self):
        pass


@pytest.fixture
def watch(monkeypatch):
    w = SimpleNamespace(setting='1', roots=['C:/Waves'], stored='old', running=False, results=[], signature='sig',
                        set=[], scans=0, connects=0, checking=[], errors=[], check_calls=[])
    stop = threading.Event()
    monkeypatch.setattr(waves_watch, '_stop', stop)
    monkeypatch.setattr(waves_watch, '_state', {'checking': False, 'last': None})

    @contextlib.contextmanager
    def connect(path):
        w.connects += 1
        yield 'conn'

    def get_setting(conn, key, default=None):
        return w.setting if key == waves_watch.plugin_watch.SETTING_KEY else w.stored

    def check(roots, stored):
        w.checking.append(waves_watch._state['checking'])
        w.check_calls.append((roots, stored))
        value = w.results.pop(0)
        if isinstance(value, Exception):
            raise value
        return value
    monkeypatch.setattr(waves_watch.db, 'connect', connect)
    monkeypatch.setattr(waves_watch.db, 'get_setting', get_setting)
    monkeypatch.setattr(waves_watch.db, 'scan_roots_as_objects', lambda conn: [
        SimpleNamespace(host_path=p, format='WAVES') for p in w.roots] + [SimpleNamespace(host_path='C:/VST', format='VST3')])
    monkeypatch.setattr(waves_watch.db, 'set_setting', lambda conn, key, value: w.set.append((key, value)))
    monkeypatch.setattr(waves_watch.scan_service, 'scan_running', lambda: w.running)
    monkeypatch.setattr(waves_watch, 'check', check)
    monkeypatch.setattr(waves_watch.waves, 'signature', lambda roots: w.signature)
    monkeypatch.setattr(waves_watch.plugin_watch, 'scan_now', lambda: setattr(w, 'scans', w.scans + 1))
    monkeypatch.setattr(waves_watch.log, 'exception', lambda message: w.errors.append(message))

    def run(passes):
        wake = Wake(stop, passes)
        monkeypatch.setattr(waves_watch, '_wake', wake)
        waves_watch._run()
        return wake.delays
    w.run = run
    return w


def test_wave6_waves_run_disabled_no_roots_or_scanning_keep_polling(watch):
    watch.setting = '0'
    assert watch.run(2) == [waves_watch.FIRST_CHECK_S, waves_watch.POLL_S, waves_watch.POLL_S]
    assert watch.check_calls == [] and watch.connects == 2
    waves_watch._stop.clear()  # each simulated watcher starts with a fresh stop state
    watch.setting, watch.roots = '1', []
    assert watch.run(1) == [waves_watch.FIRST_CHECK_S, waves_watch.POLL_S]
    waves_watch._stop.clear()
    watch.roots, watch.running = ['C:/Waves'], True
    assert watch.run(1) == [waves_watch.FIRST_CHECK_S, waves_watch.POLL_S]
    assert watch.check_calls == []


def test_wave6_waves_run_records_signature_and_scans_only_on_change(watch):
    watch.results = [('new-sig', True), ('newer', False)]
    assert watch.run(2) == [waves_watch.FIRST_CHECK_S, waves_watch.POLL_S, waves_watch.POLL_S]
    assert watch.check_calls == [(['C:/Waves'], 'old')] * 2
    assert watch.checking == [True, True] and waves_watch._state == {'checking': False, 'last': {'changed': False}}
    assert watch.set == [('waves_signature', 'new-sig'), ('waves_signature', 'newer')]
    assert watch.scans == 1


@pytest.mark.parametrize('signature, delay', [('', waves_watch.POLL_S), ('old', waves_watch.POLL_S),
                                              ('different', waves_watch.RETRY_S)])
def test_wave6_waves_run_failed_listing_backs_off_only_when_signature_moved(watch, signature, delay):
    watch.results = [None]
    watch.signature = signature
    assert watch.run(1) == [waves_watch.FIRST_CHECK_S, delay]
    assert watch.set == []


def test_wave6_waves_run_exception_logs_resets_checking_and_retries(watch):
    watch.results = [RuntimeError('boom'), ('s', False)]
    assert watch.run(2) == [waves_watch.FIRST_CHECK_S, waves_watch.RETRY_S, waves_watch.POLL_S]
    assert watch.errors == ['Waves plugin check failed']
    assert waves_watch._state['checking'] is False and watch.set == [('waves_signature', 's')]


def test_wave6_waves_run_stops_without_checking_after_wake(watch):
    waves_watch._stop.set()
    assert watch.run(0) == []
    waves_watch._stop.clear()
    watch.results = []
    wake = Wake(waves_watch._stop, 0)

    def wait(delay):
        wake.delays.append(delay)
        waves_watch._stop.set()   # stop requested while waiting: leave before connecting
    wake.wait = wait
    waves_watch._wake = wake
    waves_watch._run()
    assert wake.delays == [waves_watch.FIRST_CHECK_S] and watch.connects == 0
