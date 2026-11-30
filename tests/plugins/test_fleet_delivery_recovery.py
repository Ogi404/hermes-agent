"""Actual native reply-loss recovery and consumption tamper guards."""
import pytest

from hermes_cli import kanban_db_connect as kbc
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_lifecycle_controller import native_lifecycle as native_lifecycle, native_builder_handoff as native_builder_handoff
from tests.plugins.test_fleet_publication import ready as ready
from tests.plugins.test_fleet_delivery import setup,approve_live,module


@pytest.mark.parametrize('boundary',['gate_reply','reservation_reply','native_completion_reply'])
def test_owned_committed_reply_loss_resumes_without_duplicate_authority_or_completion(ready,monkeypatch,boundary):
    bundle,world,tick=setup(ready,monkeypatch)
    state=bundle[2]
    if boundary=='gate_reply':
        from hermes_cli import kanban_human_gate as gates
        original=gates.request_gate
        def lost(*args,**kwargs):
            value=original(*args,**kwargs)
            if kwargs.get('tests','').startswith('LIVE_ACCEPTANCE'):raise OSError('fixture committed gate reply lost')
            return value
        monkeypatch.setattr(gates,'request_gate',lost)
        assert tick()['stage']=='awaiting_live_acceptance'
        assert tick()['stage']=='awaiting_live_decision'
    else:assert tick()['stage']=='awaiting_live_decision'
    approve_live(bundle)
    if boundary=='reservation_reply':
        original=module()._reserve
        reservations=[]
        def lost(*args,**kwargs):
            value=original(*args,**kwargs);reservations.append(value)
            if len(reservations)==1:raise OSError('fixture committed reservation reply lost')
            return value
        monkeypatch.setattr(module(),'_reserve',lost)
        assert tick()['stage']=='awaiting_live_decision'
    assert tick()['stage']=='delivery_source'
    assert tick()['stage']=='delivery_native'
    if boundary=='native_completion_reply':
        from hermes_cli import kanban_db as kb
        original=kb.complete_task
        completions=[]
        def lost(*args,**kwargs):
            completions.append(True);value=original(*args,**kwargs)
            assert value is True
            raise OSError('fixture native completion committed before lost reply')
        monkeypatch.setattr(kb,'complete_task',lost)
        assert tick()['stage']=='delivery_native'
        assert tick()['stage']=='delivered' and completions==[True]
    else:assert tick()['stage']=='delivered'
    assert world['source_updates']==1
    with kbc.connect() as conn:
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',
            (state['task_id'],'fleet_live_acceptance_consumed')).fetchone()[0]==1
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',
            (state['task_id'],'completed')).fetchone()[0]==1


def test_changed_acceptance_consumption_stops_before_source_write(ready,monkeypatch):
    bundle,world,tick=setup(ready,monkeypatch)
    assert tick()['stage']=='awaiting_live_decision';approve_live(bundle)
    assert tick()['stage']=='delivery_source'
    bundle[2]['delivery']['consumption_event']+=1000000
    out=tick()
    assert out['stage']=='halted' and out['reason']=='delivery_consumption_changed'
    assert world['source_updates']==0



@pytest.mark.parametrize('case',['foreign_intent','completed_marker','source_changed','sqlite_schema_error'])
def test_pending_completion_refuses_stale_metadata_and_nontransient_errors(ready,monkeypatch,case):
    from hermes_cli import kanban_db as kb
    import sqlite3
    bundle,world,tick=setup(ready,monkeypatch)
    assert tick()['stage']=='awaiting_live_decision';approve_live(bundle)
    assert tick()['stage']=='delivery_source'
    assert tick()['stage']=='delivery_native'
    state=bundle[2]
    state['intent']='foreign' if case=='foreign_intent' else 'complete_native'
    if case=='completed_marker':
        with kbc.connect() as conn:
            kb._append_event(conn,state['task_id'],'completed',{'summary':module()._completion_text(state)})
            conn.commit()
    elif case=='source_changed':world['source']['title']='foreign source'
    calls=[]
    def forbidden(*args,**kwargs):
        calls.append(True)
        if case=='sqlite_schema_error':
            exc=sqlite3.OperationalError('fixture schema rejection')
            exc.sqlite_errorcode=sqlite3.SQLITE_ERROR
            raise exc
        raise AssertionError('completion must not be invoked on changed metadata')
    monkeypatch.setattr(kb,'complete_task',forbidden)
    out=tick()
    expected={'foreign_intent':'delivery_native_ambiguous','completed_marker':'delivery_native_changed',
              'source_changed':'delivery_source_changed','sqlite_schema_error':'delivery_failed'}[case]
    assert out['stage']=='halted' and out['reason']==expected
    assert len(calls)==(1 if case=='sqlite_schema_error' else 0) and world['source_updates']==1
    assert 'delivery_receipt' not in state
    with kbc.connect() as conn:
        assert conn.execute('SELECT status FROM tasks WHERE id=?',(state['task_id'],)).fetchone()[0]=='review'
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',
                            (state['task_id'],'completed')).fetchone()[0]==(1 if case=='completed_marker' else 0)
