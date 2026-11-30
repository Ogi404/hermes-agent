"""Fresh staged-plan review and separate admission authority; no execution."""
from pathlib import Path
import copy

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_human_gate import latest_gate
from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Plan, canonical, digest
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_preparation import held
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_scope_review import read_state
from tests.plugins.test_fleet_flow_staging import eligible


def test_staged_plan_gets_distinct_review_and_exact_native_admission_request(prepared, monkeypatch):
    policy, row, proposal, runtime, result, detail, operations, read, update, normalize = prepared
    start = eligible(prepared, monkeypatch)
    flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    staged_state = read_state(policy, start['flow_key'])
    reviews = []
    class AdmissionReviewer:
        def __init__(self, rt): pass
        def review(self, envelope, state):
            reviews.append(copy.deepcopy(envelope))
            assert state['attempts'] == ['held_scope_review', 'admission_scope_review']
            assert envelope['binding']['manifest_hash'] == staged_state['staging']['plan_hash']
            assert envelope['candidate']['plan'] == staged_state['staged_plan']
            return {**envelope['binding'], 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}
    reviewed = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime,
                              reviewer_factory=AdmissionReviewer)
    assert reviewed['stage'] == 'request_admission' and len(reviews) == 1
    requested = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    assert requested['stage'] == 'awaiting_admission' and requested['execution_authorized'] is False
    state = read_state(policy, start['flow_key'])
    plan = Plan.load(state['staging']['plan_path'])
    from plugins.fleet_lifecycle.controller import Native
    with kbc.connect() as conn:
        gate = latest_gate(conn, plan.data['gate']['task_id'], 'push')
        assert gate['request']['tests'] == Native.approval_tests(plan)
        assert gate['request']['sha'] == plan.data['source_sha'] and gate['decision'] is None
        assert state['admission_request_event'] == gate['request_event_id']
        actual = dict(conn.execute('SELECT * FROM tasks WHERE id=?', (row['id'],)).fetchone())
        assert actual['workflow_template_id'] is None and actual['status'] == 'blocked'
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()
    assert Path(row['workspace_path']).is_dir()
    assert flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime) == requested
