"""Lost native gate replies must resume the exact owner request, never duplicate it."""
import pytest

from hermes_cli import kanban_db_connect as kbc
from plugins.fleet_lifecycle import flow,eligibility
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_task_intake import source as source
from tests.plugins.test_fleet_task_staging import staging as staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held as base_held,declared_execution as declared_execution
from tests.plugins.test_fleet_source_session import held as held
from tests.plugins.test_fleet_flow_source_execution import inputs
from tests.plugins.test_fleet_flow_eligibility import reviewed


@pytest.mark.parametrize('phase',['eligibility','execution'])
@pytest.mark.parametrize('boundary',['carrier_reply','request_reply'])
def test_public_flow_reconciles_exact_committed_native_gate_without_repeating_request_or_running_source(request,monkeypatch,phase,boundary):
    if phase=='execution':
        prepared=request.getfixturevalue('prepared')
        policy,plan,state,runtime=inputs(prepared,monkeypatch)
        task_id=plan.data['task_id'];board=plan.data['board']
        from plugins.fleet_lifecycle import flow_source
        owner=flow_source;function='_gate_card'
        expected='awaiting_execution'
    else:
        held_data=request.getfixturevalue('held')
        policy,row,proposal,git,runtime,*_=held_data
        reviewed(held_data)
        task_id=row['id'];board='default'
        owner=eligibility;function='_gate'
        expected='awaiting_eligibility'
    calls=[]
    if boundary=='carrier_reply':
        original=getattr(owner,function)
        def lost(*args,**kwargs):
            value=original(*args,**kwargs);calls.append(value)
            if len(calls)==1:raise OSError('fixture lost committed carrier reply')
            return value
        monkeypatch.setattr(owner,function,lost)
    else:
        from hermes_cli import kanban_human_gate as gates
        original=gates.request_gate
        def lost(*args,**kwargs):
            value=original(*args,**kwargs);calls.append(value)
            if len(calls)==1:raise OSError('fixture lost committed request reply')
            return value
        monkeypatch.setattr(gates,'request_gate',lost)
    try:first=flow.tick_flow(policy,task_id,board=board,runtime_factory=runtime)
    except OSError:first={'stage':'reply_lost_in_old_caller'}
    out=flow.tick_flow(policy,task_id,board=board,runtime_factory=runtime)
    assert out['stage']==expected,(first,out)
    assert flow.tick_flow(policy,task_id,board=board,runtime_factory=runtime)['stage']==expected
    if boundary=='request_reply':assert len(calls)==1
    with kbc.connect() as conn:
        row=conn.execute('SELECT status,claim_lock,current_run_id,worker_pid FROM tasks WHERE id=?',(task_id,)).fetchone()
        assert row['status']=='blocked' and row['claim_lock'] is None and row['current_run_id'] is None and row['worker_pid'] is None
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()
        assert not conn.execute("SELECT 1 FROM task_events WHERE kind='fleet_source_execution_consumed'").fetchone()
        # Unique keyed carrier; one request on the resumed carrier, no new authority.
        prefix='fleet-source-execution:' if phase=='execution' else 'fleet-eligibility:'
        cards=conn.execute('SELECT id FROM tasks WHERE idempotency_key LIKE ?', (prefix+'%',)).fetchall()
        assert len(cards)==1
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='gate_requested'",(cards[0]['id'],)).fetchone()[0]==1
