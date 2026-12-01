"""Native callback seam with real claim/profile resolution, fake child creation.

This tests argv/env ownership, NOT gate authority or real Builder execution.
"""
from pathlib import Path
from types import SimpleNamespace
import copy

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as dispatch
from plugins.fleet_lifecycle.controller import Halt, Native
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_source_worker_launch import inputs


def fixture(fleet_home, tmp_path, monkeypatch):
    home, _project = fleet_home
    builder = home / 'profiles' / 'builder'
    builder.mkdir(parents=True)
    (builder / 'config.yaml').write_text('{}\n')
    workspace = tmp_path / 'source'
    workspace.mkdir()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title='Disposable claimed source', assignee='builder',
                             initial_status='blocked', workspace_kind='dir', workspace_path=str(workspace))
        assert kb.unblock_task(conn, tid)
        task = kb.claim_task(conn, tid, ttl_seconds=900, claimer='fixture-source-claim')
        assert task is not None
    plan, package, _task, _prefix, _argv = inputs()
    plan.data.update(task_id=tid, board='default', database=str(kb.kanban_db_path()), workspace=str(workspace))
    plan.data['profiles']['builder']['home'] = str(builder)
    seen = []
    class FakeProcess:
        pid = 7777
    def record_spawn(argv, **kwargs):
        seen.append({'argv': list(argv), 'env': dict(kwargs['env']), 'cwd': kwargs['cwd']})
        return FakeProcess()
    # Only final child creation and scope topology are replaced. The owning
    # native _default_spawn, profile/env construction and board resolver run.
    facade = SimpleNamespace(Popen=record_spawn, DEVNULL=dispatch.subprocess.DEVNULL,
                             STDOUT=dispatch.subprocess.STDOUT,
                             CREATE_NO_WINDOW=getattr(dispatch.subprocess, 'CREATE_NO_WINDOW', 0))
    monkeypatch.setattr(dispatch, 'subprocess', facade)
    from tools import process_registry
    monkeypatch.setattr(dispatch, '_restart_safe_worker_argv',
                        lambda task, command: process_registry._systemd_scope_argv(
                            '/fixture/systemd-run', f'hermes-worker-kanban-{task.id}-run-{task.current_run_id}', *command))
    return plan, package, task, workspace, seen


def adapter(plan, package):
    from plugins.fleet_lifecycle import source_worker
    cls = getattr(source_worker, 'NativeSourceLauncher', None)
    assert cls is not None, 'missing actual owned native launch callback'
    return cls(plan, package)


def record(task_id):
    with kbc.connect() as conn:
        return {'task': dict(conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()),
                'runs': [dict(row) for row in conn.execute('SELECT * FROM task_runs')],
                'events': [dict(row) for row in conn.execute('SELECT * FROM task_events')]}


def test_public_native_callback_owns_real_claim_profile_scope_and_final_child(fleet_home, tmp_path, monkeypatch):
    plan, package, task, workspace, seen = fixture(fleet_home, tmp_path, monkeypatch)
    before = record(task.id)
    original_argv, original_scope, original_process = dispatch._worker_argv, dispatch._restart_safe_worker_argv, dispatch.subprocess
    owner = adapter(plan, package)
    assert owner.spawn(task, str(workspace), board='default') == 7777
    assert len(seen) == 1
    child = seen[0]
    boundary = child['argv'].index('--')
    assert child['argv'][boundary + 1] == plan.data['native']['launcher_entry']
    assert child['env']['HERMES_HOME'] == plan.data['profiles']['builder']['home']
    assert child['env']['HERMES_KANBAN_DB'] == plan.data['database']
    assert child['env']['HERMES_KANBAN_TASK'] == task.id
    assert child['env']['HERMES_KANBAN_RUN_ID'] == str(task.current_run_id)
    assert child['env']['HERMES_KANBAN_CLAIM_LOCK'] == task.claim_lock
    assert child['env']['HERMES_KANBAN_BOARD'] == 'default'
    assert child['cwd'] == str(workspace) == child['env']['TERMINAL_CWD']
    assert package['context_skill_name'] in child['argv']
    assert dispatch._worker_argv is original_argv and dispatch._restart_safe_worker_argv is original_scope
    assert dispatch.subprocess is original_process
    assert owner.pid == 7777 and owner.run_id == task.current_run_id
    assert record(task.id) == before, 'callback must not create another claim or mutate native history'
    with pytest.raises(Halt, match='source_launch_already_attempted'):
        owner.spawn(task, str(workspace), board='default')
    assert len(seen) == 1 and record(task.id) == before


@pytest.mark.parametrize('corruption', ['foreign_board', 'foreign_workspace', 'foreign_claim'])
def test_actual_spawn_callback_rejects_foreign_binding_before_child_or_native_mutation(fleet_home, tmp_path, monkeypatch, corruption):
    plan, package, task, workspace, seen = fixture(fleet_home, tmp_path, monkeypatch)
    owner = adapter(plan, package)
    before = record(task.id)
    board = 'default'
    if corruption == 'foreign_board': board = 'another-board'
    elif corruption == 'foreign_workspace': workspace = tmp_path / 'foreign'
    else:
        task = copy.copy(task)
        task.claim_lock = 'not-the-actual-claim'
    with pytest.raises(Halt, match='source_launch_invalid'):
        owner.spawn(task, str(workspace), board=board)
    assert seen == [] and record(task.id) == before
