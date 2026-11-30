"""Source completion observes real disposable native handoff/plan records.

Synthetic worker stream, final Popen and scope-state doubles: NOT actual model
execution, systemd qualification, project verification or live acceptance.
"""
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as dispatch
from plugins.fleet_lifecycle.controller import Native
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held, declared_execution, native_snapshot
from tests.plugins.test_fleet_source_session import held, session
from tests.plugins.test_fleet_source_execution_authority import reviewed, make_gate


@pytest.fixture
def running(prepared, monkeypatch):
    policy, plan, state = reviewed(prepared, monkeypatch)
    owner = session(plan, state)
    gate, event = make_gate(plan, state)
    facade = SimpleNamespace(Popen=lambda *a, **kw: SimpleNamespace(pid=7777),
                             DEVNULL=dispatch.subprocess.DEVNULL, STDOUT=dispatch.subprocess.STDOUT,
                             CREATE_NO_WINDOW=getattr(dispatch.subprocess, 'CREATE_NO_WINDOW', 0))
    monkeypatch.setattr(dispatch, 'subprocess', facade)
    from tools import process_registry
    monkeypatch.setattr(dispatch, '_restart_safe_worker_argv',
                        lambda task, command: process_registry._systemd_scope_argv(
                            '/fixture/systemd-run', f'hermes-worker-kanban-{task.id}-run-{task.current_run_id}', *command))
    saved = []
    owner.start(gate, event, lambda value: saved.append(copy.deepcopy(value)))
    return plan, state, saved


def finish_native(plan, state, *, foreign_comment=False):
    native = Native(plan)
    package = state['execution_package']
    run_id = state['source_run']['run_id']
    with native.connect(True) as conn:
        cid = kb.add_comment(conn, plan.data['task_id'], 'builder',
                             'Wrong fixture plan' if foreign_comment else package['source_plan_comment'])
        assert kb.request_review(conn, plan.data['task_id'], summary='Disposable source handoff',
                                 reviewer='reviewer', expected_run_id=run_id)
    def use(name, **args): return {'type': 'tool_use', 'name': name, 'input': args}
    def reply(name, **value):
        return {'type': 'tool_result', 'name': name, 'is_error': False, 'output': json.dumps(value)}
    task_id = plan.data['task_id']
    events = [
        {'type': 'system', 'subtype': 'init', 'model': 'gpt-6.1-sol', 'session_id': 'fixture-session'},
        use('kanban_comment', task_id=task_id, board=plan.data['board'], body=package['source_plan_comment']),
        reply('kanban_comment', ok=True, task_id=task_id, comment_id=cid),
    ]
    for path in plan.data['candidate_paths']:
        events += [use('write_file', path=path, content='Synthetic stream only; not executed'), reply('write_file', ok=True)]
    events += [use('kanban_request_review', task_id=task_id, board=plan.data['board'], reviewer='reviewer',
                   metadata={'changed_files': plan.data['candidate_paths'], 'tests_executed': False,
                             'verification_owner': 'trusted_controller'}),
               reply('kanban_request_review', ok=True, task_id=task_id, run_id=run_id, status='review'),
               {'type': 'result', 'session_id': 'fixture-session', 'exit_code': 0, 'tokens': {}}]
    log = kb.worker_logs_dir(board=plan.data['board']) / (task_id + '.log')
    assert log.is_file(), 'actual native factory did not establish its log'
    log.write_text('\n'.join(json.dumps(e) for e in events))


def observer(plan, state, monkeypatch, finished):
    from plugins.fleet_lifecycle import source_session
    assert hasattr(source_session.SourceSession, 'observe'), 'missing owned source supervision and protocol handoff'
    monkeypatch.setattr(source_session, 'scope_finished', lambda p, owned: finished)
    return source_session.SourceSession(plan, copy.deepcopy(state))


def test_source_observer_waits_for_owned_scope_without_clearing_context_or_native_state(running, monkeypatch):
    plan, state, saved = running
    before = native_snapshot(plan.data['task_id'])
    owner = observer(plan, state, monkeypatch, False)
    out = owner.observe(lambda value: saved.append(copy.deepcopy(value)))
    assert out == state and native_snapshot(plan.data['task_id']) == before
    assert Path(state['source_run']['context_directory'], 'SKILL.md').is_file()


def test_source_observer_reconstructs_owner_audits_native_plan_and_cleans_context_before_verification(running, monkeypatch):
    plan, state, saved = running
    finish_native(plan, state)
    before = native_snapshot(plan.data['task_id'])
    owner = observer(plan, state, monkeypatch, True)
    out = owner.observe(lambda value: saved.append(copy.deepcopy(value)))
    assert out['stage'] == 'continue_verification' and out['intent'] is None
    assert out['source_run']['audit']['handoff_run_id'] == out['source_run']['run_id']
    assert out['source_run']['handoff']['run_id'] == out['source_run']['run_id']
    assert out['source_run']['context_removed'] is True
    assert not Path(state['source_run']['context_directory']).exists()
    assert 'verification' not in out, 'source completion must not claim project verification'
    assert native_snapshot(plan.data['task_id']) == before and saved[-1] == out


@pytest.mark.parametrize('case,reason', [('foreign_comment', 'source_plan_native_record'),
                                        ('foreign_context', 'source_context_changed')])
def test_source_observer_queues_cleanup_on_foreign_receipt_or_context_without_false_verification(running, monkeypatch, case, reason):
    plan, state, saved = running
    finish_native(plan, state, foreign_comment=case == 'foreign_comment')
    context = Path(state['source_run']['context_directory'], 'SKILL.md')
    if case == 'foreign_context': context.write_text('Foreign replacement bytes')
    before = native_snapshot(plan.data['task_id'])
    owner = observer(plan, state, monkeypatch, True)
    out = owner.observe(lambda value: saved.append(copy.deepcopy(value)))
    assert out['stage'] == 'source_cleanup' and out['source_failure_reason'] == reason and out['intent'] is None
    assert 'verification' not in out and native_snapshot(plan.data['task_id']) == before
    if case == 'foreign_context': assert context.read_text() == 'Foreign replacement bytes'
