"""Authenticated gate-to-readiness continuation through real eligibility code."""
import copy
from pathlib import Path

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_human_gate import decide_gate
from plugins.fleet_lifecycle import flow, eligibility
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_preparation import held
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_scope_review import read_state
from tests.plugins.test_fleet_flow_eligibility import reviewed


def waiting(prepared):
    policy, row, proposal, runtime, result, detail, operations, read, update, normalize = prepared
    # The fixture already prepared the same stable eligibility carrier.
    class View:
        pass
    git = View()
    start = reviewed((policy, row, proposal, git, runtime, []))
    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    assert out['stage'] == 'awaiting_eligibility'
    return start


def test_exact_slack_decision_resumes_real_eligibility_publication_once(prepared, monkeypatch):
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
    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    assert out['stage'] == 'fresh_staging' and out['execution_authorized'] is False
    state = read_state(policy, start['flow_key'])
    assert state['eligibility_outcome']['stage'] == 'eligible_native_still_blocked'
    assert state['intent'] is None
    assert sum(op[0] == 'update' for op in operations) == 1
    with kbc.connect() as conn:
        after = dict(conn.execute('SELECT * FROM tasks WHERE id=?', (row['id'],)).fetchone())
        assert after['status'] == 'blocked' and after['body'] != row['body']
        assert all(value == after[key] for key, value in row.items() if key != 'body')
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()
    assert not Path(row['workspace_path']).exists()


def test_uncertain_eligibility_write_is_not_replayed_after_flow_restart(prepared, monkeypatch):
    policy, row, proposal, runtime, result, detail, operations, read, update, normalize = prepared
    start = waiting(prepared)
    original = eligibility.publish_eligibility
    def uncertain(uuid):
        update(uuid)
        raise OSError('fixture response lost after readiness update')
    def substituted_transport(policy, task_id, *, board, runtime_factory=None):
        return original(policy, task_id, board=board, runtime_factory=runtime_factory,
                        read_issue=read, update_issue=uncertain, normalize_source=normalize)
    monkeypatch.setattr(eligibility, 'publish_eligibility', substituted_transport)
    with kbc.connect() as conn:
        decide_gate(conn, result['gate_task_id'], stage='push', decision='approve', sha=result['source_sha'],
                    actor=policy['approval']['actor'], platform='slack')
    from plugins.fleet_lifecycle.controller import Halt
    with pytest.raises(Halt, match='eligibility_publication_stopped'):
        flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    assert sum(op[0] == 'update' for op in operations) == 1
    assert read_state(policy, start['flow_key'])['intent'] == 'publish_eligibility'
    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    assert out['stage'] == 'halted' and out['reason'] == 'flow_ambiguous_action'
    assert sum(op[0] == 'update' for op in operations) == 1
    with kbc.connect() as conn:
        assert dict(conn.execute('SELECT * FROM tasks WHERE id=?', (row['id'],)).fetchone()) == row
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()


@pytest.mark.parametrize('case', ['wrong_actor', 'wrong_platform', 'hold', 'reject'])
def test_gate_decisions_without_exact_authority_never_publish_readiness(prepared, monkeypatch, case):
    policy, row, proposal, runtime, result, detail, operations, read, update, normalize = prepared
    _start = waiting(prepared)
    def forbidden(*args, **kwargs): raise AssertionError('unauthorized decision attempted a remote write')
    monkeypatch.setattr(eligibility, 'publish_eligibility', forbidden)
    with kbc.connect() as conn:
        decide_gate(conn, result['gate_task_id'], stage='push', decision=case if case in {'hold','reject'} else 'approve',
                    sha=result['source_sha'], actor='UOTHER' if case == 'wrong_actor' else policy['approval']['actor'],
                    platform='cli' if case == 'wrong_platform' else 'slack')
    if case in {'wrong_actor', 'wrong_platform'}:
        from plugins.fleet_lifecycle.controller import Halt
        with pytest.raises(Halt, match='flow_approval_invalid'):
            flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    else:
        out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
        assert out['stage'] == ('awaiting_eligibility' if case == 'hold' else 'halted')
    assert not operations
    with kbc.connect() as conn:
        assert dict(conn.execute('SELECT * FROM tasks WHERE id=?', (row['id'],)).fetchone()) == row
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()
