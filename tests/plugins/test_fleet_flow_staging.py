"""Fresh strict staging after readiness through the same durable flow owner."""
from pathlib import Path
import copy

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_human_gate import decide_gate
from plugins.fleet_lifecycle import flow, eligibility
from plugins.fleet_lifecycle.controller import Halt, Plan
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_preparation import held
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_scope_review import read_state
from tests.plugins.test_fleet_flow_approval_resume import waiting


def eligible(prepared, monkeypatch):
    policy, row, proposal, runtime, result, detail, operations, read, update, normalize = prepared
    start = waiting(prepared)
    original = eligibility.publish_eligibility
    def substituted_transport(policy, task_id, *, board, runtime_factory=None):
        return original(policy, task_id, board=board, runtime_factory=runtime_factory,
                        read_issue=read, update_issue=update, normalize_source=normalize)
    monkeypatch.setattr(eligibility, 'publish_eligibility', substituted_transport)
    with kbc.connect() as conn:
        decide_gate(conn, result['gate_task_id'], stage='push', decision='approve', sha=result['source_sha'],
                    actor=policy['approval']['actor'], platform='slack')
    assert flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)['stage'] == 'fresh_staging'
    return start


def test_flow_stages_fresh_contract_preserving_reviewed_scope_and_zero_runs(prepared, monkeypatch):
    policy, row, proposal, runtime, result, detail, operations, read, update, normalize = prepared
    start = eligible(prepared, monkeypatch)
    before = read_state(policy, start['flow_key'])
    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    assert out['stage'] == 'admission_scope_review' and out['execution_authorized'] is False
    state = read_state(policy, start['flow_key'])
    staged = Plan.load(state['staging']['plan_path'])
    assert staged.digest == state['staging']['plan_hash']
    assert staged.data['contract_hash'] != before['held_scope']['plan']['contract_hash']
    ignore = {'contract_hash', 'gate'}
    assert {k:v for k,v in staged.data.items() if k not in ignore} == {
        k:v for k,v in before['held_scope']['plan'].items() if k not in ignore}
    assert state['intent'] is None and state['attempts'] == ['held_scope_review']
    assert Path(row['workspace_path']).is_dir()
    with kbc.connect() as conn:
        actual = dict(conn.execute('SELECT * FROM tasks WHERE id=?', (row['id'],)).fetchone())
        assert actual['status'] == 'blocked' and actual['workflow_template_id'] is None
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()
    assert sum(op[0] == 'update' for op in operations) == 1


def test_postapproval_native_drift_stops_before_worktree_creation(prepared, monkeypatch):
    policy, row, proposal, runtime, result, detail, operations, read, update, normalize = prepared
    start = eligible(prepared, monkeypatch)
    with kbc.connect() as conn:
        conn.execute('UPDATE tasks SET title=? WHERE id=?', ('unreviewed title', row['id']));conn.commit()
    with pytest.raises(Halt, match='flow_identity_changed'):
        flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    assert not Path(row['workspace_path']).exists()
    assert read_state(policy, start['flow_key'])['intent'] is None
