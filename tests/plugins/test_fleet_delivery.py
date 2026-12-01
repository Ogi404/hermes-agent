"""Live-owner acceptance and closure; native state real, remote boundaries doubled."""
import copy
import importlib.util

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_contract_guard import _extract_contract, _contract_hash
from hermes_cli.kanban_human_gate import decide_gate, latest_gate
from plugins.fleet_lifecycle.controller import Ledger
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_lifecycle_controller import native_lifecycle as native_lifecycle, native_builder_handoff as native_builder_handoff
from tests.plugins.test_fleet_publication import ready as ready
from tests.plugins.test_fleet_production import setup as production_setup, approve_production


def module():
    assert importlib.util.find_spec('plugins.fleet_lifecycle.delivery') is not None, 'missing reusable owner-live acceptance and verified closure'
    from plugins.fleet_lifecycle import delivery
    return delivery


def setup(ready,monkeypatch):
    module()
    ready[4]['delivery']={'schema':1,'mode':'owner_live_then_linear','completed_state':'Done'}
    bundle,world,prod_tick=production_setup(ready,monkeypatch)
    controller,backend,state,root,recipe,remote=bundle
    assert prod_tick()['stage']=='awaiting_production';approve_production(bundle)
    assert prod_tick()['stage']=='production_publish'
    assert prod_tick()['stage']=='production_observe'
    world['observation']['serving']['sourceHash']='e'*40
    world['observation']['builds'][0]['sourceHash']='e'*40
    assert prod_tick()['stage']=='awaiting_live_acceptance'
    with kbc.connect() as conn:
        row=dict(conn.execute('SELECT * FROM tasks WHERE id=?',(state['task_id'],)).fetchone())
    contract,error=_extract_contract(row['body']);assert error is None
    detail={target:contract[key] for target,key in {'id':'issue_id','uuid':'linear_id','title':'title','description':'description',
        'status':'status','url':'url','labels':'labels','relations':'relations','updatedAt':'source_updated_at'}.items()}
    detail.update(statusType='unstarted',completedAt=None,projectId='fixture-project',teamId='fixture-team')
    world.update(source=copy.deepcopy(detail),source_updates=0)
    class Source:
        def inspect(self):
            normalized=copy.deepcopy(contract)
            normalized.update(status=world['source']['status'],source_updated_at=world['source']['updatedAt'])
            normalized['contract_sha256']=_contract_hash(normalized)
            return {'detail':copy.deepcopy(world['source']),'normalized':normalized}
        def complete(self):
            world['source_updates']+=1
            world['source'].update(status='Done',statusType='completed',updatedAt='2026-11-25T11:10:00Z',completedAt='2026-11-25T11:10:00Z')
            if world.get('lose_source_reply'):raise OSError('fixture lost committed source reply')
    class Remote:
        def inspect_source(self,registered):return {'target':world['target'],'branch':registered['head']}
        def verify_merged(self,*args):return copy.deepcopy(state['production_publication'])
    class Observer:
        def observe(self):return copy.deepcopy(world['observation'])
    class Stager:
        def inspect(self):return copy.deepcopy(state['merge_artifact'])
    def tick():
        with Ledger(root) as ledger:
            return module().delivery_step(ledger,state,controller.plan,backend,recipe,policy={},
                source_factory=lambda *args:Source(),publisher_factory=lambda *args:Remote(),
                observer_factory=lambda *args:Observer(),stager_factory=lambda *args:Stager())
    return bundle,world,tick


def approve_live(bundle,actor='UOWNER',platform='slack'):
    with kbc.connect() as conn:
        decide_gate(conn,bundle[2]['delivery_gate']['task_id'],stage='merge',decision='approve',sha='e'*40,
                    actor=actor,platform=platform)


def test_hosting_alone_never_closes_source_or_native_task_without_distinct_live_owner_decision(ready,monkeypatch):
    bundle,world,tick=setup(ready,monkeypatch)
    assert tick()['stage']=='awaiting_live_decision'
    assert tick()['stage']=='awaiting_live_decision'
    with kbc.connect() as conn:
        gate=latest_gate(conn,bundle[2]['delivery_gate']['task_id'],'merge')
        assert gate['request']['sha']=='e'*40 and 'LIVE_ACCEPTANCE' in gate['request']['tests']
        assert gate['decision'] is None and bundle[2]['delivery_gate']['task_id']!=bundle[2]['production_gate']['task_id']
        assert conn.execute('SELECT status FROM tasks WHERE id=?',(bundle[2]['task_id'],)).fetchone()[0]=='review'
    assert world['source_updates']==0


def test_exact_live_owner_acceptance_closes_source_then_native_with_evidence_once(ready,monkeypatch):
    bundle,world,tick=setup(ready,monkeypatch)
    assert tick()['stage']=='awaiting_live_decision';approve_live(bundle)
    assert tick()['stage']=='delivery_source'
    assert tick()['stage']=='delivery_native'
    assert world['source_updates']==1
    assert tick()['stage']=='delivered'
    assert tick()['stage']=='delivered'
    assert world['source_updates']==1 and world['effects']==['target_push']
    with kbc.connect() as conn:
        assert conn.execute('SELECT status FROM tasks WHERE id=?',(bundle[2]['task_id'],)).fetchone()[0]=='done'
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',
            (bundle[2]['task_id'],'fleet_live_acceptance_consumed')).fetchone()[0]==1
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',
            (bundle[2]['task_id'],'completed')).fetchone()[0]==1
    assert bundle[2]['delivery_receipt']['source_status']=='Done'
    assert bundle[2]['delivery_receipt']['notification']=='native_completed_event_queued_not_delivery_confirmation'


@pytest.mark.parametrize('actor,platform',[('UOTHER','slack'),('UOWNER','cli')])
def test_wrong_live_actor_or_transport_cannot_close_anything(ready,monkeypatch,actor,platform):
    bundle,world,tick=setup(ready,monkeypatch)
    assert tick()['stage']=='awaiting_live_decision';approve_live(bundle,actor,platform)
    out=tick()
    assert out['stage']=='halted' and out['reason']=='delivery_approval_invalid'
    assert world['source_updates']==0


def test_committed_source_reply_loss_reconciles_without_another_source_write(ready,monkeypatch):
    bundle,world,tick=setup(ready,monkeypatch)
    assert tick()['stage']=='awaiting_live_decision';approve_live(bundle)
    assert tick()['stage']=='delivery_source'
    world['lose_source_reply']=True
    assert tick()['stage']=='delivery_source'
    assert tick()['stage']=='delivery_native' and world['source_updates']==1
    assert tick()['stage']=='delivered'


def test_changed_hosted_source_before_acceptance_prevents_source_close(ready,monkeypatch):
    bundle,world,tick=setup(ready,monkeypatch)
    assert tick()['stage']=='awaiting_live_decision';approve_live(bundle)
    world['observation']['serving']['sourceHash']='0'*40
    out=tick()
    assert out['stage']=='halted' and out['reason']=='delivery_hosted_changed'
    assert world['source_updates']==0
