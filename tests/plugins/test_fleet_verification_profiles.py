"""Deployment-owned verification recipes through real intake/preparation entry points.

All stores and Git repositories are disposable; no live dispatch or inference.
"""
import argparse
import copy
import json

import pytest

from hermes_cli import kanban_db_connect as kbc
from plugins.fleet_lifecycle.controller import Halt, Plan, canonical, command, digest, setup_cli
from plugins.fleet_lifecycle import intake
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source as source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging
from tests.plugins.test_fleet_plan_preparation import configured_plan, proposal
from tests.plugins.test_fleet_verification_packet import blob_repo as blob_repo


def recipes(policy):
    policy['projects'][0]['verification_profiles'] = {'project_tests': None}


def test_named_profile_flows_from_native_task_into_exact_immutable_plan(source):
    policy, row, scope, gate = source
    recipes(policy)
    scope['verification_profile'] = 'project_tests'
    before = copy.deepcopy((policy, row, scope))
    result = intake.task_plan(policy, row, scope, gate, board='default')
    Plan.validate(result.data)
    assert result.data['verification_profile'] == 'project_tests'
    assert 'verification' not in result.data
    assert result.digest == digest(canonical(result.data))
    assert (policy, row, scope) == before
    with kbc.connect() as conn:
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()


def test_held_profile_preparation_reaches_real_git_without_admission_or_writes(held_staging):
    policy, row, scope, git, runtime, calls = held_staging
    recipes(policy)
    scope['verification_profile'] = 'project_tests'
    with kbc.connect() as conn:
        before = [tuple(x) for x in conn.execute('SELECT * FROM task_events ORDER BY id')]
    result = intake.prepare_held_scope(policy, row['id'], scope, board='default', runtime_factory=runtime)
    assert result['stage'] == 'held_scope_prepared_not_admitted'
    assert result['plan']['verification_profile'] == 'project_tests'
    assert result['execution_authorized'] is False
    with kbc.connect() as conn:
        assert [tuple(x) for x in conn.execute('SELECT * FROM task_events ORDER BY id')] == before
        assert dict(conn.execute('SELECT * FROM tasks WHERE id=?', (row['id'],)).fetchone()) == row
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()


def test_exact_preparer_preserves_named_profile_and_rejects_recipe_switch(blob_repo):
    from plugins.fleet_lifecycle.planning import prepare_plan
    git, _ = blob_repo
    base = configured_plan(git)
    data = copy.deepcopy(base.data)
    data['verification_profile'] = 'project_tests'
    template = Plan(data, digest(canonical(data)))
    scope = proposal()
    scope['verification_profile'] = 'project_tests'
    prepared = prepare_plan(template, scope, git)
    assert prepared.data['verification_profile'] == 'project_tests'
    assert not git.call('status', '--porcelain')
    scope['verification_profile'] = 'different_tests'
    with pytest.raises(Halt, match='verification_profile_changed'):
        prepare_plan(template, scope, git)


@pytest.mark.parametrize('case', ['unknown', 'task_commands', 'empty_tests', 'malformed_profile', 'bad_name'])
def test_profile_rejection_is_typed_and_precedes_native_or_source_mutation(source, case):
    policy, row, scope, gate = source
    recipes(policy)
    scope['verification_profile'] = 'project_tests'
    profiles = policy['projects'][0]['verification_profiles']
    target, key, value, reason = {
        'unknown': (scope, 'verification_profile', 'not_installed', 'unsupported_verification_profile'),
        'task_commands': (scope, 'commands', ['arbitrary shell'], 'invalid_plan'),
        'empty_tests': (scope, 'test_files', [], 'verification_tests_required'),
        'malformed_profile': (profiles, 'project_tests', {'lane': 'shell'}, 'invalid_plan'),
    }.get(case, (profiles, '../outside', None, 'invalid_plan'))
    target[key] = value
    with kbc.connect() as conn:
        before = [tuple(x) for x in conn.execute('SELECT * FROM task_events ORDER BY id')]
    with pytest.raises(Halt, match=reason):
        intake.task_plan(policy, row, scope, gate, board='default')
    with kbc.connect() as conn:
        assert [tuple(x) for x in conn.execute('SELECT * FROM task_events ORDER BY id')] == before
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()


@pytest.mark.parametrize('entry', ['validate', 'load', 'cli'])
def test_missing_test_files_in_named_plan_has_typed_rejection(tmp_path, capsys, entry):
    from types import SimpleNamespace
    from tests.plugins.test_fleet_project_verification import project_plan
    data = project_plan(tmp_path)
    data['verification_profile'] = 'project_tests'
    Plan.validate(data)  # Positive control: only removing the required field is invalid.
    del data['test_files']
    path = tmp_path / 'malformed-plan.json'
    path.write_bytes(canonical(data))
    if entry == 'validate':
        with pytest.raises(Halt, match='invalid_plan'):
            Plan.validate(data)
    elif entry == 'load':
        with pytest.raises(Halt, match='invalid_plan'):
            Plan.load(path)
    else:
        assert command(SimpleNamespace(action='hash', plan=path)) == 1
        assert capsys.readouterr().out == 'fleet_lifecycle: invalid_plan\n'


def test_legacy_plan_and_default_recipe_remain_byte_compatible(source):
    policy, row, scope, gate = source
    original = intake.task_plan(policy, row, scope, gate, board='default')
    recipes(policy)
    unchanged = intake.task_plan(policy, row, scope, gate, board='default')
    assert canonical(original.data) == canonical(unchanged.data)
    assert original.digest == unchanged.digest
    assert 'verification_profile' not in unchanged.data


def test_capability_cli_reports_allowlisted_recipes_without_runtime_or_store_mutation(source, monkeypatch, capsys):
    from hermes_constants import get_hermes_home
    from plugins.fleet_lifecycle import runtime as runtime_module
    policy, row, scope, gate = source
    recipes(policy)
    home = get_hermes_home()
    home.mkdir(exist_ok=True)
    policy_path = home / 'fleet-lifecycle-policy.json'
    policy_path.write_bytes(canonical(policy))
    policy_path.chmod(0o600)
    def forbidden(*args, **kwargs):
        raise AssertionError('capability inspection must not construct execution runtime')
    monkeypatch.setattr(runtime_module, 'Runtime', forbidden)
    parser = argparse.ArgumentParser()
    setup_cli(parser)
    args = parser.parse_args(['capabilities', '--project', 'hermes-agent', '--board', 'default'])
    with kbc.connect() as conn:
        before = [tuple(x) for x in conn.execute('SELECT * FROM task_events ORDER BY id')]
    assert command(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['stage'] == 'verification_capabilities'
    assert result['project'] == 'hermes-agent' and result['source_branch'] == 'main'
    assert result['profiles'] == [{'id': 'project_tests', 'lane': 'python_testenv', 'requires_tests': True}]
    assert result['execution_authorized'] is False
    assert policy_path.read_bytes() == canonical(policy)
    with kbc.connect() as conn:
        assert [tuple(x) for x in conn.execute('SELECT * FROM task_events ORDER BY id')] == before
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()


@pytest.mark.parametrize('kind,lane', [
    ('default', 'python_testenv'),
    ('javascript', 'fleet_project_exec'),
    ('python', 'python_project'),
])
def test_named_recipe_materializes_before_real_runtime_dispatch(source, tmp_path, monkeypatch, kind, lane):
    from plugins.fleet_lifecycle import runtime as runtime_module
    from plugins.fleet_lifecycle.project_python import PythonProjectVerifier
    from tests.plugins.test_fleet_project_verification import project_plan
    from tests.plugins.test_fleet_python_project_verification import python_plan

    policy, row, scope, gate = source
    recipe = None
    if kind != 'default':
        raw = project_plan(tmp_path) if kind == 'javascript' else python_plan(tmp_path)
        recipe = copy.deepcopy(raw['verification'])
        for key in ['candidate_paths', 'test_files', 'context']:
            scope[key] = copy.deepcopy(raw[key])
    policy['projects'][0]['verification_profiles'] = {'project_tests': recipe}
    scope['verification_profile'] = 'project_tests'
    original = copy.deepcopy((policy, row, scope))
    with kbc.connect() as conn:
        before = [tuple(x) for x in conn.execute('SELECT * FROM task_events ORDER BY id')]
    plan = intake.task_plan(policy, row, scope, gate, board='default')
    Plan.validate(plan.data)
    assert (policy, row, scope) == original
    assert plan.data['verification_profile'] == 'project_tests'
    if recipe is None:
        assert 'verification' not in plan.data  # Explicit default recipe, not a missing JS recipe.
    else:
        assert plan.data['verification'] == recipe and plan.data['verification'] is not recipe
    assert plan.digest == digest(canonical(plan.data))
    frozen = copy.deepcopy(plan.data)
    # Changing deployment policy after approval cannot silently retarget this plan.
    policy['projects'][0]['verification_profiles']['project_tests'] = None if recipe else {'lane': 'changed_after_freeze'}
    if recipe is not None:
        recipe['image'] = 'sha256:' + '9' * 64
    calls = []

    def observe(selected):
        def verify(verifier, state):
            calls.append(selected)
            return {'lane': selected, 'recipe': copy.deepcopy(verifier.runtime.p.get('verification'))}
        return verify

    # Keep the actual dispatcher and all verifier constructors. Substitute only
    # execution methods; no container/model/project test is actually launched.
    for cls, selected in [(runtime_module.DockerVerifier, 'python_testenv'),
                          (runtime_module.ProjectExecVerifier, 'fleet_project_exec'),
                          (PythonProjectVerifier, 'python_project')]:
        monkeypatch.setattr(cls, 'verify', observe(selected))
    runtime = runtime_module.Runtime.__new__(runtime_module.Runtime)
    runtime.p = plan.data

    def assert_selected_route():
        result = runtime.action('verify', {}, None)
        assert result['lane'] == lane, 'wrong verification lane'
        assert result['recipe'] == frozen.get('verification')

    assert_selected_route()
    assert calls == [lane]
    if kind != 'default':
        # Test-only in-memory violation of the claimed dispatch boundary. The
        # original lane assertion must detect exactly the wrong-default route.
        with monkeypatch.context() as patch:
            patch.setattr(runtime_module.Runtime, 'action',
                          lambda runtime, phase, state, native: runtime_module.DockerVerifier(runtime).verify(state))
            with pytest.raises(AssertionError, match='wrong verification lane'):
                assert_selected_route()
        assert_selected_route()
    assert plan.data == frozen
    with kbc.connect() as conn:
        assert [tuple(x) for x in conn.execute('SELECT * FROM task_events ORDER BY id')] == before
        assert dict(conn.execute('SELECT * FROM tasks WHERE id=?', (row['id'],)).fetchone()) == row
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()
