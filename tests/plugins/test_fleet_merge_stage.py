"""MERGE staging uses disposable native authorities; Git/remote are doubles."""
import copy
import importlib.util

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_human_gate import decide_gate, latest_gate
from plugins.fleet_lifecycle.controller import Ledger
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_lifecycle_controller import native_lifecycle, native_builder_handoff
from tests.plugins.test_fleet_publication import ready as ready
from tests.plugins.test_fleet_ready import prepared, ready_effect_boundary, tick as ready_tick


def module():
    assert importlib.util.find_spec('plugins.fleet_lifecycle.merge_stage') is not None, 'missing reusable separately gated MERGE staging'
    from plugins.fleet_lifecycle import merge_stage
    return merge_stage


def setup(ready, monkeypatch):
    # Declare the release option before any publication reservation is made.
    ready[4]['merge'] = {'schema': 1, 'mode': 'normal_git_no_ff'}
    module()
    bundle = prepared(ready)
    controller, backend, state, root, recipe, remote = bundle
    ready_effect_boundary(bundle, monkeypatch)
    with kbc.connect() as conn:
        decide_gate(conn, state['task_id'], stage='ready', decision='approve',
                    sha='f'*40, actor='UOWNER', platform='slack')
    assert ready_tick(bundle)['stage'] == 'ready_apply'
    assert ready_tick(bundle)['stage'] == 'prepare_merge'
    world = {'artifact': None, 'effects': []}
    class Stager:
        def __init__(self, plan, runtime, registered): self.registered = registered
        def inspect(self): return copy.deepcopy(world['artifact'])
        def create(self):
            world['effects'].append('create_workspace')
            world['artifact'] = {'state': 'workspace', 'head': controller.plan.data['base']}
            if world.get('lose_create_reply'): raise OSError('fixture lost worktree creation reply')
        def stage(self):
            world['effects'].append('stage_merge')
            world['artifact'] = {'state': 'merged', 'sha': 'e'*40, 'head': 'f'*40,
                'base': controller.plan.data['base'], 'parents': [controller.plan.data['base'], 'f'*40],
                'tree': 'a'*40, 'diff_hash': self.registered['snapshot']['diff_hash']}
            if world.get('lose_stage_reply'): raise OSError('fixture lost committed merge reply')
    def tick():
        with Ledger(root) as ledger:
            return module().merge_step(ledger, state, controller.plan, backend, recipe,
                publisher_factory=lambda *args: remote, stager_factory=Stager)
    return bundle, world, tick


def approve_merge(bundle):
    with kbc.connect() as conn:
        decide_gate(conn, bundle[2]['task_id'], stage='merge', decision='approve',
                    sha='f'*40, actor='UOWNER', platform='slack')


def test_merge_waits_at_its_own_exact_source_head_request_without_git_work(ready, monkeypatch):
    bundle, world, tick = setup(ready, monkeypatch)
    assert tick()['stage'] == 'awaiting_merge'
    assert tick()['stage'] == 'awaiting_merge' and world['effects'] == []
    with kbc.connect() as conn:
        gate = latest_gate(conn, bundle[2]['task_id'], 'merge')
    assert gate['request']['sha'] == 'f'*40 and gate['request']['pr_url'] == bundle[-1].pr['url']
    assert 'STAGING_ONLY' in gate['request']['tests'] and 'PRODUCTION' in gate['request']['tests']
    assert gate['decision'] is None and bundle[-1].effects == ['push', 'create_draft', 'ready']


def test_merge_consumes_separate_approval_stages_locally_and_stops_before_production(ready, monkeypatch):
    bundle, world, tick = setup(ready, monkeypatch)
    assert tick()['stage'] == 'awaiting_merge'
    approve_merge(bundle)
    for _ in range(4):
        out = tick()
        if out['stage'] == 'prepare_production': break
    assert out['stage'] == 'prepare_production' and world['effects'] == ['create_workspace', 'stage_merge']
    assert tick()['stage'] == 'prepare_production' and world['effects'].count('stage_merge') == 1
    assert bundle[-1].effects == ['push', 'create_draft', 'ready'], 'MERGE cannot publish source or deploy'
    assert bundle[2]['merge_artifact']['sha'] == 'e'*40
    with kbc.connect() as conn:
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',
            (bundle[2]['task_id'], 'fleet_merge_staging_consumed')).fetchone()[0] == 1


@pytest.mark.parametrize('boundary', ['request_reply', 'create_reply', 'stage_reply'])
def test_merge_reconciles_its_own_committed_request_or_staged_artifact_without_replay(ready, monkeypatch, boundary):
    bundle, world, tick = setup(ready, monkeypatch)
    if boundary == 'request_reply':
        from hermes_cli import kanban_human_gate as gates
        original = gates.request_gate
        def lost(*args, **kwargs):
            result = original(*args, **kwargs)
            if kwargs.get('stage') == 'merge': raise OSError('fixture lost committed gate reply')
            return result
        monkeypatch.setattr(gates, 'request_gate', lost)
        assert tick()['stage'] == 'prepare_merge'
        assert tick()['stage'] == 'awaiting_merge'
        assert world['effects'] == []
    else:
        assert tick()['stage'] == 'awaiting_merge'
        approve_merge(bundle)
        assert tick()['stage'] == 'merge_workspace'
        if boundary == 'create_reply':
            world['lose_create_reply'] = True
            assert tick()['stage'] == 'merge_workspace'
            assert tick()['stage'] == 'merge_stage'
        else:
            assert tick()['stage'] == 'merge_stage'
            # Lose the mechanical merge reply before the private completion save.
            world['lose_stage_reply'] = True
            assert tick()['stage'] == 'merge_stage'
        assert tick()['stage'] == 'prepare_production'
        assert world['effects'] == ['create_workspace', 'stage_merge']


@pytest.mark.parametrize('actor,platform', [('UOTHER', 'slack'), ('UOWNER', 'cli')])
def test_merge_rejects_wrong_actor_or_transport_without_local_git_effect(ready, monkeypatch, actor, platform):
    bundle, world, tick = setup(ready, monkeypatch)
    assert tick()['stage'] == 'awaiting_merge'
    with kbc.connect() as conn:
        decide_gate(conn, bundle[2]['task_id'], stage='merge', decision='approve',
                    sha='f'*40, actor=actor, platform=platform)
    out = tick()
    assert out['stage'] == 'halted' and out['reason'] == 'merge_approval_invalid'
    assert world['effects'] == []


def test_merge_rechecks_consumption_event_before_creating_worktree(ready, monkeypatch):
    bundle, world, tick = setup(ready, monkeypatch)
    assert tick()['stage'] == 'awaiting_merge'
    approve_merge(bundle)
    assert tick()['stage'] == 'merge_workspace'
    bundle[2]['merge']['consumption_event'] += 1000000
    out = tick()
    assert out['stage'] == 'halted' and out['reason'] == 'merge_consumption_changed'
    assert world['effects'] == []
