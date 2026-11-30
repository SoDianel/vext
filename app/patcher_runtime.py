"""Block-boundary graph coordinator, independent of playback device ownership."""
from __future__ import annotations
import threading
from app.patcher_graph import GraphProcessor


class GraphRuntime:
    def __init__(self, graph, processors, publish=None, record=None):
        self._lock = threading.Lock()
        self._current = GraphProcessor(graph, processors)
        self._pending = None
        self._publish = publish
        self._record = record
        self.last_taps = (None, None)
        self.epoch = 0
        self._rate = None

    def stage(self, graph, processors):
        """Validate on the control thread; install at the next block boundary."""
        next_graph = GraphProcessor(graph, processors)
        with self._lock:
            self._pending = next_graph

    def render(self, source, rate, midi=None, transport=None):
        # The audio render thread is the only caller of render; no plugin is
        # invoked while holding the mutation lock.
        with self._lock:
            if self._pending is not None:
                new, self._pending = self._pending, None
                # Retain only matching delay paths; removed wires must not leak history.
                valid = {e['id'] for e in new.graph['edges']}
                valid.update((kind, n['id']) for n in new.graph['nodes']
                             for kind in ('bypass', 'bypass_state', 'failure'))
                if new.graph['edges'] == self._current.graph['edges']:
                    valid.update(('tap', kind) for kind in ('analyzer_a', 'analyzer_b'))
                new.delays = {k: v for k, v in self._current.delays.items() if k in valid}
                self._current = new
        if self._rate is not None and self._rate != rate:
            self._current.delays.clear()
        self._rate = rate
        sinks = self._current.render(source, rate, midi, transport)
        self.last_taps = (sinks['analyzer_a'], sinks['analyzer_b'])
        self.epoch += 1
        if self._publish:
            self._publish(sinks['analyzer_a'], sinks['analyzer_b'], rate, self.epoch)
        if self._record:
            self._record(sinks['output'], rate, self.epoch)
        return sinks['output']

    @property
    def errors(self):
        return dict(self._current.errors)

    @property
    def output_latency(self):
        return self._current.output_latency

    @property
    def analyzer_latency(self):
        return self._current.analyzer_latency
