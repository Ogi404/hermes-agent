"""The fresh operational scope is independently reviewed before execution gates."""
import copy

import pytest

from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import canonical, digest
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_scope_review import read_state
from tests.plugins.test_fleet_flow_execution_preparation import (
    base_held, held, declared_execution, native_snapshot,
)


def test_execution_review_is_bound_to_actual_package_and_never_launches(prepared, monkeypatch):
    policy, row, proposal, runtime, *rest = prepared
    start, plan, runtime = declared_execution(prepared, monkeypatch)
    flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    ready = read_state(policy, start['flow_key'])
    before = native_snapshot(row['id'])
    envelopes = []
    class OperationalReviewer:
        def __init__(self, rt): pass
        def review(self, envelope, state):
            envelopes.append(copy.deepcopy(envelope))
            from plugins.fleet_lifecycle.reviewer import review_instruction
            assert 'complete operational source package' in review_instruction(envelope)
            assert envelope['binding']['phase'] == 'execution_scope_review'
            assert envelope['binding']['manifest_hash'] == plan.digest
            assert envelope['binding']['diff_hash'] == ready['execution_package_hash']
            assert envelope['candidate']['execution_package'] == ready['execution_package']
            assert envelope['candidate']['plan'] == plan.data
            assert state['attempts'] == ['held_scope_review', 'admission_scope_review', 'execution_scope_review']
            return {**envelope['binding'], 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}
    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime,
                         reviewer_factory=OperationalReviewer)
    assert out['stage'] == 'prepare_execution_gate' and out['execution_authorized'] is False
    assert len(envelopes) == 1 and native_snapshot(row['id']) == before
    state = read_state(policy, start['flow_key'])
    assert state['execution_review']['verdict'] == 'APPROVE' and state['intent'] is None


def test_recurring_caller_advances_declared_execution_preparation_and_review(prepared, monkeypatch):
    policy, row, proposal, runtime, *rest = prepared
    start, plan, runtime = declared_execution(prepared, monkeypatch)
    before = native_snapshot(row['id'])
    actual_tick = flow.tick_flow
    class ApprovingReviewer:
        def __init__(self, rt): pass
        def review(self, envelope, state):
            return {**envelope['binding'], 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}
    def controlled_tick(policy, task_id, *, board):
        return actual_tick(policy, task_id, board=board, runtime_factory=runtime,
                           reviewer_factory=ApprovingReviewer)
    monkeypatch.setattr(flow, 'tick_flow', controlled_tick)
    from plugins.fleet_lifecycle.flow_worker import worker_pass
    first = worker_pass(policy, max_steps=1)
    assert first['steps'] == 1 and first['flows'][0]['stage'] == 'execution_scope_review'
    second = worker_pass(policy, max_steps=1)
    assert second['steps'] == 1 and second['flows'][0]['stage'] == 'prepare_execution_gate'
    third = worker_pass(policy, max_steps=1)
    assert third['steps'] == 1 and third['flows'][0]['stage'] == 'awaiting_execution'
    after = native_snapshot(row['id'])
    assert after['task'] == before['task'] and after['runs'] == before['runs'] == []
    assert after['events'][:len(before['events'])] == before['events']


def test_execution_review_rejection_stops_without_replay_or_native_effects(prepared, monkeypatch):
    policy, row, proposal, runtime, *rest = prepared
    start, plan, runtime = declared_execution(prepared, monkeypatch)
    flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    before = native_snapshot(row['id'])
    calls = []
    class RejectingReviewer:
        def __init__(self, rt): pass
        def review(self, envelope, state):
            calls.append(envelope['binding']['phase'])
            return {**envelope['binding'], 'verdict': 'CHANGESREQUESTED', 'findings': ['Operational source scope rejected by fixture'],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}
    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime,
                         reviewer_factory=RejectingReviewer)
    assert out['stage'] == 'halted' and out['reason'] == 'review_rejected'
    assert flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime,
                          reviewer_factory=RejectingReviewer) == out
    assert calls == ['execution_scope_review'] and native_snapshot(row['id']) == before
