"""Execution reservation to an owned native claim and child boundary.

Disposable actual gates/claims/profiles; final process creation and managed
scope topology are recorded doubles. No actual worker/provider execution.
"""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as dispatch
from plugins.fleet_lifecycle.controller import Halt
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import (
    base_held as base_held, held as declared_held, declared_execution, native_snapshot,
)
from tests.plugins.test_fleet_source_execution_authority import reviewed, make_gate, consumed


@pytest.fixture
def held(base_held):
    # Freeze the actual native profile layout BEFORE eligibility preparation.
    # Staging-only fixtures intentionally use arbitrary, non-native role homes.
    from hermes_cli.profiles import get_profile_dir
    bundle = declared_held.__wrapped__(base_held)
    builder = get_profile_dir('builder')
    assert builder.is_relative_to(Path.home())
    builder.mkdir(parents=True, exist_ok=True, mode=0o700)
    (builder / 'config.yaml').write_text('{}\n')
    bundle[0]['installation']['profiles']['builder']['home'] = str(builder)
    return bundle


def session(plan, state):
    name = 'plugins.fleet_lifecycle.source_session'
    assert importlib.util.find_spec(name) is not None, 'missing execution-owned native source session'
    from plugins.fleet_lifecycle.source_session import SourceSession
    return SourceSession(plan, state)


def test_source_session_reserves_before_context_claim_and_native_spawn(prepared, monkeypatch):
    policy, plan, state = reviewed(prepared, monkeypatch)
    owner = session(plan, state)
    gate, event = make_gate(plan, state)
    builder = Path(plan.data['profiles']['builder']['home'])
    builder.mkdir(parents=True, exist_ok=True)
    (builder / 'config.yaml').write_text('{}\n')
    context = builder / 'skills' / state['execution_package']['context_skill_name'] / 'SKILL.md'
    assert not context.exists()
    seen, saved = [], []
    def child(argv, **kwargs):
        assert len(consumed(plan.data['task_id'])) == 1
        assert saved and saved[0]['intent'] == 'start_source'
        assert context.read_text() == state['execution_package']['context']
        actual = native_snapshot(plan.data['task_id'])
        assert actual['task']['status'] == 'running' and len(actual['runs']) == 1
        seen.append({'argv': list(argv), 'env': dict(kwargs['env'])})
        return SimpleNamespace(pid=7777)
    facade = SimpleNamespace(Popen=child, DEVNULL=dispatch.subprocess.DEVNULL,
                             STDOUT=dispatch.subprocess.STDOUT,
                             CREATE_NO_WINDOW=getattr(dispatch.subprocess, 'CREATE_NO_WINDOW', 0))
    monkeypatch.setattr(dispatch, 'subprocess', facade)
    from tools import process_registry
    monkeypatch.setattr(dispatch, '_restart_safe_worker_argv',
                        lambda task, command: process_registry._systemd_scope_argv(
                            '/fixture/systemd-run', f'hermes-worker-kanban-{task.id}-run-{task.current_run_id}', *command))
    import copy
    original_source = copy.deepcopy(state['source'])
    try:
        out = owner.start(gate, event, lambda s: saved.append(copy.deepcopy(s)))
    except Halt as exc:
        raise AssertionError({'native': native_snapshot(plan.data['task_id']), 'seen_children': seen}) from exc
    assert out['source'] == original_source, 'execution must preserve the frozen intake source'
    after = native_snapshot(plan.data['task_id'])
    assert out['stage'] == 'source_running' and out['intent'] is None
    assert out['source_run']['run_id'] == after['task']['current_run_id'] == after['runs'][0]['id']
    assert out['source_run']['pid'] == after['task']['worker_pid'] == 7777
    assert out['source_run']['consumption_event'] == consumed(plan.data['task_id'])[0]['id']
    assert len(seen) == 1 and saved[-1] == out
    assert seen[0]['env']['HERMES_KANBAN_CLAIM_LOCK'] == after['task']['claim_lock']
    assert context.exists(), 'live source context must survive the start tick'
    with pytest.raises(Halt, match='source_session_already_attempted'):
        owner.start(gate, event, lambda s: saved.append(copy.deepcopy(s)))
    assert len(seen) == 1 and len(after['runs']) == 1


def test_source_session_does_not_publish_context_or_claim_without_execution_approval(prepared, monkeypatch):
    policy, plan, state = reviewed(prepared, monkeypatch)
    owner = session(plan, state)
    gate, event = make_gate(plan, state, approve=False)
    before = native_snapshot(plan.data['task_id'])
    builder = Path(plan.data['profiles']['builder']['home'])
    saved = []
    with pytest.raises(Halt, match='source_execution_not_approved'):
        owner.start(gate, event, lambda s: saved.append(dict(s)))
    assert native_snapshot(plan.data['task_id']) == before
    assert not (builder / 'skills' / state['execution_package']['context_skill_name']).exists()
    assert consumed(plan.data['task_id']) == []


@pytest.mark.parametrize('mode', [0o700, 0o755, 0o775, 0o777])
def test_existing_skills_parent_trust_checked_before_consumption_or_context_write(prepared, monkeypatch, mode):
    import copy
    import stat
    from tools import process_registry

    policy, plan, state = reviewed(prepared, monkeypatch)
    owner = session(plan, state)
    gate, event = make_gate(plan, state)
    builder = Path(plan.data['profiles']['builder']['home'])
    skills = builder / 'skills'
    previous = stat.S_IMODE(skills.stat().st_mode) if skills.exists() else None
    skills.mkdir(mode=0o700, exist_ok=True)
    skills.chmod(mode)  # Disposable fixture only; never change live role metadata.
    context = skills / state['execution_package']['context_skill_name']
    before = native_snapshot(plan.data['task_id'])
    saved_state = copy.deepcopy(state)
    spawned = []

    def child(argv, **kwargs):
        spawned.append(list(argv))
        return SimpleNamespace(pid=7777)

    facade = SimpleNamespace(Popen=child, DEVNULL=dispatch.subprocess.DEVNULL,
                             STDOUT=dispatch.subprocess.STDOUT,
                             CREATE_NO_WINDOW=getattr(dispatch.subprocess, 'CREATE_NO_WINDOW', 0))
    monkeypatch.setattr(dispatch, 'subprocess', facade)
    monkeypatch.setattr(dispatch, '_restart_safe_worker_argv',
                        lambda task, command: process_registry._systemd_scope_argv(
                            '/fixture/systemd-run', f'hermes-worker-kanban-{task.id}-run-{task.current_run_id}', *command))
    try:
        if mode == 0o700:
            result = owner.start(gate, event, lambda current: None)
            assert result['stage'] == 'source_running' and len(spawned) == 1
            assert len(consumed(plan.data['task_id'])) == 1
            assert (context / 'SKILL.md').read_text() == state['execution_package']['context']
        else:
            with pytest.raises(Halt):
                owner.start(gate, event, lambda current: None)
            assert consumed(plan.data['task_id']) == []
            assert native_snapshot(plan.data['task_id']) == before
            assert state == saved_state and not context.exists() and spawned == []
    finally:
        skills.chmod(previous if previous is not None else 0o700)
