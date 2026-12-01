"""Real public/native crash recovery; child/scope/worker-stream boundaries are doubles."""
import argparse
import copy
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as dispatch
from hermes_cli.kanban_human_gate import decide_gate
from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Halt, Ledger, Native, canonical, command, digest
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_task_intake import source as source
from tests.plugins.test_fleet_task_staging import staging as staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held as base_held, declared_execution, native_snapshot
from tests.plugins.test_fleet_source_session import held as held
from tests.plugins.test_fleet_source_session_supervision import running as running, finish_native
from tests.plugins.test_fleet_flow_source_execution import inputs, tick
from tests.plugins.test_fleet_source_execution_authority import consumed
from tests.plugins.test_fleet_flow_scope_review import read_state


class ProcessKilled(BaseException):
    """Bypass ordinary Exception cleanup like an interrupted process, not a lost reply."""


@pytest.mark.parametrize('boundary', ['unlink', 'rmdir', 'final_persist'])
def test_public_finished_source_resumes_context_removal_without_new_claim_or_cleanup_failure(prepared, monkeypatch, boundary):
    policy, plan, initial, runtime = inputs(prepared, monkeypatch)
    assert tick(policy, plan, runtime)['stage'] == 'awaiting_execution'
    state = read_state(policy, initial['flow_key'])
    with Native(plan).connect(True) as conn:
        decide_gate(conn, state['execution_gate']['task_id'], stage='push', decision='approve',
                    sha=plan.data['source_sha'], actor=plan.data['gate']['actor'], platform='slack')
    children = []
    def child(*args, **kwargs):
        children.append(7777)
        return SimpleNamespace(pid=7777)
    monkeypatch.setattr(dispatch, 'subprocess', SimpleNamespace(Popen=child,
        DEVNULL=dispatch.subprocess.DEVNULL, STDOUT=dispatch.subprocess.STDOUT,
        CREATE_NO_WINDOW=getattr(dispatch.subprocess, 'CREATE_NO_WINDOW', 0)))
    from tools import process_registry
    monkeypatch.setattr(dispatch, '_restart_safe_worker_argv',
        lambda task, argv: process_registry._systemd_scope_argv('/fixture/systemd-run',
            f'hermes-worker-kanban-{task.id}-run-{task.current_run_id}', *argv))
    assert tick(policy, plan, runtime)['stage'] == 'source_running'
    state = read_state(policy, initial['flow_key'])
    finish_native(plan, state)
    before = native_snapshot(plan.data['task_id'])
    context = Path(state['source_run']['context_directory'])
    from plugins.fleet_lifecycle import source_session
    monkeypatch.setattr(source_session, 'scope_finished', lambda p, owned: True)
    original_unlink, original_rmdir, original_save = Path.unlink, Path.rmdir, Ledger.save
    fired = []
    def unlink(path, *args, **kwargs):
        result = original_unlink(path, *args, **kwargs)
        if boundary == 'unlink' and path == context / 'SKILL.md' and not fired:
            fired.append(True); raise ProcessKilled()
        return result
    def rmdir(path, *args, **kwargs):
        result = original_rmdir(path, *args, **kwargs)
        if boundary == 'rmdir' and path == context and not fired:
            fired.append(True); raise ProcessKilled()
        return result
    def save(ledger, key, value):
        if boundary == 'final_persist' and key == initial['flow_key'] and value.get('stage') == 'continue_verification' and not fired:
            fired.append(True); raise ProcessKilled()
        return original_save(ledger, key, value)
    monkeypatch.setattr(Path, 'unlink', unlink)
    monkeypatch.setattr(Path, 'rmdir', rmdir)
    monkeypatch.setattr(Ledger, 'save', save)
    with pytest.raises(ProcessKilled): tick(policy, plan, runtime)
    assert fired
    stale = read_state(policy, initial['flow_key'])
    assert stale['stage'] == 'source_running' and stale['intent'] == 'audit_source'
    assert stale['source_run'].get('context_removed', False) is (boundary == 'final_persist')
    assert not (context / 'SKILL.md').exists()
    assert tick(policy, plan, runtime)['stage'] == 'continue_verification'
    final = read_state(policy, initial['flow_key'])
    assert final['source_run']['context_removed'] is True and not context.exists()
    assert final['intent'] is None and 'cleanup_attempts' not in final
    assert len(children) == 1 and len(consumed(plan.data['task_id'])) == 1
    assert native_snapshot(plan.data['task_id']) == before
    assert 'verification' not in final


@pytest.mark.parametrize('boundary', ['unlink', 'rmdir'])
def test_owned_failure_cleanup_recovers_a_committed_context_removal(running, monkeypatch, boundary):
    from plugins.fleet_lifecycle import source_cleanup
    plan, state, saved = running
    state.update(stage='source_cleanup', intent=None, source_failure_reason='source_scope_uncertain')
    root = Path(plan.data['profiles']['builder']['home']) / 'context-removal-cleanup-fixture'
    root.mkdir(mode=0o700)
    context = Path(state['source_run']['context_directory'])
    monkeypatch.setattr(source_cleanup, 'subprocess', SimpleNamespace(run=lambda *a, **k: SimpleNamespace(returncode=0)))
    monkeypatch.setattr(source_cleanup, 'scope_finished', lambda p, owned: True)
    original = getattr(Path, boundary)
    fired = []
    def remove(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        target = context / 'SKILL.md' if boundary == 'unlink' else context
        if path == target and not fired:
            fired.append(True); raise ProcessKilled()
        return result
    monkeypatch.setattr(Path, boundary, remove)
    with Ledger(root) as ledger:
        ledger.save(state['flow_key'], state)
        with pytest.raises(ProcessKilled): source_cleanup.cleanup_step(ledger, state)
        restored = ledger.load(state['flow_key'])
        assert restored['intent'] == 'stop_source' and not restored['source_run'].get('context_removed')
        out = source_cleanup.cleanup_step(ledger, restored)
        assert out['stage'] == 'halted' and 'cleanup_error' not in restored
        assert restored['source_run']['context_removed'] is True and not context.exists()
        assert len(consumed(plan.data['task_id'])) == 1
        native = native_snapshot(plan.data['task_id'])
        assert len(native['runs']) == 1 and native['runs'][0]['outcome'] == 'blocked'


@pytest.mark.parametrize('case', ['unowned_absence', 'wrong_proof', 'wrong_inode', 'extra_file', 'persist_failure'])
def test_context_recovery_never_adopts_unowned_absence_or_deletes_before_durable_intent(running, case):
    from plugins.fleet_lifecycle.source_observation import clear_context
    plan, state, saved = running
    context = Path(state['source_run']['context_directory'])
    before = native_snapshot(plan.data['task_id'])
    def remove_without_intent():
        (context / 'SKILL.md').unlink(); context.rmdir()
    edits = {
        'unowned_absence': remove_without_intent,
        'wrong_proof': lambda: state['source_run'].update(context_removal={'path': 'foreign'}),
        'wrong_inode': lambda: state['source_run'].update(context_inode=-1),
        'extra_file': lambda: (context / 'foreign.txt').write_text('preserve me'),
        'persist_failure': lambda: None,
    }
    edits[case]()
    persisted = []
    def persist(value):
        if case == 'persist_failure':
            assert (context / 'SKILL.md').is_file(), 'unlink preceded removal-intent persistence'
            raise OSError('injected durable intent failure')
        persisted.append(copy.deepcopy(value))
    expected = OSError if case == 'persist_failure' else Halt
    with pytest.raises(expected): clear_context(plan, state, persist)
    assert not persisted and not state['source_run'].get('context_removed')
    if case != 'unowned_absence': assert (context / 'SKILL.md').is_file()
    if case == 'extra_file': assert (context / 'foreign.txt').read_text() == 'preserve me'
    assert native_snapshot(plan.data['task_id']) == before


def test_removed_capability_is_rejected_before_review_dispatch_by_policy_binding(prepared, monkeypatch, capsys):
    policy, row, proposal, runtime, *rest = prepared
    start, plan, runtime = declared_execution(prepared, monkeypatch)
    flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    prior = read_state(policy, start['flow_key'])
    assert prior['stage'] == 'execution_scope_review'
    before = native_snapshot(row['id'])
    changed = copy.deepcopy(policy)
    for project in changed['projects']:
        if project['slug'] == plan.data['branch'].split('/', 1)[0]: project.pop('source_execution')
    assert digest(canonical(changed)) != prior['binding']['policy_sha256']
    def forbidden(*args, **kwargs): pytest.fail('policy drift reached reviewer/runtime or side effects')
    with pytest.raises(Halt, match='flow_identity_changed'):
        flow.tick_flow(changed, row['id'], board='default', runtime_factory=forbidden, reviewer_factory=forbidden)
    # Only policy-file loading is injected here; real tick policy guard and outer
    # registered CLI exception formatting remain intact. This is not a deployed CLI probe.
    monkeypatch.setattr(flow, 'tick_command', lambda args: flow.tick_flow(
        changed, row['id'], board='default', runtime_factory=forbidden, reviewer_factory=forbidden))
    assert command(argparse.Namespace(action='flow-tick', board='default', task=row['id'])) == 1
    output = capsys.readouterr()
    assert output.out == 'fleet_lifecycle: flow_identity_changed\n' and 'Traceback' not in output.err
    assert read_state(policy, start['flow_key']) == prior and native_snapshot(row['id']) == before
