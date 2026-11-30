"""Stereo patch graph validation and block rendering.

This module is independent of device ownership and plugin loading. A runtime can
provide per-node processors with process(audio, events, rate) and latency_samples.
"""
from __future__ import annotations

from collections import defaultdict, deque
import copy
import math
import uuid
import numpy as np

BUILTINS = ('input', 'output', 'analyzer_a', 'analyzer_b')


def default_graph():
    return {'version': 1, 'nodes': [
        {'id': kind, 'kind': kind, 'position': {'x': x, 'y': y}}
        for kind, x, y in [('input', 0, 100), ('output', 500, 100),
                           ('analyzer_a', 500, 220), ('analyzer_b', 500, 340)]],
        'edges': [{'id': 'dry-' + kind, 'from': 'input', 'to': kind, 'type': 'audio'}
                  for kind in ('output', 'analyzer_a', 'analyzer_b')],
        'viewport': {'x': 0, 'y': 0, 'zoom': 1}}


def validate(graph):
    def finite_number(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if not isinstance(graph, dict) or graph.get('version') != 1:
        raise ValueError('Unsupported graph version')
    nodes, edges = graph.get('nodes'), graph.get('edges')
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise ValueError('Nodes and edges must be arrays')
    _validate_viewport(graph, finite_number)
    by_id = {}
    devices = set()
    for node in nodes:
        _validate_node(node, by_id, devices, finite_number)
        by_id[node['id']] = node
    for kind in BUILTINS:
        if sum(n['kind'] == kind for n in nodes) != 1:
            raise ValueError('Graph must contain exactly one ' + kind)
    pairs, edge_ids = set(), set()
    outgoing, indegree = defaultdict(list), dict.fromkeys(by_id, 0)
    for edge in edges:
        _validate_edge(edge, by_id, pairs, edge_ids, outgoing, indegree)
    return _topological_order(outgoing, indegree, len(nodes))


def _topological_order(outgoing, indegree, node_count) -> list[str]:
    queue = deque(key for key, count in indegree.items() if not count)
    order = []
    while queue:
        node = queue.popleft()
        order.append(node)
        for dst in outgoing[node]:
            indegree[dst] -= 1
            if indegree[dst] == 0:
                queue.append(dst)
    if len(order) != node_count:
        raise ValueError('Audio graph cannot contain cycles')
    return order


def _validate_viewport(graph, finite_number):
    viewport = graph.get('viewport', {})
    if not isinstance(viewport, dict) or not isinstance(viewport.get('grid', False), bool):
        raise ValueError('Invalid viewport')
    size = viewport.get('grid_size', 24)
    if not finite_number(size) or not 4 <= size <= 256:
        raise ValueError('Grid size must be between 4 and 256')
    if any(not finite_number(viewport.get(k, default)) for k, default in (('x', 0), ('y', 0), ('zoom', 1))) or viewport.get('zoom', 1) <= 0:
        raise ValueError('Viewport coordinates and zoom must be finite, with positive zoom')


def _validate_node(node, by_id, devices, finite_number):
    if not isinstance(node, dict) or not isinstance(node.get('id'), str) or not node['id']:
        raise ValueError('Each node needs a string id')
    if node['id'] in by_id:
        raise ValueError('Duplicate node id')
    kind = node.get('kind')
    if kind not in (*BUILTINS, 'plugin', 'midi', 'router'):
        raise ValueError('Unknown node kind')
    _validate_plugin_node(node, kind)
    if not isinstance(node.get('bypass', False), bool):
        raise ValueError('Bypass must be a boolean')
    position = node.get('position', {'x': 0, 'y': 0})
    if not isinstance(position, dict) or any(not finite_number(position.get(k)) for k in ('x', 'y')):
        raise ValueError('Node position must contain finite coordinates')
    if kind == 'midi':
        _validate_midi_node(node, devices)
    for gain in (node.get('gain', 1.0), node.get('input_gain', 1.0)):
        if not finite_number(gain) or gain < 0:
            raise ValueError('Gain must be a finite nonnegative number')


def _validate_plugin_node(node, kind):
    if kind == 'plugin' and (not isinstance(node.get('plugin_id'), int) or isinstance(node.get('plugin_id'), bool)):
        raise ValueError('Plugin node needs an integer plugin_id')
    if kind == 'plugin' and not isinstance(node.get('instrument', False), bool):
        raise ValueError('Instrument must be a boolean')


def _validate_midi_node(node, devices):
        device = node.get('device')
        if device:
            if not isinstance(device, str) or device.casefold() in devices:
                raise ValueError('A MIDI device can belong to only one node')
            devices.add(device.casefold())
        if isinstance(node.get('channel', 'all'), bool) or node.get('channel', 'all') not in ['all', *range(1, 17)]:
            raise ValueError('MIDI channel must be all or 1\u201316')


def _validate_edge(edge, by_id, pairs, edge_ids, outgoing, indegree):
    if not isinstance(edge, dict):
        raise ValueError('Invalid edge')
    src, dst, typ, eid = edge.get('from'), edge.get('to'), edge.get('type'), edge.get('id')
    if not isinstance(eid, str) or not eid or eid in edge_ids:
        raise ValueError('Each edge needs a unique string id')
    edge_ids.add(eid)
    if src not in by_id or dst not in by_id or src == dst:
        raise ValueError('Edge endpoints must be distinct existing nodes')
    if (src, dst, typ) in pairs:
        raise ValueError('Duplicate edge')
    pairs.add((src, dst, typ))
    a, b = by_id[src], by_id[dst]
    _validate_edge_ports(a, b, typ)
    outgoing[src].append(dst)
    indegree[dst] += 1


def _validate_edge_ports(a, b, typ):
    if typ == 'audio':
        if a['kind'] not in ('input', 'plugin', 'router') or b['kind'] not in ('output', 'analyzer_a', 'analyzer_b', 'plugin', 'router'):
            raise ValueError('Invalid audio ports')
        if b['kind'] == 'plugin' and b.get('instrument', False):
            raise ValueError('Instruments do not accept audio')
    elif typ == 'midi':
        if a['kind'] != 'midi' or b['kind'] != 'plugin' or not b.get('instrument', False):
            raise ValueError('MIDI connects a MIDI node to an instrument')
    else:
        raise ValueError('Unknown cable type')


def _try_bridge_edge(nodes, src, dst, pairs):
    if src == dst or (src, dst, 'audio') in pairs:
        return None
    src_node, dst_node = nodes.get(src), nodes.get(dst)
    if src_node is None or dst_node is None:
        return None
    try:
        _validate_edge_ports(src_node, dst_node, 'audio')
    except ValueError:
        return None
    pairs.add((src, dst, 'audio'))
    return {'id': uuid.uuid4().hex, 'from': src, 'to': dst, 'type': 'audio'}


def bridge_edges(graph, node_id):
    """Return graph with node_id removed; its audio inputs are re-wired to its audio outputs."""
    nodes = {n['id']: n for n in graph['nodes']}
    edges = graph['edges']
    keep = [e for e in edges if node_id not in (e['from'], e['to'])]
    pairs = {(e['from'], e['to'], e['type']) for e in keep}
    ins = [e for e in edges if e['to'] == node_id and e['type'] == 'audio']
    outs = [e for e in edges if e['from'] == node_id and e['type'] == 'audio']
    new = []
    for inc in ins:
        for out_edge in outs:
            bridged = _try_bridge_edge(nodes, inc['from'], out_edge['to'], pairs)
            if bridged is not None:
                new.append(bridged)
    out = dict(graph)
    out['nodes'] = [n for n in graph['nodes'] if n['id'] != node_id]
    out['edges'] = keep + new
    return out


class GraphProcessor:
    """Render each node once per block, compensating latency at sums.

    processors are supplied by the host, not created by this class. This class
    does not itself provide real-time isolation or manage hardware streams.
    """
    def __init__(self, graph, processors):
        self.graph = copy.deepcopy(graph)
        self.order = validate(self.graph)
        self.nodes = {n['id']: n for n in self.graph['nodes']}
        self.processors = processors
        self.delays = {}
        self.errors = {}
        self.output_latency = 0
        self.analyzer_latency = 0

    def _delay(self, key, audio, frames):
        if frames <= 0:
            self.delays.pop(key, None)
            return audio
        old = self.delays.get(key)
        if old is None or old.shape != (2, frames):
            old = np.zeros((2, frames), dtype=np.float32)
        joined = np.concatenate((old, audio), axis=1)
        self.delays[key] = joined[:, -frames:].copy()
        return joined[:, :audio.shape[1]]

    def _append_midi_events(self, midi_node, midi, events):
        channel = midi_node.get('channel', 'all')
        for event in midi.get(midi_node.get('device'), []):
            data = event.get('data', [])
            status = data[0] if data else None
            event_channel = ((int(status) & 15) + 1) if status is not None and 0x80 <= int(status) < 0xf0 else None
            if channel == 'all' or event_channel == channel:
                events.append(event)

    def _plugin_events(self, key, incoming, midi):
        events = []
        for edge in incoming[key]:
            if edge['type'] == 'midi':
                midi_node = self.nodes[edge['from']]
                self._append_midi_events(midi_node, midi, events)
        events.sort(key=lambda event: event.get('offset', 0))
        return events

    def _process_plugin(self, key, processor, block, events, rate, transport, source, zero, instrument, delay):
        dry = block.copy()
        try:
            if getattr(processor, 'graph_transport', False):
                block = processor.process(block, events, rate, transport=transport)
            else:
                block = processor.process(block, events, rate)
            block = np.asarray(block, dtype=np.float32)
            if block.shape != source.shape or not np.isfinite(block).all():
                raise ValueError('processor returned an invalid block')
            delay = max(0, min(int(getattr(processor, 'latency_samples', 0)), rate * 10))
        except Exception as exc:
            self.errors[key] = str(exc)
            block = zero() if instrument else self._delay(('failure', key), dry, delay)
        return block, delay

    def _bypass_state(self, key, cur_bypass):
        state = self.delays.get(('bypass_state', key))
        if state is None:
            state = {'bypass': cur_bypass, 'from_bypass': cur_bypass, 'pos': None}
            self.delays[('bypass_state', key)] = state
        elif state['bypass'] != cur_bypass:
            state = {'bypass': cur_bypass, 'from_bypass': state['bypass'], 'pos': 0}
            self.delays[('bypass_state', key)] = state
        return state

    def _crossfade_bypass(self, wet, dry_delayed, rate, state):
        xfade_len = max(1, int(round(rate * 0.008)))
        pos = state['pos']
        frames = dry_delayed.shape[1]
        n = min(frames, xfade_len - pos)
        a, b = (dry_delayed, wet) if state['from_bypass'] else (wet, dry_delayed)
        theta = (np.arange(pos, pos + n, dtype=np.float32) / xfade_len) * (np.pi * 0.5)
        out = b.copy()
        out[:, :n] = a[:, :n] * np.cos(theta) + b[:, :n] * np.sin(theta)
        state['pos'] = None if pos + n >= xfade_len else pos + n
        return out

    def _processor_delay(self, processor, rate):
        if not processor:
            return 0
        try:
            return max(0, min(int(getattr(processor, 'latency_samples', 0)), rate * 10))
        except (ValueError, TypeError, OverflowError):
            return 0

    def _render_unavailable(self, key, dry_in, block, cur_bypass, instrument, delay, zero):
        if cur_bypass:
            return (zero() if instrument else self._delay(('bypass', key), dry_in, delay)), delay
        self.errors[key] = ('Plugin processor unavailable; instrument silent'
                            if instrument else 'Plugin processor unavailable; effect bypassed')
        return (zero() if instrument else block), 0

    def _render_plugin(self, key, node, block, incoming, midi, rate, transport, source, zero):
        block *= float(node.get('input_gain', 1.0))
        dry_in = block.copy()
        processor = self.processors.get(key)
        instrument = bool(node.get('instrument'))
        delay = self._processor_delay(processor, rate)
        events = self._plugin_events(key, incoming, midi)
        cur_bypass = bool(node.get('bypass'))
        state = self._bypass_state(key, cur_bypass)
        if processor is None:
            state['pos'] = None
            return self._render_unavailable(key, dry_in, block, cur_bypass, instrument, delay, zero)
        if cur_bypass and state['pos'] is None:
            return (zero() if instrument else self._delay(('bypass', key), dry_in, delay)), delay
        wet, delay = self._process_plugin(
            key, processor, block, events, rate, transport, source, zero, instrument, delay)
        dry_delayed = zero() if instrument else self._delay(('bypass', key), dry_in, delay)
        if state['pos'] is not None:
            return self._crossfade_bypass(wet, dry_delayed, rate, state), delay
        return wet, delay

    def _collect_sinks(self, audio, latency, incoming):
        sinks = {}
        for kind in ('output', 'analyzer_a', 'analyzer_b'):
            key = next(n['id'] for n in self.nodes.values() if n['kind'] == kind)
            connected = any(e['type'] == 'audio' for e in incoming[key])
            sinks[kind] = audio[key] if connected or kind == 'output' else None
            if kind == 'output':
                self.output_latency = latency[key] if connected else 0
        analyzer_ids = {n['kind']: n['id'] for n in self.nodes.values() if n['kind'] in ('analyzer_a', 'analyzer_b')}
        connected = [kind for kind in ('analyzer_a', 'analyzer_b') if sinks[kind] is not None]
        max_tap_latency = max((latency[analyzer_ids[kind]] for kind in connected), default=0)
        self.analyzer_latency = max_tap_latency
        for kind in connected:
            sinks[kind] = self._delay(('tap', kind), sinks[kind], max_tap_latency - latency[analyzer_ids[kind]])
        return sinks

    def render(self, source, rate, midi=None, transport=None):
        source = np.asarray(source, dtype=np.float32)
        if source.ndim != 2 or source.shape[0] != 2:
            raise ValueError('Source must have shape (2, frames)')
        midi = midi or {}
        incoming = defaultdict(list)
        for edge in self.graph['edges']:
            incoming[edge['to']].append(edge)
        audio, latency = {}, {}
        self.errors = {}
        zero = lambda: np.zeros_like(source)
        for key in self.order:
            node = self.nodes[key]
            kind = node['kind']
            if kind == 'input':
                audio[key], latency[key] = source.copy(), 0
                continue
            if kind == 'midi':
                continue
            edges = [e for e in incoming[key] if e['type'] == 'audio']
            max_latency = max((latency[e['from']] for e in edges), default=0)
            block = zero()
            for edge in edges:
                block += self._delay(edge['id'], audio[edge['from']], max_latency - latency[edge['from']])
            if kind == 'plugin':
                block, delay = self._render_plugin(
                    key, node, block, incoming, midi, rate, transport, source, zero)
                max_latency += delay
            audio[key] = block * float(node.get('gain', 1.0))
            latency[key] = max_latency
        return self._collect_sinks(audio, latency, incoming)

