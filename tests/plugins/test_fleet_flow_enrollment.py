"""Durable normal-flow enrollment, not admission/execution/release acceptance."""
import argparse
import copy
import importlib.util
import json
from pathlib import Path
import sqlite3

import pytest

from hermes_cli import kanban_db_connect as kbc
from plugins.fleet_lifecycle.controller import Halt, setup_cli
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging


def flow_module():
    name = 'plugins.fleet_lifecycle.flow'
    assert importlib.util.find_spec(name) is not None, 'no durable installed normal-flow enrollment owner'
    from plugins.fleet_lifecycle import flow
    assert callable(getattr(flow, 'start_flow', None)), 'no executable flow enrollment entry point'
    return flow


def snapshot():
    with kbc.connect() as conn:
        return {table: [tuple(row) for row in conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
                for table in ['tasks', 'task_runs', 'task_events']}


def test_flow_enrollment_persists_exact_held_scope_without_native_or_source_effects(held_staging):
    policy, row, proposal, git, runtime, calls = held_staging
    before = snapshot()
    result = flow_module().start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    assert result['stage'] == 'scope_review' and result['execution_authorized'] is False
    assert result['task_id'] == row['id'] and result['board'] == 'default'
    assert len(result['flow_key']) == 64
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    with sqlite3.connect((root / 'ledger.sqlite3').as_uri() + '?mode=ro', uri=True) as conn:
        records = conn.execute('SELECT hash,state FROM plans').fetchall()
    assert len(records) == 1 and records[0][0] == result['flow_key']
    state = json.loads(records[0][1])
    assert state['stage'] == 'scope_review' and state['intent'] is None
    assert state['proposal'] == proposal and state['held_scope']['plan_hash'] == result['held_plan_hash']
    assert state['attempts'] == [] and state['owned'] == []
    assert snapshot() == before and not Path(row['workspace_path']).exists()
    assert git.call('status', '--porcelain=v1') == b''
    assert 'principal' in calls and 'installation_identity' in calls
    again = flow_module().start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    assert again == result and snapshot() == before


@pytest.mark.parametrize('case', ['claimed', 'scope_override', 'traversal', 'wrong_board'])
def test_flow_enrollment_rejects_before_private_state_or_native_effects(held_staging, case):
    policy, row, proposal, git, runtime, calls = held_staging
    board = 'default'
    if case == 'claimed':
        with kbc.connect() as conn:
            conn.execute('UPDATE tasks SET claim_lock=? WHERE id=?', ('foreign', row['id']))
            conn.commit()
    elif case == 'scope_override': proposal['commands'] = ['unapproved']
    elif case == 'traversal': proposal['candidate_paths'][0] = '../outside.py'
    else: board = 'unregistered-board'
    before = snapshot()
    with pytest.raises(Halt):
        flow_module().start_flow(policy, row['id'], proposal, board=board, runtime_factory=runtime)
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    assert not root.exists() and snapshot() == before
    assert not Path(row['workspace_path']).exists()


def test_repeated_enrollment_cannot_replace_approved_flow_input(held_staging):
    policy, row, proposal, git, runtime, calls = held_staging
    module = flow_module()
    result = module.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    before = snapshot()
    changed = copy.deepcopy(policy)
    changed['installation']['commit']['message'] = 'Different immutable flow input'
    with pytest.raises(Halt, match='flow_identity_changed'):
        module.start_flow(changed, row['id'], proposal, board='default', runtime_factory=runtime)
    assert module.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime) == result
    assert snapshot() == before


def test_flow_enrollment_has_native_cli_without_execution_or_approval_switches(tmp_path):
    parser = argparse.ArgumentParser()
    setup_cli(parser)
    assert parser.parse_args(['hash', '--plan', str(tmp_path / 'absent.json')]).action == 'hash'
    try:
        args = parser.parse_args(['start-flow', '--board', 'default', '--task', 't_12345678',
                                  '--proposal', str(tmp_path / 'scope.json')])
    except SystemExit:
        pytest.fail('missing installed flow-enrollment caller')
    assert args.action == 'start-flow'
    assert not any(hasattr(args, key) for key in ['execute', 'approve', 'ready', 'admit'])
