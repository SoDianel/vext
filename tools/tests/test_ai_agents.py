"""Characterize schema and free-text parsing without invoking an AI CLI."""
import os
from pathlib import Path
import sys
import tempfile
import io
from types import SimpleNamespace

os.environ['VEXT_ROOT'] = tempfile.mkdtemp(prefix='vext-agent-parsing-')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest
from app import ai_agents as ai


@pytest.mark.parametrize('text, expected', [
    (None, None), ('[]', None), ('{"a": 1}', {'a': 1}),
    ('```oops```\n```JSON\n{"a": 2}\n```', {'a': 2}),
    ('log {broken {"a": {"nested": 1}} end {"last": 2}', {'last': 2}),
    ('prefix {"a": {"nested": 1}} trailing', {'a': {'nested': 1}}),
    ('```json\n[]\n```\nno objects', None),
])
def test_extract_json_precedence_and_recovery(text, expected):
    assert ai.extract_json(text) == expected


def test_conform_recursive_defaults_errors_and_unknown_keys():
    schema = {'type': 'object', 'additionalProperties': False,
              'required': ['nullable', 'tags', 'title'], 'properties': {
                  'nullable': {'type': ['string', 'null']},
                  'tags': {'type': 'array', 'items': {'type': 'string'}},
                  'title': {'type': 'string'},
                  'rows': {'type': 'array', 'items': {'type': 'object', 'properties': {
                      'n': {'type': 'integer'}, 'status': {'type': 'string', 'enum': ['ok']}}}}}}
    fixed, problems = ai.conform({'extra': 9, 'rows': [{'n': True, 'status': 'OK', 'keep': 1}]}, schema)
    assert fixed == {'nullable': None, 'tags': [], 'rows': [{'n': True, 'status': 'ok', 'keep': 1}]}
    assert problems == ['answer.title is missing', 'answer.rows[0].n should be integer, got bool']
    assert ai.conform('one', schema['properties']['tags']) == (['one'], [])
    assert ai.conform(None, {'type': ['null', 'string']}) == (None, [])
    assert ai.conform(3, {'type': 'string'}) == (3, ['answer should be string, got int'])
    assert ai.conform('bad', {'enum': ['ok']}) == ('bad', ['answer must be one of "ok", got "bad"'])


@pytest.mark.parametrize('mode', ['ok', 'watch', 'timeout', 'cancelled_during_wait'])
def test_run_cancellable_drains_streams_and_unregisters_on_all_exits(monkeypatch, mode):
    scope = ai.CancelScope()
    token = ai._scope_var.set(scope)
    class Input(io.StringIO):
        def close(self): self.saved = self.getvalue(); super().close()
    class Process:
        def __init__(self):
            self.stdin, self.stdout, self.stderr = Input(), io.StringIO('output'), io.StringIO('warning\nquota\n')
            self.returncode, self.waits = 7, 0
        def wait(self, timeout):
            self.waits += 1
            assert self in scope.procs
            if mode == 'timeout': raise ai.subprocess.TimeoutExpired('fake', timeout)
            if mode == 'cancelled_during_wait': scope.cancelled = True
    proc, kills, watches = Process(), [], []
    monkeypatch.setattr(ai.subprocess, 'Popen', lambda *a, **kw: proc)
    monkeypatch.setattr(ai, '_kill_tree', lambda value: kills.append(value))
    def watch(line):
        watches.append(line)
        return 'quota exhausted' if mode == 'watch' else None
    try:
        if mode == 'timeout':
            with pytest.raises(ai.subprocess.TimeoutExpired): ai._run_cancellable(['fake'], 'prompt', timeout=1, watch=watch)
            assert proc.waits == 2 and kills == [proc]
        elif mode == 'watch':
            with pytest.raises(ai.ResearchError, match='quota exhausted'): ai._run_cancellable(['fake'], 'prompt', watch=watch)
            assert watches == ['warning\n'] and kills == [proc]
        elif mode == 'cancelled_during_wait':
            with pytest.raises(ai.ResearchCancelled): ai._run_cancellable(['fake'], 'prompt', watch=watch)
        else:
            result = ai._run_cancellable(['fake'], 'prompt', watch=watch)
            assert (result.returncode, result.stdout, result.stderr) == (7, 'output', 'warning\nquota\n')
        assert proc.stdin.saved == 'prompt' and not scope.procs
    finally:
        ai._scope_var.reset(token)


def test_run_cancellable_pre_cancel_does_not_spawn(monkeypatch):
    scope = ai.CancelScope(); scope.cancelled = True
    token = ai._scope_var.set(scope)
    monkeypatch.setattr(ai.subprocess, 'Popen', lambda *a, **kw: pytest.fail('must not spawn'))
    try:
        with pytest.raises(ai.ResearchCancelled): ai._run_cancellable(['fake'], None)
    finally:
        ai._scope_var.reset(token)
