"""Retained history and unrelated holds cannot exhaust the shared worker scan."""
import copy
from pathlib import Path

import pytest

from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Ledger, canonical, digest
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_task_intake import source as source
from tests.plugins.test_fleet_task_staging import staging as staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging
from tests.plugins.test_fleet_flow_enrollment import snapshot


@pytest.mark.parametrize('kind', ['terminal', 'invalid', 'capability_gap', 'active'])
def test_history_over_32_keeps_real_healthy_flow_running_without_rewriting_history(held_staging, monkeypatch, kind):
    from plugins.fleet_lifecycle.flow_worker import worker_pass
    policy, row, proposal, git, runtime, calls = held_staging
    start = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    history = {}
    with Ledger(root) as ledger:
        template = ledger.load(start['flow_key'])
        for index in range(40):
            task = 't_' + format(index + 4096, '08x')
            assert task != row['id']
            key = flow.flow_identity(policy, 'default', task)
            state = copy.deepcopy(template)
            state.update(task_id=task, flow_key=key, created_at='2030-01-01T00:00:00+00:00')
            state['held_scope']['plan']['task_id'] = task
            state['held_scope']['plan_hash'] = digest(canonical(state['held_scope']['plan']))
            state['binding']['held_plan_hash'] = state['held_scope']['plan_hash']
            edits = {
                'terminal': lambda: state.update(stage=['halted', 'delivered', 'delivery_attention_required', 'production_attention_required'][index % 4]),
                'invalid': lambda: state['binding'].update(policy_sha256='0' * 64),
                'capability_gap': lambda: state.update(stage='prepare_execution'),
                'active': lambda: state.update(stage='scope_review'),
            }
            edits[kind]()
            ledger.save(key, state)
            history[key] = state
    before = snapshot()
    original = flow.tick_flow
    seen = []
    class Reviewer:
        def __init__(self, rt): pass
        def review(self, envelope, state):
            seen.append(envelope['binding']['phase'])
            return {**envelope['binding'], 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}
    def actual_tick(policy, task_id, *, board):
        assert task_id == row['id'], 'retained/held/unselected history reached task effects'
        return original(policy, task_id, board=board, runtime_factory=runtime, reviewer_factory=Reviewer)
    monkeypatch.setattr(flow, 'tick_flow', actual_tick)
    output = worker_pass(policy, max_steps=1)
    assert output['steps'] == 1 and seen == ['held_scope_review']
    assert any(item.get('flow_key') == start['flow_key'] and item.get('stage') == 'prepare_eligibility' for item in output['flows'])
    assert len(output['flows']) <= 64, 'scan diagnostics must stay bounded'
    with Ledger(root) as ledger:
        assert all(ledger.load(key) == expected for key, expected in history.items())
    assert snapshot() == before and not Path(row['workspace_path']).exists()


def test_bounded_window_rotates_through_more_than_32_live_enrollments(held_staging, monkeypatch):
    from plugins.fleet_lifecycle.flow_worker import enrolled, worker_pass
    policy, row, proposal, git, runtime, calls = held_staging
    start = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    tasks = {row['id']}
    with Ledger(root) as ledger:
        template = ledger.load(start['flow_key'])
        for index in range(40):
            task = 't_' + format(index + 8192, '08x')
            assert task not in tasks
            tasks.add(task)
            key = flow.flow_identity(policy, 'default', task)
            other = copy.deepcopy(template)
            other.update(task_id=task, flow_key=key)
            other['held_scope']['plan']['task_id'] = task
            other['held_scope']['plan_hash'] = digest(canonical(other['held_scope']['plan']))
            other['binding']['held_plan_hash'] = other['held_scope']['plan_hash']
            ledger.save(key, other)
    before = snapshot()
    seen = []
    def no_effect_tick(policy, task_id, *, board):
        seen.append(task_id)
        return {'stage': 'scope_review', 'task_id': task_id}
    monkeypatch.setattr(flow, 'tick_flow', no_effect_tick)
    for _ in tasks:
        assert len(enrolled(policy)[1]) <= 32
        assert worker_pass(policy, max_steps=1)['steps'] == 1
    assert len(seen) == len(tasks) and set(seen) == tasks
    assert snapshot() == before
