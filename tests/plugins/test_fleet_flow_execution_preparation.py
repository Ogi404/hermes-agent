"""Declared source execution is prepared from real, unspent native admission."""
from pathlib import Path
import copy
import json

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_human_gate import decide_gate
from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Halt, Ledger, canonical, digest
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_preparation import held as _fleet_fixture_export_base_held
base_held = _fleet_fixture_export_base_held
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_scope_review import read_state
from tests.plugins.test_fleet_flow_admission import admission_wait


@pytest.fixture
def held(base_held):
    policy, row, proposal, git, runtime, calls = base_held
    project = policy['projects'][0]
    # The deployment owner declares capability before scope is ever frozen.
    source_path = proposal['context'][0]['path']
    identity = git.base_blob(project['base'], source_path)
    assert identity is not None
    project['source_execution'] = {'schema': 1, 'turns': 16, 'seconds': 900,
                                   'total_seconds': 5400,
                                   'identity': [{'path': source_path, 'sha256': digest(identity)}]}
    return base_held


def declared_execution(prepared, monkeypatch):
    policy, row, proposal, runtime, result, detail, operations, read, update, normalize = prepared
    start, plan, runtime = admission_wait(prepared, monkeypatch)
    with kbc.connect() as conn:
        decide_gate(conn, plan.data['gate']['task_id'], stage='push', decision='approve',
                    sha=plan.data['source_sha'], actor=policy['approval']['actor'], platform='slack')
    assert flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)['stage'] == 'prepare_execution'
    return start, plan, runtime


def native_snapshot(task_id):
    with kbc.connect() as conn:
        return {'task': dict(conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()),
                'runs': [dict(row) for row in conn.execute('SELECT * FROM task_runs')],
                'events': [dict(row) for row in conn.execute('SELECT * FROM task_events ORDER BY id')]}


def test_flow_builds_generic_hash_bound_worker_context_without_claim_or_source_write(prepared, monkeypatch):
    policy, row, proposal, runtime, *rest = prepared
    start, plan, runtime = declared_execution(prepared, monkeypatch)
    before = native_snapshot(row['id'])
    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    assert out['stage'] == 'execution_scope_review', 'admitted ordinary task has no execution preparation consumer'
    state = read_state(policy, start['flow_key'])
    package = state['execution_package']
    assert package['plan_hash'] == plan.digest and package['admission'] == state['admission']
    assert package['recipe'] == policy['projects'][0]['source_execution']
    assert package['context_sha256'] == digest(package['context'].encode())
    assert package['source_plan_comment'].startswith('SOURCE_PLAN_V1\n')
    comment = json.loads(package['source_plan_comment'].split('\n', 1)[1])
    assert comment['task_id'] == row['id'] and comment['admitted_plan_sha256'] == plan.digest
    assert comment['files'] == plan.data['candidate_paths'] and comment['changes'] == plan.data['changes']
    assert plan.digest in package['context'] and canonical(plan.data).decode() in package['context']
    assert package['identity'][0]['path'] in package['context']
    assert 'receipt before the first edit' in package['context']
    assert 'EVERY declared change entry' in package['context']
    assert native_snapshot(row['id']) == before
    assert state['intent'] is None and out['execution_authorized'] is False
    # Preparation is restart-safe but must not spend another review or launch.
    assert state['attempts'] == ['held_scope_review', 'admission_scope_review']


def test_changed_static_identity_refuses_before_preparation_or_native_mutation(prepared, monkeypatch):
    policy, row, proposal, runtime, *rest = prepared
    start, plan, runtime = declared_execution(prepared, monkeypatch)
    _root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    before = native_snapshot(row['id'])
    # Inject only at package assembly: this identity file is also a declared
    # change in the small real-Git fixture, so corrupting every earlier Git read
    # would exercise the independent preimage guard instead of this boundary.
    from plugins.fleet_lifecycle.runtime import Git
    from plugins.fleet_lifecycle import flow_execution
    original = Git.base_blob
    original_build = flow_execution.build_package
    identity_path = policy['projects'][0]['source_execution']['identity'][0]['path']
    def changed(self, base, path):
        return b'foreign identity' if path == identity_path else original(self, base, path)
    def assemble(*args):
        with monkeypatch.context() as scoped:
            scoped.setattr(Git, 'base_blob', changed)
            return original_build(*args)
    monkeypatch.setattr(flow_execution, 'build_package', assemble)
    with pytest.raises(Halt, match='flow_source_identity_changed'):
        flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    assert native_snapshot(row['id']) == before
    state = read_state(policy, start['flow_key'])
    assert state['stage'] == 'prepare_execution' and state['intent'] is None
    assert 'execution_package' not in state
