"""Single-use source authorization against real disposable native gates.

No real Slack decision, worker, source edit, context publication or provider call.
"""
import importlib.util

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_human_gate import request_gate, decide_gate
from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Halt, canonical, digest
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_scope_review import read_state
from tests.plugins.test_fleet_flow_execution_preparation import base_held, held, declared_execution, native_snapshot


def authority():
    name = 'plugins.fleet_lifecycle.source_authority'
    assert importlib.util.find_spec(name) is not None, 'missing durable native source execution reservation'
    from plugins.fleet_lifecycle import source_authority
    return source_authority


def reviewed(prepared, monkeypatch):
    policy, row, proposal, runtime, *rest = prepared
    start, plan, runtime = declared_execution(prepared, monkeypatch)
    flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    class Reviewer:
        def __init__(self, rt): pass
        def review(self, envelope, state):
            return {**envelope['binding'], 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}
    flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime, reviewer_factory=Reviewer)
    return policy, plan, read_state(policy, start['flow_key'])


def make_gate(plan, state, *, actor=None, platform='slack', approve=True):
    proof = authority().execution_proof(plan, state)
    with kbc.connect() as conn:
        gate = kb.create_task(conn, title='Disposable source execution decision', assignee='director', initial_status='blocked')
        event, _ = request_gate(conn, gate, stage='push', sha=plan.data['source_sha'], tests=proof,
                                reviewer_verdict='APPROVE', requested_by='director')
        if approve:
            decide_gate(conn, gate, stage='push', decision='approve', sha=plan.data['source_sha'],
                        actor=actor or plan.data['gate']['actor'], platform=platform)
    return gate, event


def consumed(task_id):
    with kbc.connect() as conn:
        return [dict(r) for r in conn.execute('SELECT * FROM task_events WHERE task_id=? AND kind=? ORDER BY id',
                                             (task_id, 'fleet_source_execution_consumed'))]


def test_source_reservation_commits_and_reads_back_before_local_effects_and_refuses_replay(prepared, monkeypatch):
    policy, plan, state = reviewed(prepared, monkeypatch)
    module = authority()
    gate, event = make_gate(plan, state)
    before = native_snapshot(plan.data['task_id'])
    calls = []
    def local_effects():
        rows = consumed(plan.data['task_id'])
        assert len(rows) == 1, 'local source effects preceded durable native consumption'
        calls.append(rows[0]['id'])
    result = module.reserve_source_execution(plan, state, gate, event, local_effects)
    assert result['request_event_id'] == event and result['consumption_event'] == calls[0]
    assert result['plan_hash'] == plan.digest and result['package_hash'] == state['execution_package_hash']
    with pytest.raises(Halt, match='source_execution_already_consumed'):
        module.reserve_source_execution(plan, state, gate, event, local_effects)
    after = native_snapshot(plan.data['task_id'])
    assert before['task'] == after['task'] and before['runs'] == after['runs'] == []
    assert after['events'][:len(before['events'])] == before['events']
    assert len(consumed(plan.data['task_id'])) == 1 and len(calls) == 1


@pytest.mark.parametrize('case', ['unapproved', 'foreign_actor', 'wrong_platform', 'wrong_request'])
def test_source_reservation_rejects_unapproved_or_foreign_gate_without_effects(prepared, monkeypatch, case):
    policy, plan, state = reviewed(prepared, monkeypatch)
    module = authority()
    gate, event = make_gate(plan, state, approve=case != 'unapproved',
                            actor='UNOTOWNER' if case == 'foreign_actor' else None,
                            platform='cli' if case == 'wrong_platform' else 'slack')
    if case == 'wrong_request': event += 1
    before = native_snapshot(plan.data['task_id'])
    calls = []
    with pytest.raises(Halt, match='source_execution_not_approved'):
        module.reserve_source_execution(plan, state, gate, event, lambda: calls.append('forbidden'))
    assert calls == [] and consumed(plan.data['task_id']) == []
    assert native_snapshot(plan.data['task_id']) == before


def test_local_effect_failure_does_not_erase_or_replay_consumed_source_authority(prepared, monkeypatch):
    policy, plan, state = reviewed(prepared, monkeypatch)
    module = authority()
    gate, event = make_gate(plan, state)
    calls = []
    def fail_after_consumption():
        calls.append('once')
        raise OSError('fixture lost reply after consumption')
    with pytest.raises(Halt, match='source_execution_effects_failed'):
        module.reserve_source_execution(plan, state, gate, event, fail_after_consumption)
    with pytest.raises(Halt, match='source_execution_already_consumed'):
        module.reserve_source_execution(plan, state, gate, event, fail_after_consumption)
    assert calls == ['once'] and len(consumed(plan.data['task_id'])) == 1
    after = native_snapshot(plan.data['task_id'])
    assert after['task']['status'] == 'blocked' and after['runs'] == []
