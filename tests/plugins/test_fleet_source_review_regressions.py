"""Reproduce concrete source-execution review findings at owning seams."""
import copy
from types import SimpleNamespace

import pytest

from plugins.fleet_lifecycle.controller import Halt
from tests.plugins.test_fleet_source_stream_audit import fixture, audit
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held, declared_execution, native_snapshot
from tests.plugins.test_fleet_source_session import held
from tests.plugins.test_fleet_source_execution_authority import reviewed
from tests.plugins.test_fleet_flow_source_execution import tick


def test_actual_scope_completion_supplies_native_pid_fingerprint(monkeypatch):
    from plugins.fleet_lifecycle import source_observation as observation
    from hermes_cli import kanban_db_dispatch as dispatch
    plan = SimpleNamespace(data={'task_id': 't_fixture'})
    owned = {'run_id': 7, 'pid': 7777, 'worker_started_at': 123.5,
             'scope': 'hermes-worker-kanban-t_fixture-run-7.scope'}
    calls, fingerprints = [], []
    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout='LoadState=not-found\nActiveState=inactive\nControlGroup=\n')
    monkeypatch.setattr(observation, 'subprocess', SimpleNamespace(run=run))
    def worker_alive(pid, started_at):
        fingerprints.append((pid, started_at))
        return False
    monkeypatch.setattr(dispatch, '_worker_alive', worker_alive)
    assert observation.scope_finished(plan, owned) is True
    assert fingerprints == [(7777, 123.5)]
    assert calls[0][3] == owned['scope']


@pytest.mark.parametrize('command', ['grep --file=/etc/passwd src/editor.py', 'rg -f/etc/passwd src/editor.py'])
def test_source_audit_rejects_attached_external_pattern_file_flags(command):
    plan, package, events = fixture()
    events[3:3] = [
        {'type': 'tool_use', 'name': 'terminal', 'input': {'command': command}},
        {'type': 'tool_result', 'name': 'terminal', 'is_error': False, 'output': 'fixture'},
    ]
    with pytest.raises(Halt, match='source_external_or_mutating_flag'):
        audit(events, plan, package)


def test_source_audit_requires_explicit_reviewer_even_when_profile_is_default():
    plan, package, events = fixture()
    del events[5]['input']['reviewer']
    with pytest.raises(Halt, match='source_handoff_order'):
        audit(events, plan, package)


def test_public_flow_classifies_malformed_execution_decision_as_invalid_not_rejected(prepared, monkeypatch):
    policy, plan, state = reviewed(prepared, monkeypatch)
    assert tick(policy, plan, prepared[3])['stage'] == 'awaiting_execution'
    from plugins.fleet_lifecycle import flow_source
    original = flow_source.read_gate
    def malformed(plan, state):
        result = copy.deepcopy(original(plan, state))
        result['decision'] = {'actor': plan.data['gate']['actor'], 'decision': 'unexpected',
                              'platform': 'slack', 'request_event_id': state['execution_gate']['request_event_id'],
                              'sha': plan.data['source_sha'], 'stage': 'push'}
        return result
    monkeypatch.setattr(flow_source, 'read_gate', malformed)
    before = native_snapshot(plan.data['task_id'])
    out = tick(policy, plan, prepared[3])
    assert out['stage'] == 'halted' and out['reason'] == 'flow_approval_invalid'
    assert native_snapshot(plan.data['task_id']) == before
