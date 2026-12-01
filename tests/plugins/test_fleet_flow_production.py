"""Public/recurring native-to-hosting tracer; remote/model/hosting are doubles."""
import copy
from pathlib import Path

import pytest

from hermes_cli.kanban_human_gate import decide_gate
from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Ledger,Native
from plugins.fleet_lifecycle.runtime import Git
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_task_intake import source as source
from tests.plugins.test_fleet_task_staging import staging as staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held as base_held, declared_execution as declared_execution
from tests.plugins.test_fleet_source_session_supervision import running as running
from tests.plugins.test_fleet_flow_merge import held as merge_held
from tests.plugins.test_fleet_flow_ready import complete_ready, interrupt_committed_consumption
from tests.plugins.test_fleet_production_observation import snapshot


@pytest.fixture
def held(base_held):
    raw=merge_held.__wrapped__(base_held)
    recipe,_=snapshot()
    recipe['production'].update(schema=1,mode='firebase_branch_auto',node_binary='/fixture/node',node_sha256='0'*64,
        sdk_root='/fixture/sdk',sdk_version='15.30.1',sdk_files={name:'0'*64 for name in [
            'package.json','lib/requireAuth.js','lib/gcp/apphosting.js','lib/gcp/devConnect.js','lib/apiv2.js','lib/api.js']})
    raw[0]['projects'][0]['release']['production']=recipe['production']
    return raw


@pytest.mark.parametrize('driver',['direct','recurring'])
@pytest.mark.parametrize('outcome',['hosted','uncertain','signal'])
@pytest.mark.parametrize('interruption',[False,True])
def test_public_consumers_keep_production_separate_then_observe_exact_hosting_without_claiming_live_acceptance(running,prepared,monkeypatch,driver,outcome,interruption):
    policy,plan,state,runtime,world,tick=complete_ready(running,prepared,monkeypatch)
    assert tick()['stage']=='awaiting_merge'
    with Native(plan).connect(True) as conn:
        decide_gate(conn,state['task_id'],stage='merge',decision='approve',sha=world['branch'],
                    actor=plan.data['gate']['actor'],platform='slack')
    for _ in range(3):out=tick()
    assert out['stage']=='prepare_production'
    _,observed=snapshot()
    observed['serving']['sourceHash']=plan.data['base'];observed['builds'][0]['sourceHash']=plan.data['base']
    from plugins.fleet_lifecycle import production_firebase
    class Observer:
        def __init__(self,*args): pass
        def observe(self): return copy.deepcopy(observed)
    monkeypatch.setattr(production_firebase,'FirebaseObservation',Observer)
    original=Git.call
    world['target']=plan.data['base']
    def git_call(self,*args,**kwargs):
        if args[0]=='ls-remote':
            return (world['target']+'\trefs/heads/main\n'+world['branch']+'\trefs/heads/'+plan.data['branch']+'\n').encode()
        if args[0]=='push' and args[-1].endswith(':refs/heads/main'):
            world['effects'].append('target_push')
            if outcome=='uncertain':raise OSError('fixture uncertain target send')
            world['target']=args[-1].split(':')[0]
            world['pr'].update(state='closed',merged=True,merge_commit_sha=world['target'])
            if outcome=='signal':
                from plugins.fleet_lifecycle.controller import Halt
                raise Halt('interrupted_action')
            return b''
        return original(self,*args,**kwargs)
    monkeypatch.setattr(Git,'call',git_call)
    if driver=='recurring':
        actual=flow.tick_flow
        monkeypatch.setattr(flow,'tick_flow',lambda policy,task_id,*,board:actual(policy,task_id,board=board,runtime_factory=runtime))
    def advance():
        if driver=='direct':return tick()
        from plugins.fleet_lifecycle.flow_worker import worker_pass
        result=worker_pass(policy,max_steps=1)
        assert result['steps']==1,result
        assert result['flows'][0]['stage']!='halted',result
        return result['flows'][0]
    assert advance()['stage']=='awaiting_production'
    assert advance()['stage']=='awaiting_production'
    root=Path(policy['installation']['profiles']['director']['home'])/'fleet-flows'
    with Ledger(root) as ledger:current=ledger.load(state['flow_key'])
    merge=current['merge_artifact'];gate_id=current['production_gate']['task_id']
    assert world['effects']==['push','create_draft','ready'] and gate_id!=state['task_id']
    with Native(plan).connect(True) as conn:
        decide_gate(conn,gate_id,stage='merge',decision='approve',sha=merge['sha'],
                    actor=plan.data['gate']['actor'],platform='slack')
    committed = None
    if interruption:
        from plugins.fleet_lifecycle import production
        committed = interrupt_committed_consumption(monkeypatch, production, '_consume', advance,
            root, state, plan, world, 'awaiting_production', 'consume_production')
    assert advance()['stage']=='production_publish'
    if interruption:
        with Ledger(root) as ledger: resumed=ledger.load(state['flow_key'])
        assert resumed['production']['consumption_event']==committed
        with Native(plan).connect() as conn:
            events=conn.execute('SELECT id FROM task_events WHERE task_id=? AND kind=?',
                (state['task_id'],production.KIND)).fetchall()
        assert [row['id'] for row in events]==[committed]
        assert world['effects']==['push','create_draft','ready']
    if outcome=='uncertain':
        assert advance()['stage']=='production_publish'
        for _ in range(3):out=advance()
        assert out['stage']=='production_attention_required'
        assert out['reason']=='production_target_push_uncertain'
        assert tick()['stage']=='production_attention_required'
        with Ledger(root) as ledger:attention=ledger.load(state['flow_key'])
        assert attention['intent']=='publish_production' and attention['production_uncertain_readbacks']==3
        assert world['effects']==['push','create_draft','ready','target_push']
        return
    if outcome=='signal':
        from plugins.fleet_lifecycle.controller import Halt
        with pytest.raises(Halt,match='interrupted_action'):advance()
        with Ledger(root) as ledger:pending=ledger.load(state['flow_key'])
        assert pending['stage']=='production_publish' and pending['intent']=='publish_production'
        assert world['effects'].count('target_push')==1
    assert advance()['stage']=='production_observe'
    assert advance()['stage']=='production_observe'
    observed['serving']['sourceHash']=merge['sha'];observed['builds'][0]['sourceHash']=merge['sha']
    assert advance()['stage']=='awaiting_live_acceptance'
    assert world['effects']==['push','create_draft','ready','target_push']
    assert runtime(plan).git.call('rev-parse','HEAD').decode().strip()==world['branch']
    with Native(plan).connect() as conn:
        assert conn.execute('SELECT status FROM tasks WHERE id=?',(state['task_id'],)).fetchone()[0]=='review'
