"""Shared file-backed stereo buffers for graph workers on both 32/64-bit Windows."""
import mmap
import os

import numpy as np


class GraphBuffer:
    def __init__(self, mapping, max_frames):
        self.mapping = mapping
        self.max_frames = max_frames
        self.last_seq = 0
        self._transport = {}

    @classmethod
    def attach(cls, name, max_frames):
        if max_frames < 1 or max_frames > 262144:
            raise ValueError('invalid graph buffer size')
        with open(name, 'r+b') as handle:
            if os.fstat(handle.fileno()).st_size != max_frames * 16:
                raise ValueError('graph buffer size mismatch')
            mapping = mmap.mmap(handle.fileno(), max_frames * 16)
        return cls(mapping, max_frames)

    def render(self, player, msg):
        seq, frames, rate = int(msg['seq']), int(msg['frames']), int(msg['rate'])
        if seq <= self.last_seq or not 0 < frames <= self.max_frames or not 1000 <= rate <= 768000:
            raise ValueError('invalid graph sequence, block size or sample rate')
        events = []
        for event in msg.get('events') or []:
            offset, data = int(event['offset']), bytes(event['data'])
            if not 0 <= offset < frames or not data:
                raise ValueError('invalid MIDI event')
            events.append((offset, data))
        self.last_seq = seq
        self._set_transport(player, msg)
        source = np.ndarray((2, self.max_frames), dtype=np.float32, buffer=self.mapping, offset=0)
        target = np.ndarray((2, self.max_frames), dtype=np.float32, buffer=self.mapping, offset=self.max_frames * 8)
        output = np.asarray(player._process(source[:, :frames].copy(), rate, events), dtype=np.float32)
        if output.shape != (2, frames):
            raise ValueError(f'plugin returned {output.shape}, expected (2, {frames})')
        target[:, :frames] = output
        del source, target
        return {'seq': seq, 'latency_samples': player._plugin_delay()}

    def _set_transport(self, player, msg):
        self.apply_transport(player, msg.get('transport') or {})

    def apply_transport(self, player, transport):
        """Tempo, play state and position for the plugin. Called per block, and without a block when the
        Patcher's master tempo or play state changes (the 'graph_transport' command)."""
        setter = getattr(player.plugin, 'set_transport', None)
        if setter is not None and transport:
            # Tempo and play-state changes may require a main-thread round trip;
            # position alone can be updated inline on every audio block.
            changes = {key: transport[key] for key in ('bpm', 'playing')
                       if key in transport and transport[key] is not None
                       and self._transport.get(key) != transport[key]}
            if transport.get('position') is not None:
                changes['position'] = transport['position']
            if changes:
                setter(**changes)
                self._transport.update({key: value for key, value in changes.items() if key != 'position'})

    def close(self):
        self.mapping.close()


def state_operation(plugin, player, main_thread, command, state):
    """Only claim complete state where a host exposes a full opaque blob."""
    def operation():
        return _plugin_state_operation(plugin, command, state)
    if main_thread is None:
        raise RuntimeError('plugin state operations require a main-thread dispatcher')
    # Acquire before posting to the UI thread: audio reconfiguration may be
    # holding this lock while waiting for that same thread to run a callback.
    with player._plugin_lock:
        return main_thread.call(operation)


def _plugin_state_operation(plugin, command, state):
    method = getattr(plugin, command, None)
    if not callable(method):
        raise RuntimeError('complete plugin state capture is unavailable for this format')
    return method() if command == 'graph_get_state' else method(state)
