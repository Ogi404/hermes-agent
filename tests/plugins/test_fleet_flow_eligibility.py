"""Flow-owned eligibility carrier/request, real native storage, fake scope inference."""
import copy
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_human_gate import latest_gate, request_gate
from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Halt, canonical, digest
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_preparation import held as held
from tests.plugins.test_fleet_flow_scope_review import read_state


def reviewed(held):
    policy, row, proposal, git, runtime, calls = held
    start = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    class ScopeReviewer:
        def __init__(self, rt): pass
        def review(self, envelope, state):
            return {**envelope['binding'], 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}
    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime, reviewer_factory=ScopeReviewer)
    assert out['stage'] == 'prepare_eligibility'
    return start


def test_flow_creates_real_eligibility_request_after_scope_review_once(held):
    policy, row, proposal, git, runtime, calls = held
    start = reviewed(held)
    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    assert out['stage'] == 'awaiting_eligibility' and out['execution_authorized'] is False
    state = read_state(policy, start['flow_key'])
    gate_id = state['eligibility']['gate_task_id']
    with kbc.connect() as conn:
        gate = latest_gate(conn, gate_id, 'push')
        assert gate['request']['tests'] == state['eligibility']['proof']
        assert gate['request']['sha'] == policy['installation']['source_sha']
        assert gate['request']['reviewer_verdict'] == 'APPROVE'
        assert gate['decision'] is None and gate['request_event_id'] == state['eligibility_request_event']
        assert dict(conn.execute('SELECT * FROM tasks WHERE id=?', (row['id'],)).fetchone()) == row
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()
        events = [tuple(x) for x in conn.execute('SELECT * FROM task_events ORDER BY id')]
    assert not Path(row['workspace_path']).exists()
    assert flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime) == out
    with kbc.connect() as conn:
        assert [tuple(x) for x in conn.execute('SELECT * FROM task_events ORDER BY id')] == events


def test_replaced_gate_request_cannot_be_adopted_by_waiting_flow(held):
    policy, row, proposal, git, runtime, calls = held
    start = reviewed(held)
    flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    state = read_state(policy, start['flow_key'])
    gate_id = state['eligibility']['gate_task_id']
    with kbc.connect() as conn:
        request_gate(conn, gate_id, stage='push', sha=policy['installation']['source_sha'],
                     tests=state['eligibility']['proof'], reviewer_verdict='APPROVE', requested_by='other-controller')
    with pytest.raises(Halt, match='flow_gate_changed'):
        flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    assert read_state(policy, start['flow_key'])['stage'] == 'awaiting_eligibility'


def test_unreviewed_scope_state_cannot_request_eligibility_gate(held):
    import sqlite3
    policy, row, proposal, git, runtime, calls = held
    start = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    state = read_state(policy, start['flow_key'])
    state['stage'] = 'prepare_eligibility'
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    with sqlite3.connect(root / 'ledger.sqlite3') as conn:
        conn.execute('UPDATE plans SET state=? WHERE hash=?', (canonical(state).decode(), start['flow_key']))
    with kbc.connect() as conn:
        before = [tuple(x) for x in conn.execute('SELECT * FROM tasks ORDER BY id')]
    with pytest.raises(Halt, match='flow_scope_not_reviewed'):
        flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    with kbc.connect() as conn:
        assert [tuple(x) for x in conn.execute('SELECT * FROM tasks ORDER BY id')] == before
