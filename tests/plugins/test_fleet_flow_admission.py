"""Real Controller admission after the exact flow-created human gate."""
from pathlib import Path
import json
import sqlite3

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_human_gate import decide_gate
from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Plan, canonical, digest, WORKFLOW
from plugins.fleet_lifecycle.runtime import Runtime
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_preparation import held
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_scope_review import read_state
from tests.plugins.test_fleet_flow_staging import eligible


def admission_wait(prepared, monkeypatch):
    policy, row, proposal, runtime, result, detail, operations, read, update, normalize = prepared
    class RealAdmissionRuntime(runtime):
        admission_snapshot = Runtime.admission_snapshot
        implementation_admission = Runtime.implementation_admission
    start = eligible(prepared, monkeypatch)
    flow.tick_flow(policy, row['id'], board='default', runtime_factory=RealAdmissionRuntime)
    class ScopeReviewer:
        def __init__(self, rt): pass
        def review(self, envelope, state):
            return {**envelope['binding'], 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}
    flow.tick_flow(policy, row['id'], board='default', runtime_factory=RealAdmissionRuntime, reviewer_factory=ScopeReviewer)
    flow.tick_flow(policy, row['id'], board='default', runtime_factory=RealAdmissionRuntime)
    state = read_state(policy, start['flow_key'])
    plan = Plan.load(state['staging']['plan_path'])
    return start, plan, RealAdmissionRuntime


def test_flow_admits_once_and_independently_reads_native_and_private_registration(prepared, monkeypatch):
    policy, row, proposal, runtime, result, detail, operations, read, update, normalize = prepared
    start, plan, runtime = admission_wait(prepared, monkeypatch)
    with kbc.connect() as conn:
        decide_gate(conn, plan.data['gate']['task_id'], stage='push', decision='approve', sha=plan.data['source_sha'],
                    actor=policy['approval']['actor'], platform='slack')
    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    assert out['stage'] == 'prepare_execution' and out['execution_authorized'] is False
    state = read_state(policy, start['flow_key'])
    assert state['admission']['plan_hash'] == plan.digest and state['intent'] is None
    with kbc.connect() as conn:
        task = dict(conn.execute('SELECT * FROM tasks WHERE id=?', (row['id'],)).fetchone())
        events = [dict(event) for event in conn.execute('SELECT * FROM task_events WHERE task_id=? AND kind=?',
                                                      (row['id'], 'fleet_controller_admitted'))]
        assert len(events) == 1 and state['admission']['native_event'] == events[0]['id']
        assert json.loads(events[0]['payload'])['plan_hash'] == plan.digest
        assert task['status'] == 'blocked' and task['workflow_template_id'] == WORKFLOW
        assert task['current_step_key'] == 'waiting_source'
        assert all(task[k] is None for k in ['claim_lock','current_run_id','worker_pid'])
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()
    with sqlite3.connect((Path(plan.data['state_root']) / 'ledger.sqlite3').as_uri() + '?mode=ro', uri=True) as conn:
        registered = json.loads(conn.execute('SELECT state FROM plans WHERE hash=?', (plan.digest,)).fetchone()[0])
        assert registered['stage'] == 'waiting_source' and registered['intent'] is None
        assert registered['admission_event'] == state['admission']['native_event']
        assert conn.execute('SELECT event FROM authorizations WHERE plan=?', (plan.digest,)).fetchone()[0] == state['admission_request_event']
    assert flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime) == out


@pytest.mark.parametrize('actor,platform', [('UOTHER','slack'),('UOWNER','cli')])
def test_invalid_admission_decision_never_registers_or_spends_authority(prepared, monkeypatch, actor, platform):
    from plugins.fleet_lifecycle.controller import Halt
    policy, row, proposal, runtime, result, detail, operations, read, update, normalize = prepared
    start, plan, runtime = admission_wait(prepared, monkeypatch)
    with kbc.connect() as conn:
        decide_gate(conn, plan.data['gate']['task_id'], stage='push', decision='approve', sha=plan.data['source_sha'],
                    actor=actor, platform=platform)
    with pytest.raises(Halt, match='flow_approval_invalid'):
        flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    assert not (Path(plan.data['state_root']) / 'ledger.sqlite3').exists()
    with kbc.connect() as conn:
        assert not conn.execute('SELECT 1 FROM task_events WHERE kind=?', ('fleet_controller_admitted',)).fetchone()
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()



@pytest.mark.parametrize('boundary,driver', [
    ('before_controller','direct'), ('before_native','direct'), ('native_reply','direct'),
    ('private_save','direct'), ('controller_reply','direct'), ('signal','direct'), ('native_signal','direct'),
    ('registration_reply','direct'), ('outer_save','direct'),
    ('native_reply','recurring'), ('controller_reply','recurring'),
])
def test_public_admission_restart_reconciles_owned_commits_without_second_authority(prepared, monkeypatch, boundary, driver):
    from plugins.fleet_lifecycle.controller import Controller, Native, Ledger, Halt
    from plugins.fleet_lifecycle import flow_admission
    policy, row, *_ = prepared
    start, plan, runtime = admission_wait(prepared, monkeypatch)
    with kbc.connect() as conn:
        decide_gate(conn, plan.data['gate']['task_id'], stage='push', decision='approve',
                    sha=plan.data['source_sha'], actor=policy['approval']['actor'], platform='slack')
    class ProcessLoss(BaseException): pass
    controller_admit, native_admit = Controller.admit, Native.admit
    save, registration = Ledger.save, flow_admission.admission_registration
    reached = []
    def lose_controller(self):
        if boundary == 'before_controller': reached.append(boundary); raise ProcessLoss()
        result = controller_admit(self)
        assert result['stage'] == 'waiting_source' and result['intent'] is None
        if boundary in {'controller_reply','signal'}:
            reached.append(boundary)
            if boundary == 'signal': raise Halt('interrupted_action')
            raise OSError('fixture committed controller reply lost')
        return result
    def lose_native(self, *args, **kwargs):
        if boundary == 'before_native': reached.append(boundary); raise ProcessLoss()
        event = native_admit(self, *args, **kwargs)
        with self.connect() as conn:
            assert conn.execute('SELECT id FROM task_events WHERE kind=? AND id=?',
                                ('fleet_controller_admitted', event)).fetchone() is not None
        if boundary in {'native_reply','native_signal'}:
            reached.append(boundary)
            if boundary == 'native_signal': raise Halt('interrupted_action')
            raise ProcessLoss()
        return event
    def lose_save(self, key, value):
        target = ((boundary == 'private_save' and key == plan.digest and value['stage'] == 'waiting_source')
                  or (boundary == 'outer_save' and key == start['flow_key'] and value['stage'] == 'prepare_execution'))
        if target: reached.append(boundary); raise ProcessLoss()
        return save(self,key,value)
    def lose_registration(*args, **kwargs):
        result = registration(*args, **kwargs)
        if boundary == 'registration_reply': reached.append(boundary); raise OSError('fixture registration reply lost')
        return result
    with monkeypatch.context() as m:
        m.setattr(Controller,'admit',lose_controller); m.setattr(Native,'admit',lose_native)
        m.setattr(Ledger,'save',lose_save); m.setattr(flow_admission,'admission_registration',lose_registration)
        expected = Halt if boundary in {'signal','native_signal'} else OSError if boundary in {'controller_reply','registration_reply'} else ProcessLoss
        with pytest.raises(expected):
            flow.tick_flow(policy,row['id'],board='default',runtime_factory=runtime)
    assert reached == [boundary]
    pending = read_state(policy,start['flow_key'])
    assert pending['stage'] == 'awaiting_admission' and pending['intent'] == 'controller_admission'
    assert 'admission' not in pending
    with kbc.connect() as conn:
        before_events = [dict(x) for x in conn.execute('SELECT * FROM task_events WHERE task_id=? AND kind=?',
                                                     (row['id'],'fleet_controller_admitted'))]
        before_task = dict(conn.execute('SELECT * FROM tasks WHERE id=?',(row['id'],)).fetchone())
        assert len(before_events) == (0 if boundary in {'before_controller','before_native'} else 1)
        assert not conn.execute('SELECT 1 FROM task_runs WHERE task_id=?',(row['id'],)).fetchone()
    if driver == 'recurring':
        actual_tick = flow.tick_flow
        def tick(policy,task_id,*,board):return actual_tick(policy,task_id,board=board,runtime_factory=runtime)
        monkeypatch.setattr(flow,'tick_flow',tick)
        from plugins.fleet_lifecycle.flow_worker import worker_pass
        result = worker_pass(policy,max_steps=1)
        assert result['steps'] == 1
        out = result['flows'][0]
    else: out = flow.tick_flow(policy,row['id'],board='default',runtime_factory=runtime)
    assert out['stage'] == 'prepare_execution' and out['execution_authorized'] is False
    current = read_state(policy,start['flow_key'])
    assert current['intent'] is None and current['admission']['plan_hash'] == plan.digest
    with kbc.connect() as conn:
        events = [dict(x) for x in conn.execute('SELECT * FROM task_events WHERE task_id=? AND kind=?',
                                               (row['id'],'fleet_controller_admitted'))]
        task = dict(conn.execute('SELECT * FROM tasks WHERE id=?',(row['id'],)).fetchone())
        assert len(events) == 1 and current['admission']['native_event'] == events[0]['id']
        if before_events:
            assert events == before_events and task == before_task
        assert task['status'] == 'blocked' and task['current_step_key'] == 'waiting_source'
        assert all(task[k] is None for k in ['claim_lock','current_run_id','worker_pid'])
        assert not conn.execute('SELECT 1 FROM task_runs WHERE task_id=?',(row['id'],)).fetchone()
        comments = conn.execute('SELECT * FROM task_comments WHERE task_id=? AND author=?',
                                (row['id'],'trusted-controller')).fetchall()
        assert len(comments) == 1
    with sqlite3.connect((Path(plan.data['state_root'])/'ledger.sqlite3').as_uri()+'?mode=ro',uri=True) as conn:
        records = conn.execute('SELECT state FROM plans WHERE hash=?',(plan.digest,)).fetchall()
        auth = conn.execute('SELECT event FROM authorizations WHERE plan=?',(plan.digest,)).fetchall()
        assert len(records) == len(auth) == 1
        registered = json.loads(records[0][0])
        assert registered['stage'] == 'waiting_source' and registered['intent'] is None
        assert registered['admission_event'] == events[0]['id']
        assert auth[0][0] == current['admission_request_event']



@pytest.mark.parametrize('tamper', ['payload', 'comment', 'duplicate', 'authorization', 'missing_intent', 'other_intent', 'actor'])
def test_admission_restart_rejects_changed_or_unowned_native_metadata(prepared,monkeypatch,tamper):
    from plugins.fleet_lifecycle.controller import Controller, Native, Ledger, Halt
    policy,row,*_=prepared
    start,plan,runtime=admission_wait(prepared,monkeypatch)
    with kbc.connect() as conn:
        decide_gate(conn,plan.data['gate']['task_id'],stage='push',decision='approve',
                    sha=plan.data['source_sha'],actor=policy['approval']['actor'],platform='slack')
    class ProcessLoss(BaseException):pass
    original=Native.admit
    def committed(self,*args,**kwargs):
        event=original(self,*args,**kwargs)
        with self.connect() as conn:assert conn.execute('SELECT id FROM task_events WHERE id=?',(event,)).fetchone()
        raise ProcessLoss()
    with monkeypatch.context() as m:
        m.setattr(Native,'admit',committed)
        with pytest.raises(ProcessLoss):flow.tick_flow(policy,row['id'],board='default',runtime_factory=runtime)
    state=read_state(policy,start['flow_key'])
    assert state['intent']=='controller_admission'
    root=Path(policy['installation']['profiles']['director']['home'])/'fleet-flows'
    if tamper in {'missing_intent','other_intent'}:
        state['intent']=None if tamper=='missing_intent' else 'unowned_action'
        with Ledger(root) as ledger:ledger.save(state['flow_key'],state)
    elif tamper=='authorization':
        with sqlite3.connect(Path(plan.data['state_root'])/'ledger.sqlite3') as conn:
            conn.execute('UPDATE authorizations SET event=event+10000 WHERE plan=?',(plan.digest,))
    else:
        with kbc.connect() as conn:
            event=conn.execute('SELECT id,payload FROM task_events WHERE task_id=? AND kind=?',
                               (row['id'],'fleet_controller_admitted')).fetchone()
            payload=json.loads(event['payload'])
            if tamper=='payload':
                payload['source_sha']='d'*40
                conn.execute('UPDATE task_events SET payload=? WHERE id=?',(canonical(payload).decode(),event['id']))
            elif tamper=='comment':
                conn.execute('UPDATE task_comments SET body=? WHERE id=?',('tampered scope',payload['plan_context_comment_id']))
            elif tamper=='duplicate':
                from hermes_cli import kanban_db as kb
                kb._append_event(conn,row['id'],'fleet_controller_admitted',payload)
            else:
                decision=conn.execute('SELECT id,payload FROM task_events WHERE task_id=? AND kind=? ORDER BY id DESC LIMIT 1',
                                      (plan.data['gate']['task_id'],'gate_decided')).fetchone()
                changed=json.loads(decision['payload']);changed['actor']='UOTHER'
                conn.execute('UPDATE task_events SET payload=? WHERE id=?',(canonical(changed).decode(),decision['id']))
            conn.commit()
    with kbc.connect() as conn:
        before=[dict(x) for x in conn.execute('SELECT * FROM task_events WHERE task_id=? AND kind=?',
                                             (row['id'],'fleet_controller_admitted'))]
        comments=[dict(x) for x in conn.execute('SELECT * FROM task_comments WHERE task_id=?',(row['id'],))]
    if tamper=='other_intent':
        out=flow.tick_flow(policy,row['id'],board='default',runtime_factory=runtime)
        assert out['stage']=='halted' and out['reason']=='flow_ambiguous_action'
    else:
        reason=('flow_approval_invalid' if tamper=='actor' else 'flow_admission_failed'
                if tamper in {'payload','comment','duplicate','authorization'} else 'identity_drift')
        with pytest.raises(Halt,match=reason):flow.tick_flow(policy,row['id'],board='default',runtime_factory=runtime)
        if tamper in {'payload','comment','duplicate','authorization'}:
            with sqlite3.connect(Path(plan.data['state_root'])/'ledger.sqlite3') as conn:
                failed=json.loads(conn.execute('SELECT state FROM plans WHERE hash=?',(plan.digest,)).fetchone()[0])
            assert failed['stage']=='halted' and failed['reason_code']=='admission_failed'
            assert failed['intent'] is None and failed['outbox']==[]
            # Public recovery emitted its actual native event; a later direct
            # admit/tick must remain halted instead of replaying a poisoned outbox.
            controller=Controller(plan,runtime(plan))
            assert controller.admit()==failed
            assert controller.tick()==failed
            assert controller.admit()==failed
            with kbc.connect() as conn:
                failures=[dict(x) for x in conn.execute(
                    'SELECT * FROM task_events WHERE task_id=? AND kind=?',
                    (row['id'],'fleet_controller_failed'))]
            assert len(failures)==1
            assert json.loads(failures[0]['payload'])=={
                'phase':'admit','reason_code':'admission_failed','plan_hash':plan.digest}
            assert failed['events']==[failures[0]['id']]
    with kbc.connect() as conn:
        assert [dict(x) for x in conn.execute('SELECT * FROM task_events WHERE task_id=? AND kind=?',
                                            (row['id'],'fleet_controller_admitted'))]==before
        assert [dict(x) for x in conn.execute('SELECT * FROM task_comments WHERE task_id=?',(row['id'],))]==comments
        assert not conn.execute('SELECT 1 FROM task_runs WHERE task_id=?',(row['id'],)).fetchone()
        task=conn.execute('SELECT * FROM tasks WHERE id=?',(row['id'],)).fetchone()
        assert all(task[k] is None for k in ['claim_lock','current_run_id','worker_pid'])
    assert 'admission' not in read_state(policy,start['flow_key'])
