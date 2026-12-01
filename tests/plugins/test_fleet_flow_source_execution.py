"""Public enrolled flow: reviewed package -> execution gate -> owned source.

Actual native gates/claims/context/Controller handoff; final child, scope state,
and worker stream are doubles. This is not real implementation or deployment.
"""
import copy
from pathlib import Path
from types import SimpleNamespace

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as dispatch
from hermes_cli.kanban_human_gate import latest_gate, decide_gate
from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Ledger, Native
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held, declared_execution, native_snapshot
from tests.plugins.test_fleet_source_session import held
from tests.plugins.test_fleet_source_execution_authority import reviewed, consumed
from tests.plugins.test_fleet_source_session_supervision import finish_native
from tests.plugins.test_fleet_flow_scope_review import read_state


def inputs(prepared, monkeypatch):
    policy, plan, state = reviewed(prepared, monkeypatch)
    runtime = prepared[3]
    return policy, plan, state, runtime


def tick(policy, plan, runtime):
    return flow.tick_flow(policy, plan.data['task_id'], board=plan.data['board'], runtime_factory=runtime)


def test_public_flow_requests_separate_bound_execution_gate_without_a_source_run(prepared, monkeypatch):
    policy, plan, state, runtime = inputs(prepared, monkeypatch)
    before = native_snapshot(plan.data['task_id'])
    out = tick(policy, plan, runtime)
    assert out['stage'] == 'awaiting_execution'
    state = read_state(policy, state['flow_key'])
    gate = state['execution_gate']
    assert gate['task_id'] not in {plan.data['task_id'], plan.data['gate']['task_id']}
    with Native(plan).connect() as conn:
        observed = latest_gate(conn, gate['task_id'], 'push')
        row = dict(conn.execute('SELECT * FROM tasks WHERE id=?', (gate['task_id'],)).fetchone())
    from plugins.fleet_lifecycle.source_authority import execution_proof
    assert observed['request_event_id'] == gate['request_event_id']
    assert observed['request']['tests'] == gate['proof'] == execution_proof(plan, state)
    assert observed['decision'] is None and Native.frozen(row) == gate['frozen']
    after = native_snapshot(plan.data['task_id'])
    assert after['task'] == before['task'] and after['runs'] == before['runs'] == []
    assert consumed(plan.data['task_id']) == []


def test_public_flow_waits_at_unapproved_execution_gate_without_context_or_claim(prepared, monkeypatch):
    policy, plan, state, runtime = inputs(prepared, monkeypatch)
    assert tick(policy, plan, runtime)['stage'] == 'awaiting_execution'
    before = native_snapshot(plan.data['task_id'])
    assert tick(policy, plan, runtime)['stage'] == 'awaiting_execution'
    assert native_snapshot(plan.data['task_id']) == before
    assert not (Path(plan.data['profiles']['builder']['home']) / 'skills' /
                state['execution_package']['context_skill_name']).exists()


def test_public_flow_consumes_approval_runs_native_source_and_advances_actual_controller_to_verify(prepared, monkeypatch):
    policy, plan, initial, runtime = inputs(prepared, monkeypatch)
    assert tick(policy, plan, runtime)['stage'] == 'awaiting_execution'
    state = read_state(policy, initial['flow_key'])
    with Native(plan).connect(True) as conn:
        decide_gate(conn, state['execution_gate']['task_id'], stage='push', decision='approve',
                    sha=plan.data['source_sha'], actor=plan.data['gate']['actor'], platform='slack')
    facade = SimpleNamespace(Popen=lambda *a, **kw: SimpleNamespace(pid=7777),
                             DEVNULL=dispatch.subprocess.DEVNULL, STDOUT=dispatch.subprocess.STDOUT,
                             CREATE_NO_WINDOW=getattr(dispatch.subprocess, 'CREATE_NO_WINDOW', 0))
    monkeypatch.setattr(dispatch, 'subprocess', facade)
    from tools import process_registry
    monkeypatch.setattr(dispatch, '_restart_safe_worker_argv',
                        lambda task, command: process_registry._systemd_scope_argv(
                            '/fixture/systemd-run', f'hermes-worker-kanban-{task.id}-run-{task.current_run_id}', *command))
    assert tick(policy, plan, runtime)['stage'] == 'source_running'
    state = read_state(policy, initial['flow_key'])
    assert len(consumed(plan.data['task_id'])) == 1
    # Explicit disposable simulation of the worker's declared changes; neither
    # the fake child nor this test establishes real model implementation.
    for relative in plan.data['candidate_paths']:
        path = Path(plan.data['workspace']) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('VALUE = 2\n')
    finish_native(plan, state)
    from plugins.fleet_lifecycle import source_session
    monkeypatch.setattr(source_session, 'scope_finished', lambda p, owned: True)
    assert tick(policy, plan, runtime)['stage'] == 'continue_verification'
    from plugins.fleet_lifecycle.runtime import Runtime
    monkeypatch.setattr(runtime, 'snapshot', Runtime.snapshot, raising=False)
    out = tick(policy, plan, runtime)
    state = read_state(policy, initial['flow_key'])
    assert out['stage'] == 'continue_verification' and state['controller_stage'] == 'verify'
    with Ledger(plan.data['state_root']) as ledger:
        registered = ledger.load(plan.digest)
    assert registered['stage'] == 'verify' and registered['handoff']['run_id'] == state['source_run']['run_id']
    assert state['source_run']['context_removed'] is True
    assert 'verification' not in state, 'handoff capture is not executed project verification'



import pytest


@pytest.mark.parametrize('fault',['local_callback_error','lost_commit_reply'])
def test_public_source_consumption_without_local_ownership_halts_without_cleanup_or_replay(prepared,monkeypatch,fault):
    from plugins.fleet_lifecycle import source_session,source_cleanup
    from plugins.fleet_lifecycle.controller import Halt
    policy,plan,initial,runtime=inputs(prepared,monkeypatch)
    assert tick(policy,plan,runtime)['stage']=='awaiting_execution'
    pending=read_state(policy,initial['flow_key'])
    with Native(plan).connect(True) as conn:
        decide_gate(conn,pending['execution_gate']['task_id'],stage='push',decision='approve',
                    sha=plan.data['source_sha'],actor=plan.data['gate']['actor'],platform='slack')
    before=native_snapshot(plan.data['task_id'])
    original=source_session.reserve_source_execution
    committed=[]
    class ProcessLoss(BaseException):pass
    def reserve(plan,state,gate,event,local_effects):
        def no_local_effects():
            rows=consumed(plan.data['task_id'])
            assert len(rows)==1 and 'source_run' not in state
            committed.append(rows[0]['id'])
            if fault=='lost_commit_reply':raise ProcessLoss()
            raise OSError('fixture after committed consumption before local effects')
        return original(plan,state,gate,event,no_local_effects)
    cleanup=[]
    def forbidden_cleanup(*args):
        cleanup.append(True)
        raise AssertionError('no-owned-run case must not enter cleanup')
    monkeypatch.setattr(source_cleanup,'queue_cleanup',forbidden_cleanup)
    with monkeypatch.context() as m:
        m.setattr(source_session,'reserve_source_execution',reserve)
        if fault=='lost_commit_reply':
            with pytest.raises(ProcessLoss):tick(policy,plan,runtime)
        else:assert tick(policy,plan,runtime)['stage']=='halted'
    rows=consumed(plan.data['task_id'])
    assert len(committed)==len(rows)==1
    if fault=='lost_commit_reply':
        saved=read_state(policy,initial['flow_key'])
        assert saved['stage']=='awaiting_execution' and saved['intent'] is None
        assert 'source_run' not in saved
        assert tick(policy,plan,runtime)['stage']=='halted'
    saved=read_state(policy,initial['flow_key'])
    assert saved['stage']=='halted' and saved['reason']==(
        'source_execution_already_consumed' if fault=='lost_commit_reply' else 'source_execution_effects_failed')
    assert saved['intent'] is None and 'source_run' not in saved
    assert 'cleanup_attempts' not in saved and 'cleanup_error' not in saved and cleanup==[]
    after=native_snapshot(plan.data['task_id'])
    assert after['task']==before['task'] and after['runs']==before['runs']==[]
    assert after['events'][:len(before['events'])]==before['events']
    assert consumed(plan.data['task_id'])==rows
    assert tick(policy,plan,runtime)['stage']=='halted'
    assert consumed(plan.data['task_id'])==rows and cleanup==[]
    assert not (Path(plan.data['profiles']['builder']['home'])/'skills'/
                initial['execution_package']['context_skill_name']).exists()


@pytest.mark.parametrize('clock',['after_worker_before_total','exact_total','past_total'])
def test_actual_verification_continuation_enforces_total_deadline_separately_from_worker_budget(prepared,monkeypatch,clock):
    # Actual deadline consumer and real disposable flow ledger. Only Controller
    # work is replaced at its execution boundary; no verification/model claim.
    from plugins.fleet_lifecycle import flow_source
    from plugins.fleet_lifecycle.controller import Halt
    policy,plan,initial,runtime=inputs(prepared,monkeypatch)
    state=copy.deepcopy(initial)
    recipe=state['execution_package']['recipe']
    assert recipe['total_seconds']>recipe['seconds']
    started=100.0
    state.update(stage='continue_verification',intent=None)
    state['source_run']={'started_at':started,'context_removed':True,'run_id':17,'handoff':{'run_id':17}}
    observed={'after_worker_before_total':started+recipe['seconds']+1,
              'exact_total':started+recipe['total_seconds'],
              'past_total':started+recipe['total_seconds']+1}[clock]
    monkeypatch.setattr(flow_source,'time',SimpleNamespace(time=lambda:observed))
    calls=[]
    class ControllerBoundary:
        def __init__(self,actual_plan,actual_runtime):
            assert actual_plan is plan and actual_runtime is runtime
        def tick(self):calls.append(plan.digest);return {'stage':'verify'}
    monkeypatch.setattr(flow_source,'Controller',ControllerBoundary)
    root=Path(policy['installation']['profiles']['director']['home'])/'fleet-flows'
    before=copy.deepcopy(state)
    with Ledger(root) as ledger:
        ledger.save(state['flow_key'],state)
        if clock=='past_total':
            with pytest.raises(Halt,match='source_execution_deadline'):
                flow_source.continue_verification(ledger,state,plan,runtime)
            assert state==before and ledger.load(state['flow_key'])==before and calls==[]
        else:
            flow_source.continue_verification(ledger,state,plan,runtime)
            assert calls==[plan.digest] and state['controller_stage']=='verify' and state['intent'] is None
            assert ledger.load(state['flow_key'])==state
