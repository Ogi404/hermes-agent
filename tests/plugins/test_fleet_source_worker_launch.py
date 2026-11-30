"""Bounded native source-worker argv and scope builders, without dispatch.

These tests exercise command ownership/bounds only, not execution authority or
real source-worker startup. Child execution belongs to the later supervisor.
"""
import importlib.util
from types import SimpleNamespace

import pytest

from plugins.fleet_lifecycle.controller import Halt


def launcher():
    name = 'plugins.fleet_lifecycle.source_worker'
    assert importlib.util.find_spec(name) is not None, 'missing reusable bounded native source launcher'
    from plugins.fleet_lifecycle import source_worker
    return source_worker


def inputs():
    plan = SimpleNamespace(data={
        'task_id': 't_12345678', 'workspace': '/fixture/source',
        'profiles': {'builder': {'name': 'builder', 'home': '/fixture/builder'}},
        'native': {'launcher_entry': '/fixture/managed-hermes'},
        'resources': {'memory_mb': 2048, 'pids': 128, 'cpus': 1},
    })
    package = {
        'recipe': {'schema': 1, 'turns': 16, 'seconds': 900, 'total_seconds': 5400,
                   'identity': [{'path': 'README.md', 'sha256': 'a' * 64}]},
        'context_skill_name': 'fleet-implementation-1234567890abcdef',
        'worker': {'model': 'gpt-6.1-sol', 'provider': 'openai-codex', 'reasoning': 'medium'},
    }
    task = SimpleNamespace(id='t_12345678', assignee='builder', current_run_id=17, claim_lock='fixture-owned')
    prefix = ['/fixture/python', '-m', 'hermes_cli.main']
    argv = prefix + ['-p', 'builder', '--cli', '--accept-hooks', 'chat', '-q', 'work kanban task t_12345678']
    return plan, package, task, prefix, argv


def test_source_launcher_binds_managed_entry_profile_context_and_finite_model_budget():
    plan, package, task, prefix, argv = inputs()
    result = launcher().bounded_worker_argv(argv, prefix, task, plan, package)
    assert result[0] == plan.data['native']['launcher_entry']
    assert result[result.index('-p') + 1] == 'builder'
    assert result[result.index('--max-turns') + 1] == '16'
    assert result[result.index('--run-budget') + 1] == '900'
    assert result[result.index('--provider') + 1] == 'openai-codex'
    assert result[result.index('-m') + 1] == 'gpt-6.1-sol'
    assert result[result.index('--reasoning') + 1] == 'medium'
    assert '--oneshot' in result and result[result.index('--format') + 1] == 'stream-json'
    assert package['context_skill_name'] in result and 'fleet-build' in result


@pytest.mark.parametrize('case', ['foreign_task', 'unclaimed', 'conflicting_model'])
def test_source_launcher_refuses_unowned_or_overridden_native_invocations(case):
    plan, package, task, prefix, argv = inputs()
    if case == 'foreign_task': task.id = 't_87654321'
    elif case == 'unclaimed': task.claim_lock = None
    else: argv[3:3] = ['--model', 'not-approved']
    with pytest.raises(Halt, match='source_launch_invalid'):
        launcher().bounded_worker_argv(argv, prefix, task, plan, package)


def test_source_scope_requires_the_exact_claimed_native_unit_and_resource_bounds():
    plan, package, task, prefix, argv = inputs()
    command = ['managed-command']
    original = ['systemd-run', '--user', '--scope', '--unit',
                'hermes-worker-kanban-t_12345678-run-17', '--', *command]
    module = launcher()
    result = module.bounded_scope_argv(original, command, task, plan, package)
    boundary = result.index('--')
    assert result[boundary + 1:] == command
    for value in ['RuntimeMaxSec=900', 'MemoryMax=2048M', 'TasksMax=128', 'CPUQuota=100%']:
        assert value in result[:boundary]
    original[original.index('--unit') + 1] = 'foreign-scope'
    with pytest.raises(Halt, match='source_launch_invalid'):
        module.bounded_scope_argv(original, command, task, plan, package)



@pytest.mark.parametrize('worker_seconds,total_seconds', [(60,180),(120,5400)])
def test_distinct_total_verification_deadline_does_not_extend_source_worker_authority(worker_seconds,total_seconds):
    plan,package,task,prefix,argv=inputs()
    package['recipe'].update(seconds=worker_seconds,total_seconds=total_seconds)
    module=launcher()
    command=module.bounded_worker_argv(argv,prefix,task,plan,package)
    scope=['systemd-run','--user','--scope','--unit',
           'hermes-worker-kanban-t_12345678-run-17','--',*command]
    bounded=module.bounded_scope_argv(scope,command,task,plan,package)
    assert command[command.index('--run-budget')+1]==str(worker_seconds)
    assert 'RuntimeMaxSec='+str(worker_seconds) in bounded[:bounded.index('--')]
    assert 'RuntimeMaxSec='+str(total_seconds) not in bounded[:bounded.index('--')]
