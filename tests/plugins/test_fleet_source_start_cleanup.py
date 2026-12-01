"""Post-consumption start failures must clean up, never orphan or replay."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as dispatch
from hermes_cli.kanban_human_gate import decide_gate
from plugins.fleet_lifecycle.controller import Ledger, Native
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held, declared_execution, native_snapshot
from tests.plugins.test_fleet_source_session import held
from tests.plugins.test_fleet_source_execution_authority import reviewed, consumed
from tests.plugins.test_fleet_flow_source_execution import tick
from tests.plugins.test_fleet_flow_scope_review import read_state


@pytest.mark.parametrize('failure', ['spawn_readback', 'pid_persist', 'context_persist', 'final_persist'])
def test_public_start_failure_retains_owned_cleanup_and_closes_only_original_attempt(prepared, monkeypatch, failure):
    policy, plan, initial = reviewed(prepared, monkeypatch)
    runtime = prepared[3]
    assert tick(policy, plan, runtime)['stage'] == 'awaiting_execution'
    state = read_state(policy, initial['flow_key'])
    with Native(plan).connect(True) as conn:
        decide_gate(conn, state['execution_gate']['task_id'], stage='push', decision='approve',
                    sha=plan.data['source_sha'], actor=plan.data['gate']['actor'], platform='slack')
    children = []
    def child(*args, **kwargs):
        children.append(7777)
        return SimpleNamespace(pid=7777)
    monkeypatch.setattr(dispatch, 'subprocess', SimpleNamespace(
        Popen=child, DEVNULL=dispatch.subprocess.DEVNULL, STDOUT=dispatch.subprocess.STDOUT,
        CREATE_NO_WINDOW=getattr(dispatch.subprocess, 'CREATE_NO_WINDOW', 0)))
    from tools import process_registry
    monkeypatch.setattr(dispatch, '_restart_safe_worker_argv',
                        lambda task, command: process_registry._systemd_scope_argv(
                            '/fixture/systemd-run', f'hermes-worker-kanban-{task.id}-run-{task.current_run_id}', *command))
    fired = []
    original_get, original_save, original_pid = kb.get_task, Ledger.save, dispatch._set_worker_pid
    def get_task(conn, task_id):
        task = original_get(conn, task_id)
        if failure == 'spawn_readback' and task is not None and task.worker_pid == 7777 and not fired:
            fired.append(True)
            return None
        return task
    def save(ledger, key, value):
        if not fired and isinstance(value, dict) and value.get('flow_key') == initial['flow_key']:
            bad = (failure == 'final_persist' and value.get('stage') == 'source_running') or (
                failure == 'context_persist' and 'source_run' in value and 'run_id' not in value['source_run'])
            if bad:
                fired.append(True)
                raise OSError('fixture persistence failed after owned allocation')
        return original_save(ledger, key, value)
    def set_pid(conn, task_id, pid):
        if failure == 'pid_persist' and not fired:
            fired.append(True)
            raise OSError('fixture native PID write failed after child startup')
        return original_pid(conn, task_id, pid)
    monkeypatch.setattr(kb, 'get_task', get_task)
    monkeypatch.setattr(Ledger, 'save', save)
    monkeypatch.setattr(dispatch, '_set_worker_pid', set_pid)
    out = tick(policy, plan, runtime)
    assert fired and out['stage'] == 'source_cleanup'
    state = read_state(policy, initial['flow_key'])
    assert len(consumed(plan.data['task_id'])) == 1
    assert Path(state['source_run']['context_directory']).is_dir()
    from plugins.fleet_lifecycle import source_cleanup
    stops = []
    monkeypatch.setattr(source_cleanup, 'subprocess', SimpleNamespace(
        run=lambda argv, **kw: stops.append(argv) or SimpleNamespace(returncode=0)))
    monkeypatch.setattr(source_cleanup, 'scope_finished', lambda plan, owned: True)
    out = tick(policy, plan, runtime)
    assert out['stage'] == 'halted'
    state = read_state(policy, initial['flow_key'])
    assert not Path(state['source_run']['context_directory']).exists()
    assert len(children) == (0 if failure == 'context_persist' else 1)
    assert len(stops) == len(children)
    after = native_snapshot(plan.data['task_id'])
    assert len(after['runs']) == len(children)
    if children:
        assert after['runs'][0]['ended_at'] is not None
        assert stops[0][-1] == state['source_run']['scope']
    assert tick(policy, plan, runtime)['stage'] == 'halted'
    assert len(children) <= 1 and len(consumed(plan.data['task_id'])) == 1
