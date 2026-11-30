"""Admission request lost-reply boundary uses actual native metadata, no admission."""
from pathlib import Path

from hermes_cli import kanban_db_connect as kbc
from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import canonical,digest
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_task_intake import source as source
from tests.plugins.test_fleet_task_staging import staging as staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging
from tests.plugins.test_fleet_held_eligibility_preparation import held as held
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_staging import eligible
from tests.plugins.test_fleet_flow_scope_review import read_state


def test_owned_admission_request_reply_loss_does_not_repeat_request_or_consume_admission(prepared,monkeypatch):
    policy,row,proposal,runtime,*_=prepared
    start=eligible(prepared,monkeypatch)
    assert flow.tick_flow(policy,row['id'],board='default',runtime_factory=runtime)['stage']=='admission_scope_review'
    class Reviewer:
        def __init__(self,rt):pass
        def review(self,envelope,state):
            return {**envelope['binding'],'verdict':'APPROVE','findings':[],
                'usage':{'prompt_tokens':1,'completion_tokens':1,'total_tokens':2},'receipt_hash':digest(canonical(envelope))}
    assert flow.tick_flow(policy,row['id'],board='default',runtime_factory=runtime,reviewer_factory=Reviewer)['stage']=='request_admission'
    from hermes_cli import kanban_human_gate as gates
    original=gates.request_gate;calls=[]
    def lost(*args,**kwargs):
        value=original(*args,**kwargs);calls.append(value)
        if len(calls)==1:raise OSError('fixture committed admission request reply lost')
        return value
    monkeypatch.setattr(gates,'request_gate',lost)
    assert flow.tick_flow(policy,row['id'],board='default',runtime_factory=runtime)['stage']=='request_admission'
    out=flow.tick_flow(policy,row['id'],board='default',runtime_factory=runtime)
    assert out['stage']=='awaiting_admission' and len(calls)==1
    current=read_state(policy,start['flow_key'])
    assert current['intent'] is None
    with kbc.connect() as conn:
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='gate_requested'",
            (current['staged_plan']['gate']['task_id'],)).fetchone()[0]==1
        assert not conn.execute("SELECT 1 FROM task_events WHERE kind='fleet_controller_admitted'").fetchone()
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()
    assert Path(row['workspace_path']).is_dir()
