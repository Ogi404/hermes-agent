"""Separate production authority over real disposable native gates; transports doubled."""
import copy
import importlib.util

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_human_gate import decide_gate, latest_gate
from plugins.fleet_lifecycle.controller import Ledger
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_lifecycle_controller import native_lifecycle as native_lifecycle, native_builder_handoff as native_builder_handoff
from tests.plugins.test_fleet_publication import ready as ready
from tests.plugins.test_fleet_merge_stage import setup as merge_setup, approve_merge
from tests.plugins.test_fleet_production_observation import snapshot


def module():
    assert importlib.util.find_spec('plugins.fleet_lifecycle.production') is not None, 'missing reusable separate production interlock'
    from plugins.fleet_lifecycle import production
    return production


def setup(ready, monkeypatch):
    module()
    recipe, observed = snapshot()
    recipe['production'].update(schema=1, mode='firebase_branch_auto', node_binary='/fixture/node',
        node_sha256='0'*64, sdk_root='/fixture/sdk', sdk_version='15.30.1',
        sdk_files={name:'0'*64 for name in ['package.json','lib/requireAuth.js','lib/gcp/apphosting.js',
            'lib/gcp/devConnect.js','lib/apiv2.js','lib/api.js']})
    ready[4]['production'] = recipe['production']
    bundle, git_world, merge_tick = merge_setup(ready, monkeypatch)
    controller, backend, state, root, release, prior_remote = bundle
    observed['repository']['cloneUri'] = 'https://github.com/'+release['repository']+'.git'
    observed['traffic']['rolloutPolicy']['codebaseBranch'] = release['target_branch']
    observed['serving']['sourceHash'] = controller.plan.data['base']
    observed['builds'][0]['sourceHash'] = controller.plan.data['base']
    assert merge_tick()['stage'] == 'awaiting_merge'
    approve_merge(bundle)
    for _ in range(3): merge_tick()
    assert state['stage'] == 'prepare_production'
    world = {'effects': [], 'target':controller.plan.data['base'], 'merged':False, 'observation':observed}
    class Remote:
        def inspect_source(self, registered):
            return {'target':world['target'],'branch':registered['head']}
        def verify_pr(self, *args, **kwargs): return prior_remote.verify_pr(*args,**kwargs)
        def publish_merge(self, artifact):
            world['effects'].append('target_push')
            if world.get('lose_before_send'): raise OSError('fixture uncertain send without visible target change')
            world.update(target=artifact['sha'],merged=True)
            if world.get('lose_push_reply'): raise OSError('fixture uncertain target push reply')
        def verify_merged(self, pr, head, body, artifact):
            assert world['merged'] and world['target'] == artifact['sha']
            return {'url':pr['url'],'merge_sha':artifact['sha'],'head':head,'state':'closed','merged':True}
    class Observer:
        def observe(self): return copy.deepcopy(world['observation'])
    class Stager:
        def inspect(self): return copy.deepcopy(git_world['artifact'])
    def tick():
        with Ledger(root) as ledger:
            return module().production_step(ledger,state,controller.plan,backend,release,
                publisher_factory=lambda *args:Remote(),observer_factory=lambda *args:Observer(),
                stager_factory=lambda *args:Stager())
    return bundle,world,tick


def approve_production(bundle, actor='UOWNER', platform='slack'):
    with kbc.connect() as conn:
        decide_gate(conn,bundle[2]['production_gate']['task_id'],stage='merge',decision='approve',
                    sha='e'*40,actor=actor,platform=platform)


def test_local_merge_approval_never_authorizes_auto_deploy_target_push(ready,monkeypatch):
    bundle,world,tick=setup(ready,monkeypatch)
    assert tick()['stage']=='awaiting_production'
    gate_id=bundle[2]['production_gate']['task_id']
    assert gate_id != bundle[2]['task_id']
    assert tick()['stage']=='awaiting_production' and world['effects']==[]
    with kbc.connect() as conn:
        gate=latest_gate(conn,gate_id,'merge')
        assert gate['request']['sha']=='e'*40 and 'PRODUCTION' in gate['request']['tests']
        assert gate['decision'] is None
        assert conn.execute('SELECT status FROM tasks WHERE id=?',(gate_id,)).fetchone()[0]=='blocked'


def test_production_consumes_exact_merge_once_publishes_and_observes_without_visual_completion(ready,monkeypatch):
    bundle,world,tick=setup(ready,monkeypatch)
    assert tick()['stage']=='awaiting_production'
    approve_production(bundle)
    assert tick()['stage']=='production_publish'
    assert tick()['stage']=='production_observe'
    assert tick()['stage']=='production_observe', 'old stable hosting cannot pass new source acceptance'
    world['observation']['serving']['sourceHash']='e'*40
    world['observation']['builds'][0]['sourceHash']='e'*40
    assert tick()['stage']=='awaiting_live_acceptance'
    assert tick()['stage']=='awaiting_live_acceptance'
    assert world['effects']==['target_push']
    with kbc.connect() as conn:
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',
            (bundle[2]['task_id'],'fleet_production_consumed')).fetchone()[0]==1
    assert bundle[2]['hosted']['live_acceptance']=='pending'


@pytest.mark.parametrize('actor,platform',[('UOTHER','slack'),('UOWNER','cli')])
def test_production_rejects_wrong_actor_or_transport_without_target_effect(ready,monkeypatch,actor,platform):
    bundle,world,tick=setup(ready,monkeypatch)
    assert tick()['stage']=='awaiting_production';approve_production(bundle,actor,platform)
    out=tick()
    assert out['stage']=='halted' and out['reason']=='production_approval_invalid'
    assert world['effects']==[]


def test_uncertain_committed_target_push_resumes_by_exact_readback_not_replay(ready,monkeypatch):
    bundle,world,tick=setup(ready,monkeypatch)
    assert tick()['stage']=='awaiting_production';approve_production(bundle)
    assert tick()['stage']=='production_publish';world['lose_push_reply']=True
    assert tick()['stage']=='production_publish'
    assert tick()['stage']=='production_observe' and world['effects']==['target_push']


def test_uncertain_target_without_visible_commit_escalates_after_bounded_readbacks_never_replays(ready,monkeypatch):
    bundle,world,tick=setup(ready,monkeypatch)
    assert tick()['stage']=='awaiting_production';approve_production(bundle)
    assert tick()['stage']=='production_publish'
    world['lose_before_send']=True
    assert tick()['stage']=='production_publish'
    for _ in range(3):out=tick()
    assert out['stage']=='production_attention_required'
    assert out['reason']=='production_target_push_uncertain'
    assert bundle[2]['intent']=='publish_production', 'retain possible spending evidence, never clear for retry'
    assert tick()['stage']=='production_attention_required', 'terminal attention must not consume or retry'
    assert world['effects']==['target_push']
    with kbc.connect() as conn:
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',
            (bundle[2]['task_id'],'fleet_production_consumed')).fetchone()[0]==1


def test_changed_native_production_consumption_prevents_target_push(ready,monkeypatch):
    bundle,world,tick=setup(ready,monkeypatch)
    assert tick()['stage']=='awaiting_production';approve_production(bundle)
    assert tick()['stage']=='production_publish'
    bundle[2]['production']['consumption_event']+=1000000
    out=tick()
    assert out['stage']=='halted' and out['reason']=='production_consumption_changed'
    assert world['effects']==[]
