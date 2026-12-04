"""Every scope-review boundary retains evidence without replay or private logs."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Halt, canonical, digest
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held, held, declared_execution, native_snapshot
from tests.plugins.test_fleet_flow_scope_review import read_state
from tests.plugins.test_fleet_flow_staging import eligible
from tests.plugins.test_fleet_execution_review_failure import (
    VisibleProviderFailure, UnrenderableFailure, state_path, last_event,
)


def phase_attempt(prepared, monkeypatch, phase):
    policy, row, proposal, runtime, *_ = prepared
    if phase == 'execution_scope_review':
        start, _plan, runtime = declared_execution(prepared, monkeypatch)
        flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    elif phase == 'admission_scope_review':
        start = eligible(prepared, monkeypatch)
        flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    else:
        start = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    return policy, row, runtime, start


@pytest.mark.parametrize('phase', ['held_scope_review', 'admission_scope_review', 'execution_scope_review'])
@pytest.mark.parametrize('unavailable', [False, True])
def test_scope_failure_is_recorded_once_without_private_log_or_new_authority(
        prepared, monkeypatch, caplog, phase, unavailable):
    from plugins.fleet_lifecycle import review_failure
    policy, row, runtime, start = phase_attempt(prepared, monkeypatch, phase)
    before = native_snapshot(row['id'])
    calls = []
    class FailedReviewer:
        def __init__(self, runtime): pass
        def review(self, envelope, state):
            calls.append(envelope['binding']['phase'])
            raise VisibleProviderFailure()
    if unavailable:
        def deny(*args): raise OSError('SYNTHETIC_PRIVATE_SINK_MARKER')
        monkeypatch.setattr(review_failure, 'record_review_failure', deny)
    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime,
                         reviewer_factory=FailedReviewer)
    assert out['stage'] == 'halted' and not out['execution_authorized']
    state = read_state(policy, start['flow_key'])
    assert state['intent'] is None and state['attempts'][-1] == phase
    assert native_snapshot(row['id']) == before
    assert calls == [phase]
    if unavailable:
        assert state['review_failure_evidence'] == {
            'status': 'unavailable', 'phase': phase, 'failure_type': 'OSError'}
    else:
        path = state_path(policy, start['flow_key'])
        assert path.exists(), 'spent review lost its original failure evidence'
        assert len(path.read_text().splitlines()) == 1
        record = last_event(path)
        assert record['phase'] == phase
        assert record['failure'] == {'type': 'VisibleProviderFailure', 'reason': 'cli_exit_failure'}
        assert record['raw_disclosed'] is False
    assert 'fleet-claude-cli: cli_exit_failure' not in caplog.text, 'raw exception traceback leaked'
    assert 'SYNTHETIC_PRIVATE_SINK_MARKER' not in caplog.text
    assert flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime,
                          reviewer_factory=FailedReviewer) == out
    assert calls == [phase] and read_state(policy, start['flow_key']) == state


@pytest.mark.parametrize('failure', ['nonzero', 'parse', 'transport', 'resolve'])
def test_parent_review_keeps_private_failure_receipt_even_without_helper_frame(
        embedded_native_helper, monkeypatch, failure):
    from plugins.fleet_lifecycle import reviewer, runtime as runtime_module
    helper = embedded_native_helper
    p = helper.plan
    root = Path(p['state_root']); root.mkdir(mode=0o700, parents=True)
    argv = ['fixture-never-launch', '-I', '-c',
            "import runpy;runpy.run_module('hermes_cli.main',run_name='__main__',alter_sys=True)"]
    p['native']['runtime_command_sha256'] = digest(canonical(argv))
    owned, calls = [], []
    raw = b'SYNTHETIC_PRIVATE_FRAME_MARKER'
    def run(command, **kwargs):
        calls.append(command)
        if command[0] == p['native']['launcher_entry']:
            if failure == 'resolve': raise OSError('SYNTHETIC_PRIVATE_ERROR_MARKER')
            return SimpleNamespace(returncode=0, stdout=canonical(argv), stderr=b'')
        if command[0] == 'fixture-systemctl':
            return SimpleNamespace(returncode=0, stdout=b'LoadState=not-found\nActiveState=inactive\n', stderr=b'')
        assert command[0] == 'fixture-systemd'
        if failure == 'transport': raise OSError('SYNTHETIC_PRIVATE_ERROR_MARKER')
        return SimpleNamespace(returncode=1 if failure == 'nonzero' else 0, stdout=raw,
                               stderr=b'SYNTHETIC_PRIVATE_STDERR_MARKER')
    monkeypatch.setattr(runtime_module, 'run', run)
    rt = SimpleNamespace(p=p, plan=SimpleNamespace(digest='a'*64), env={},
                         systemd_run='fixture-systemd', systemctl='fixture-systemctl',
                         own=lambda state, resource: owned.append(resource),
                         release=lambda state, resource: owned.remove(resource))
    with pytest.raises((Halt, OSError)):
        reviewer.Reviewer(rt).review(helper.envelope, {})
    dirs = list(root.glob('review-*')); assert len(dirs) == 1
    attempt = json.loads((dirs[0] / 'attempt.json').read_bytes())
    record = json.loads((dirs[0] / 'failure.json').read_bytes())
    assert attempt['phase'] == helper.envelope['binding']['phase']
    assert record['request_hash'] == attempt['request_hash']
    assert record['failure']['type'] in {'Halt', 'OSError'}
    assert 'SYNTHETIC_PRIVATE' not in canonical(record).decode()
    assert not owned
    if failure in {'nonzero', 'parse'}:
        path = dirs[0] / 'helper-response.bin'
        assert path.read_bytes() == raw and path.stat().st_mode & 0o777 == 0o600
    assert not any(b'SYNTHETIC_PRIVATE_STDERR_MARKER' in x.read_bytes() for x in dirs[0].iterdir())

from tests.plugins.test_fleet_lifecycle_controller import (
    recording_native_facade as recording_native_facade,
    embedded_native_helper as embedded_native_helper,
)
