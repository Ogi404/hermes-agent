"""Actual public/native delivery after the existing full hosting tracer.

Real local Git/native schemas/gates/ledgers/default transport/publisher parsing;
model, process, verification/review, cloud/GitHub/Linear boundaries are doubles.
"""
import copy
from pathlib import Path

import pytest

from hermes_cli.kanban_contract_guard import _extract_contract, _contract_hash
from hermes_cli.kanban_human_gate import decide_gate
from plugins.fleet_lifecycle import flow,brief,held_brief
from plugins.fleet_lifecycle.controller import Ledger,Native
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_task_intake import source as source
from tests.plugins.test_fleet_task_staging import staging as staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held as base_held, declared_execution as declared_execution
from tests.plugins.test_fleet_source_session_supervision import running as running
from tests.plugins.test_fleet_flow_production import held as production_held
from tests.plugins.test_fleet_flow_production import test_public_consumers_keep_production_separate_then_observe_exact_hosting_without_claiming_live_acceptance as hosting_tracer


@pytest.fixture
def held(base_held):
    raw=production_held.__wrapped__(base_held)
    raw[0]['projects'][0]['release']['delivery']={'schema':1,'mode':'owner_live_then_linear','completed_state':'Done'}
    return raw


@pytest.mark.parametrize('driver',['direct','recurring'])
def test_default_public_delivery_closes_only_after_owner_live_decision_with_verified_linear_and_native_readback(running,prepared,monkeypatch,driver,completion_fault=None,read_fault=None,write_fault=None):
    # Reuse the unchanged complete public-hosting tracer, including its real
    # assertion chain. It installs only the declared external boundary doubles.
    hosting_tracer(running,prepared,monkeypatch,'direct','hosted',interruption=False)
    plan,state,_=running;policy,runtime=prepared[0],prepared[3]
    root=Path(policy['installation']['profiles']['director']['home'])/'fleet-flows'
    with Ledger(root) as ledger:current=ledger.load(state['flow_key'])
    assert current['stage']=='awaiting_live_acceptance'
    with Native(plan).connect() as conn:
        row=dict(conn.execute('SELECT * FROM tasks WHERE id=?',(state['task_id'],)).fetchone())
    contract,error=_extract_contract(row['body']);assert error is None
    detail={target:contract[key] for target,key in {'id':'issue_id','uuid':'linear_id','title':'title','description':'description',
        'status':'status','url':'url','labels':'labels','relations':'relations','updatedAt':'source_updated_at'}.items()}
    detail.update(statusType='unstarted',completedAt=None,projectId='fixture-project',teamId='fixture-team')
    rpc=[]
    from tools import mcp_tool_discovery,mcp_tool_lifecycle
    monkeypatch.setattr(mcp_tool_discovery,'discover_mcp_tools',lambda **kw:[])
    monkeypatch.setattr(mcp_tool_lifecycle,'shutdown_mcp_servers',lambda:None)
    def call(name,args):
        rpc.append((name,copy.deepcopy(args)))
        if name=='get_issue':return copy.deepcopy(detail)
        assert name=='save_issue' and args=={'id':contract['linear_id'],'state':'Done'}
        detail.update(status='Done',statusType='completed',updatedAt='2026-11-25T11:20:00Z',completedAt='2026-11-25T11:20:00Z')
        return {'id':contract['issue_id']}
    monkeypatch.setattr(brief,'_linear_call',call)
    normalization_calls=[]
    def normalize(home,policy,slug,board,raw):
        normalization_calls.append(True)
        value=copy.deepcopy(contract);value.update(status=raw['status'],source_updated_at=raw['updatedAt'],
            fetched_at='fresh-producer-observation-'+str(len(normalization_calls)))
        value['contract_sha256']=_contract_hash(value)
        return value
    monkeypatch.setattr(held_brief,'normalize_installed_source',normalize)
    actual=flow.tick_flow
    if driver=='recurring':
        monkeypatch.setattr(flow,'tick_flow',lambda p,task_id,*,board:actual(p,task_id,board=board,runtime_factory=runtime))
    def advance():
        if driver=='direct':return actual(policy,state['task_id'],board='default',runtime_factory=runtime)
        from plugins.fleet_lifecycle.flow_worker import worker_pass
        result=worker_pass(policy,max_steps=1)
        assert result['steps']==1,result
        return result['flows'][0]
    if read_fault is not None:read_fault(advance,root,state,plan,rpc)
    assert advance()['stage']=='awaiting_live_decision'
    assert advance()['stage']=='awaiting_live_decision'
    assert not any(name=='save_issue' for name,args in rpc)
    with Ledger(root) as ledger:current=ledger.load(state['flow_key'])
    with Native(plan).connect(True) as conn:
        decide_gate(conn,current['delivery_gate']['task_id'],stage='merge',decision='approve',sha=current['merge_artifact']['sha'],
                    actor=plan.data['gate']['actor'],platform='slack')
    assert advance()['stage']=='delivery_source'
    if write_fault is not None:write_fault(advance,root,state,plan,rpc,detail)
    else:assert advance()['stage']=='delivery_native'
    if completion_fault is not None:
        completion_fault(advance,root,state,plan,rpc)
        assert actual(policy,state['task_id'],board='default',runtime_factory=runtime)['stage']=='delivered'
    else:assert advance()['stage']=='delivered'
    assert actual(policy,state['task_id'],board='default',runtime_factory=runtime)['stage']=='delivered'
    assert sum(name=='save_issue' for name,args in rpc)==1
    with Native(plan).connect() as conn:
        assert conn.execute('SELECT status FROM tasks WHERE id=?',(state['task_id'],)).fetchone()[0]=='done'



@pytest.mark.parametrize('driver',['direct','recurring'])
@pytest.mark.parametrize('fault',['oserror','busy','signal'])
def test_public_native_completion_resumes_definite_noncompletion_once(running,prepared,monkeypatch,driver,fault):
    import sqlite3
    from hermes_cli import kanban_db as kb
    from plugins.fleet_lifecycle.controller import Halt
    calls=[]
    def inject(advance,root,state,plan,rpc):
        original=kb.complete_task
        def fail_once(*args,**kwargs):
            calls.append(True)
            if len(calls)==1:
                if fault=='signal':raise Halt('interrupted_action')
                if fault=='busy':
                    exc=sqlite3.OperationalError('fixture busy before native write')
                    exc.sqlite_errorcode=sqlite3.SQLITE_BUSY
                    raise exc
                raise OSError('fixture before native completion write')
            return original(*args,**kwargs)
        with monkeypatch.context() as m:
            m.setattr(kb,'complete_task',fail_once)
            if fault=='signal':
                with pytest.raises(Halt,match='interrupted_action'):advance()
            else:
                out=advance()
                if fault!='signal':assert out['stage']=='delivery_native'
            with Ledger(root) as ledger:saved=ledger.load(state['flow_key'])
            assert saved['stage']=='delivery_native' and saved['intent']=='complete_native'
            with Native(plan).connect() as conn:
                assert conn.execute('SELECT status FROM tasks WHERE id=?',(state['task_id'],)).fetchone()[0]=='review'
                assert not conn.execute('SELECT 1 FROM task_events WHERE task_id=? AND kind=?',(state['task_id'],'completed')).fetchone()
            assert advance()['stage']=='delivered'
        assert len(calls)==2 and sum(name=='save_issue' for name,args in rpc)==1
    test_default_public_delivery_closes_only_after_owner_live_decision_with_verified_linear_and_native_readback(
        running,prepared,monkeypatch,driver,completion_fault=inject)
    plan,state,_=running
    with Native(plan).connect() as conn:
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',(state['task_id'],'completed')).fetchone()[0]==1
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',(state['task_id'],'fleet_live_acceptance_consumed')).fetchone()[0]==1


@pytest.mark.parametrize('driver',['direct','recurring'])
def test_public_default_tracker_read_failure_is_resumable_without_source_write(running,prepared,monkeypatch,driver):
    def inject(advance,root,state,plan,rpc):
        def unavailable(name,args):
            assert name=='get_issue'
            raise RuntimeError('fixture RPC read unavailable')
        with monkeypatch.context() as m:
            m.setattr(brief,'_linear_call',unavailable)
            assert advance()['stage']=='awaiting_live_acceptance'
        with Ledger(root) as ledger:saved=ledger.load(state['flow_key'])
        assert saved['stage']=='awaiting_live_acceptance' and saved['delivery_error']=='OSError'
        assert not any(name=='save_issue' for name,args in rpc)
    test_default_public_delivery_closes_only_after_owner_live_decision_with_verified_linear_and_native_readback(
        running,prepared,monkeypatch,driver,read_fault=inject)


@pytest.mark.parametrize('driver',['direct','recurring'])
def test_public_tracker_write_signal_propagates_then_reconciles_without_second_update(running,prepared,monkeypatch,driver):
    from plugins.fleet_lifecycle.controller import Halt
    def inject(advance,root,state,plan,rpc,detail):
        original=brief._linear_call
        def interrupted(name,args):
            value=original(name,args)
            if name=='save_issue':
                assert detail['status']=='Done'
                raise Halt('interrupted_action')
            return value
        with monkeypatch.context() as m:
            m.setattr(brief,'_linear_call',interrupted)
            with pytest.raises(Halt,match='interrupted_action'):advance()
        with Ledger(root) as ledger:pending=ledger.load(state['flow_key'])
        assert pending['stage']=='delivery_source' and pending['intent']=='close_source'
        assert sum(name=='save_issue' for name,args in rpc)==1
        assert advance()['stage']=='delivery_native'
        assert sum(name=='save_issue' for name,args in rpc)==1
    test_default_public_delivery_closes_only_after_owner_live_decision_with_verified_linear_and_native_readback(
        running,prepared,monkeypatch,driver,write_fault=inject)
