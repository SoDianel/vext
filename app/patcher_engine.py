"""A single Player clock for the active patch graph.

Plugin DSP is delegated to isolated graph worker proxies. The coordinator owns
no plugin DLL and opens a playback device only on an explicit transport start.
"""
import itertools
import threading
import time
import numpy as np
from app import analysis_tap, host_worker, plugin_host
from app.hosting import tempo_hint
from app.patcher_runtime import GraphRuntime

_ids = itertools.count(1_000_000_000)


class _Adapter:
    is_instrument = True
    accepts_midi = False
    latency_samples = 0

    def __init__(self, engine, graph, tempo_bpm=tempo_hint.DEFAULT_BPM):
        self.engine = engine
        self.graph_taps = (None, None)
        self.runtime = GraphRuntime(graph, {})
        self._position = 0.0
        self.bpm = tempo_bpm  # the Patcher's master tempo, for every graph instance

    def set_tempo(self, bpm):
        self.bpm = bpm

    def set_transport(self, position=None, **_kwargs):
        if position is not None:
            self._position = max(0.0, float(position))

    def _page_plays(self) -> bool:
        """A browser source plays when its page does (the single-plugin path does the same: browser_transport)."""
        if getattr(self.engine, 'source', None) != 'browser':
            return True
        from app import browser_audio
        return browser_audio.active_playing() is not False

    def playing_now(self) -> bool:
        return not self.engine.player._paused and self._page_plays()

    def __call__(self, data, rate, reset=False, midi=()):
        with self.engine.render_lock:
            playing = self.playing_now()
            transport = {'playing': playing, 'position': self._position, 'bpm': self.bpm}
            output = self.runtime.render(data, rate, self.engine.drain_midi(rate, data.shape[1]), transport)
            self.latency_samples = self.runtime.output_latency
            if playing:
                self._position += data.shape[1] / rate
        # Read immediately on the same render thread; the Player copies this
        # into its queue so later render-ahead cannot replace a queued block.
        self.graph_taps = self.runtime.last_taps
        return output

    def graph_consume(self, taps, output, rate, at):
        self.engine.consume(taps, output, rate, at)

    def graph_consume_monitor(self, taps, output, rate):
        self.engine.consume(taps, output, rate, None, monitor=True)

    @property
    def graph_flush_frames(self):
        return max(0, self.runtime.analyzer_latency - self.runtime.output_latency)

    def graph_consume_tail(self, taps, rate):
        from app import patcher_taps
        patcher_taps.write_analyzers(taps, rate, self.engine.source)

    def graph_event(self, event, fields):
        if event == 'error':
            self.engine.errors['playback'] = fields.get('message', 'Playback failed')
            from app import browser_audio
            browser_audio._router.notify()
        elif event == 'record':
            from app import playground_audio
            playground_audio.on_record(fields)
        elif event == 'file_ended':
            self.engine.source = None
            self.engine.broadcast_transport(playing=False)
            if fields.get('finished') and self.engine.settings:
                threading.Thread(target=self.engine._start_monitor, daemon=True).start()


class Engine:
    _REOPEN_COOLDOWN_S = 3.0

    def __init__(self, graph, settings=None, tempo_bpm=tempo_hint.DEFAULT_BPM):
        self.lock = threading.RLock()
        self.render_lock = threading.RLock()
        self.proxies = {}
        self.instances = {}
        self.loading = {}
        self.errors = {}
        self.settings = settings
        self.closed = False
        self.source = None
        self.adapter = _Adapter(self, graph, tempo_bpm)
        self.live = host_worker._LiveInput()
        self.player = host_worker.Player(self.adapter, self.live)
        host_worker._editor.ready.set()
        self._midi_lock = threading.Lock()
        self._events = []
        self._block_pitchbend = bool(plugin_host._midi_settings().get('block_pitchbend'))
        self._midi = None
        self.midi_status = {'open': [], 'failed': []}
        self._midi_checked = 0.0
        self._graph = None
        self._crash_cooldown = {}
        self._record_frame = 0
        self._record_report_at = 0.0
        self.output_peak = 0.0
        self.update(graph)

    def _midi_changed(self, graph):
        if self._graph is None:
            return False
        old_midi = [(e['from'], e['to']) for e in self._graph['edges'] if e['type'] == 'midi']
        new_midi = [(e['from'], e['to']) for e in graph['edges'] if e['type'] == 'midi']
        old_devices = [(n['id'], n.get('device'), n.get('channel')) for n in self._graph['nodes'] if n['kind'] == 'midi']
        new_devices = [(n['id'], n.get('device'), n.get('channel')) for n in graph['nodes'] if n['kind'] == 'midi']
        return old_midi != new_midi or old_devices != new_devices

    def update(self, graph):
        with self.lock:
            if self.closed:
                return
            from app.patcher_graph import GraphProcessor
            GraphProcessor(graph, dict(self.proxies))
            self._assign_midi(graph, panic_always=self._midi_changed(graph))
            wanted = {n['id']: n for n in graph['nodes'] if n['kind'] == 'plugin'}
            previous = {n['id']: n for n in (self._graph or {}).get('nodes', []) if n['kind'] == 'plugin'}
            def changed(key):
                old, new = previous.get(key, {}), wanted.get(key, {})
                return any(old.get(field) != new.get(field) for field in ('identity', 'instrument'))
            self._remove_proxies(wanted, changed)
            # Proxies are retained over layout/control changes to preserve state.
            self._cancel_loading(wanted, changed)
            self._start_instances(wanted)
            self._graph = graph
            self.adapter.runtime.stage(graph, dict(self.proxies))

    def _remove_proxies(self, wanted, changed):
        closing = []
        for key in list(self.proxies):
            # A worker can crash independently of any graph edit (mid-playback,
            # for instance); without this check the dead proxy sits here forever
            # and every future render keeps failing against it.
            removed = key not in wanted
            edited = False if removed else changed(key)
            unhealthy = not removed and not edited and not self.proxies[key].healthy()
            if removed or edited or unhealthy:
                with self.render_lock:
                    closing.append(self.proxies.pop(key))
                self.instances.pop(key, None)
                self.errors.pop(key, None)
                if unhealthy:
                    self._crash_cooldown[key] = time.monotonic()
                else:
                    self._crash_cooldown.pop(key, None)
        for proxy in closing:
            proxy.close()
        return bool(closing)

    def _cancel_loading(self, wanted, changed):
        for key in list(self.loading):
            if key not in wanted or changed(key):
                self.loading.pop(key).close()
                self.instances.pop(key, None)
                self.errors.pop(key, None)

    def _start_instances(self, wanted):
        for key, node in wanted.items():
            if key in self.proxies or key in self.loading or not node.get('identity') or node.get('status') in ('missing', 'unavailable'):
                continue
            # Only a respawn after this same identity just crashed is throttled;
            # an ordinary new node or edited node opens immediately.
            if time.monotonic() - self._crash_cooldown.get(key, 0.0) < self._REOPEN_COOLDOWN_S:
                continue
            identity = node['identity']
            iid = next(_ids)
            try:
                proxy = plugin_host.open_graph_instance(iid, identity['path'], identity['format'], identity.get('name'),
                                                        max_frames=65536)
                proxy.graph_transport = True
                self.loading[key], self.instances[key] = proxy, iid
                self.errors.pop(key, None)
                self._crash_cooldown.pop(key, None)
                threading.Thread(target=self._prepare, args=(key, proxy), daemon=True).start()
            except Exception as exc:
                self.errors[key] = str(exc)

    def _prepare(self, key, proxy):
        try:
            proxy.prepare()
            with self.lock:
                if self.loading.get(key) is not proxy:
                    proxy.close()
                    return
                node = next((n for n in self._graph['nodes'] if n['id'] == key), None)
                if node and bool(proxy.snapshot().get('is_instrument')) != bool(node.get('instrument')):
                    raise RuntimeError('Plugin instrument type does not match its catalog classification')
                self.proxies[key] = proxy
                del self.loading[key]
                with self.render_lock:
                    self._send_transport([(key, proxy)], self._transport_now())
                self.adapter.runtime.stage(self._graph, dict(self.proxies))
                if self.settings and not self.required_loading() and self.source is None and any(
                        n.get('instrument') and n['id'] in self.proxies for n in self._graph['nodes']):
                    threading.Thread(target=self._start_monitor, daemon=True).start()
        except Exception as exc:
            with self.lock:
                if self.loading.get(key) is proxy:
                    self.loading.pop(key, None)
                    self.errors[key] = str(exc)
            proxy.close()

    def _assign_midi(self, graph, force=False, panic_always=False):
        nodes = [n for n in graph['nodes'] if n['kind'] == 'midi' and n.get('device')]
        if not nodes and self._midi is None:
            if panic_always:
                self._panic()
            return
        if self._midi is None:
            from app.hosting.midi import MidiInputs
            self._midi = MidiInputs(self._on_midi)
        # Reopen only when assignments change; the MIDI host uses stable IDs.
        wanted = sorted(n['device'] for n in nodes)
        if force or wanted != sorted(self._midi.open_ids):
            self._panic()
            plugin_host._release_midi()
            self.midi_status = self._midi.open(wanted, plugin_host._midi_settings().get('reserved', []))
        elif panic_always:
            self._panic()

    def set_block_pitchbend(self, enabled):
        # Queue centered bends for every assigned device/channel when enabling, so
        # every connected instrument releases a bend already held at the switch.
        with self._midi_lock:
            enabled = bool(enabled)
            if enabled and not self._block_pitchbend:
                self._events = [event for event in self._events if not event[1] or (event[1][0] & 0xf0) != 0xe0]
                now = time.perf_counter()
                devices = {n.get('device') for n in (self._graph or {}).get('nodes', []) if n.get('kind') == 'midi' and n.get('device')}
                self._events.extend((device, bytes((0xe0 | ch, 0, 64)), now) for device in devices for ch in range(16))
            self._block_pitchbend = enabled

    def _on_midi(self, data, when, device):
        with self._midi_lock:
            if data and self._block_pitchbend and (data[0] & 0xf0) == 0xe0:
                return
            self._events.append((device, bytes(data), when))
            self._events = self._events[-8192:]

    def reset_instances(self):
        """Force fresh plugin instances to open at their defaults, even when node IDs are unchanged."""
        with self.lock:
            with self.render_lock:
                proxies = list(self.proxies.values()) + list(self.loading.values())
                self.proxies.clear()
                self.loading.clear()
                self.instances.clear()
                self.errors.clear()
            for proxy in proxies:
                proxy.close()

    def drain_midi(self, rate, frames):
        now = time.perf_counter()
        with self._midi_lock:
            events, self._events = self._events, []
        grouped = {}
        for device, data, when in events:
            offset = max(0, min(frames - 1, round((when - now) * rate + frames)))
            grouped.setdefault(device, []).append({'offset': offset, 'data': list(data)})
        return grouped

    def _panic(self):
        # Deliver releases before rewiring or stopping, while old destinations
        # still exist. Each proxy serializes this against its own render call.
        events = [{'offset': 0, 'data': [0xB0 | channel, control, 0]}
                  for channel in range(16) for control in (64, 120, 123)]
        rate = int((getattr(self.player, 'stream_info', None) or {}).get('rate') or 48000)
        with self.render_lock:
            for node in (self._graph or {}).get('nodes', []):
                proxy = self.proxies.get(node['id'])
                if node.get('instrument') and proxy:
                    try:
                        proxy.process(np.zeros((2, 64), dtype=np.float32), events, rate)
                    except Exception as exc:
                        self.errors[node['id']] = str(exc)
        with self._midi_lock:
            self._events.clear()

    def consume(self, taps, output, rate, at, monitor=False):
        from app import patcher_taps
        # A block reached the playback path successfully. Clear only prior
        # device/monitor failures; plugin-node failures remain independent.
        self.errors.pop('playback', None)
        self.errors.pop('monitor', None)
        self.output_peak = float(np.max(np.abs(output))) if output.size else 0.0
        patcher_taps.write(taps, output, rate, self.source)
        rec = self.player.recorder
        if rec.want and not monitor and not self.player._paused:
            from app import playground_audio
            opened = rec.ensure(rate)
            if opened:
                playground_audio.on_record(opened)
            position = int(round(at * rate)) if at is not None else self._record_frame
            rec.write(position, output)
            self._record_frame = position + output.shape[1]
            if time.monotonic() - self._record_report_at >= .25:
                dirty = rec.take_dirty()
                if dirty:
                    playground_audio.on_record({'dirty': dirty})
                self._record_report_at = time.monotonic()

    def record_off(self):
        self.player.record_off()

    def _start_monitor(self):
        with self.lock:
            if self.closed or self.source is not None or self.player._mode or self.required_loading():
                return
            if not any(n.get('instrument') and n['id'] in self.proxies for n in self._graph['nodes']):
                return
            try:
                self.player.instrument(self.settings())
            except Exception as exc:
                self.errors['monitor'] = str(exc)

    def reconfigure_audio(self):
        """The audio settings changed (driver, device, sample rate, block size...): whatever
        plays in the Patcher now restarts with them, the way the Playground's own plugin and
        signal paths already do. A no-op while nothing plays (reconfigure() only acts on the
        Player's current mode)."""
        if not self.settings:
            return
        with self.lock:
            try:
                self.player.reconfigure(self.settings())
            except Exception as exc:
                self.errors['playback'] = str(exc)

    def required_loading(self):
        """Only pending plugin loads on paths to a sink delay activation."""
        needed = {n['id'] for n in self._graph['nodes'] if n['kind'] in ('output', 'analyzer_a', 'analyzer_b')}
        while True:
            prior = set(needed)
            needed.update(e['from'] for e in self._graph['edges'] if e['type'] == 'audio' and e['to'] in needed)
            if needed == prior:
                break
        return bool(needed.intersection(self.loading))

    def _playing(self) -> bool:
        return bool(self.player._mode) and self.adapter.playing_now()

    def _transport_now(self, playing=None):
        return {'bpm': self.adapter.bpm, 'playing': self._playing() if playing is None else bool(playing)}

    def _send_transport(self, pairs, transport):
        """Sends tempo and play state to graph workers now. A failed send is not an error of the node: the
        worker keeps its last values, so the next block sends the change again."""
        for _key, proxy in pairs:
            if callable(getattr(proxy, 'set_transport', None)):
                try:
                    proxy.set_transport(dict(transport))
                except Exception:  # noqa: BLE001, S110 - the next block retries; a dead worker is reported by healthy()
                    pass

    def broadcast_transport(self, playing=None):
        """The master tempo and play state to every graph instance, even while nothing renders (a stop, a
        tempo change while stopped, the end of a file)."""
        with self.render_lock:
            self._send_transport(list(self.proxies.items()), self._transport_now(playing))

    def set_tempo(self, bpm):
        """The Patcher's master tempo: applied to every instance now and to any instance started later."""
        with self.render_lock:
            self.adapter.set_tempo(bpm)
        self.broadcast_transport()

    def stop(self, restart=False):
        with self.lock:
            self._panic()
            self.player.stop()
            self.source = None
            self.broadcast_transport(playing=False)
            from app import patcher_taps
            patcher_taps.idle()
            self.output_peak = 0.0
            if restart and self.settings and any(n.get('instrument') and n['id'] in self.proxies
                                                  for n in self._graph['nodes']):
                threading.Thread(target=self._start_monitor, daemon=True).start()

    def close(self):
        with self.lock:
            self.closed = True
            self.stop()
            if self._midi:
                self._midi.shutdown()
            self.player.midi.shutdown()
            self.live.close()
            with self.render_lock:
                proxies = list(self.proxies.values()) + list(self.loading.values())
                self.proxies.clear()
                self.loading.clear()
                self.instances.clear()
            for proxy in proxies:
                proxy.close()
            deadline = time.monotonic() + 3.0
            for proxy in proxies:
                wait_closed = getattr(proxy, 'wait_closed', None)
                if callable(wait_closed):
                    wait_closed(max(0.0, deadline - time.monotonic()))

    def _reconcile_workers(self):
        with self.lock:
            if self.closed or self._graph is None:
                return
            wanted = {n['id']: n for n in self._graph['nodes'] if n['kind'] == 'plugin'}
            removed = self._remove_proxies(wanted, lambda _key: False)
            self._start_instances(wanted)
            if removed:
                self.adapter.runtime.stage(self._graph, dict(self.proxies))

    def status(self):
        # Reconcile crashed workers once their cooldown passes without re-running
        # full graph validation/staging on every poll when nothing changed.
        self._reconcile_workers()
        if self._midi and time.monotonic() - self._midi_checked >= 2:
            from app.hosting.midi import list_inputs
            try:
                available = {d['id'] for d in list_inputs()}
                assigned = [n['device'] for n in self._graph['nodes'] if n['kind'] == 'midi' and n.get('device')]
                self.midi_status['missing'] = [device for device in assigned if device not in available]
            except Exception as exc:
                self.midi_status['error'] = str(exc)
            self._midi_checked = time.monotonic()
        with self.player._lock:
            return {'playing': bool(self.player._mode), 'paused': self.player._paused,
                    'source': self.source, 'position_s': self.player.position,
                    'instrument_monitor': self.player._mode == 'instrument',
                    'recording': bool(self.player.recorder.want),
                    'processing_available': True, 'error': self.errors.get('playback'),
                    'output_peak': self.output_peak, 'output_clipping': self.output_peak >= 1.0,
                    'node_errors': {**self.errors, **self.adapter.runtime.errors}, 'midi': self.midi_status}

