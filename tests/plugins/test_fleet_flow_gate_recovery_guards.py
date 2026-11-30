"""Recovered native carriers reject changed scope or notification routes."""
import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as notify
from plugins.fleet_lifecycle import flow,eligibility
from plugins.fleet_lifecycle.controller import Halt
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_task_intake import source as source
from tests.plugins.test_fleet_task_staging import staging as staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging
from tests.plugins.test_fleet_held_eligibility_preparation import held as held
from tests.plugins.test_fleet_flow_eligibility import reviewed


@pytest.mark.parametrize('change',['body','extra_route'])
def test_committed_carrier_is_not_adopted_after_scope_or_route_tampering(held,monkeypatch,change):
    policy,row,proposal,git,runtime,*_=held
    reviewed(held)
    original=eligibility._gate;calls=[]
    def lost(*args,**kwargs):
        value=original(*args,**kwargs);calls.append(value)
        if len(calls)==1:raise OSError('fixture committed carrier response lost')
        return value
    monkeypatch.setattr(eligibility,'_gate',lost)
    assert flow.tick_flow(policy,row['id'],board='default',runtime_factory=runtime)['stage']=='prepare_eligibility'
    gate_id=calls[0][0]
    with kbc.connect() as conn:
        if change=='body':
            conn.execute('UPDATE tasks SET body=? WHERE id=?',('foreign scope',gate_id));conn.commit()
        else:
            route=policy['installation']['profiles']['director']
            notify.add_notify_sub(conn,task_id=gate_id,platform='slack',chat_id='CFOREIGN',chat_type='channel',
                notifier_profile=route['name'],delivery_mode='notify',delivery_metadata={'slack_team_id':'TFOREIGN'})
    with pytest.raises(Halt,match='flow_gate_carrier_changed'):
        flow.tick_flow(policy,row['id'],board='default',runtime_factory=runtime)
    with kbc.connect() as conn:
        assert not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='gate_requested'",(gate_id,)).fetchone()
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()
        assert dict(conn.execute('SELECT * FROM tasks WHERE id=?',(row['id'],)).fetchone())==row
