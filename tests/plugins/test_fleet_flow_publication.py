"""Wire publication into actual public tick and recurring caller; transport stub."""
from pathlib import Path

from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Ledger
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared_template
from tests.plugins.test_fleet_flow_execution_preparation import base_held as base_held, declared_execution
from tests.plugins.test_fleet_source_session import held
from tests.plugins.test_fleet_source_execution_authority import reviewed


def setup_publication(base_held, monkeypatch):
    raw = held.__wrapped__(base_held)
    recipe = {'schema': 1, 'repository': 'example/controller', 'target_branch': 'main',
              'gh_binary': '/fixture/gh', 'gh_sha256': 'b'*64}
    raw[0]['projects'][0]['release'] = recipe
    prepared = prepared_template.__wrapped__(raw)
    policy, plan, state = reviewed(prepared, monkeypatch)
    state.update(stage='awaiting_publication', intent=None)
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    with Ledger(root) as ledger: ledger.save(state['flow_key'], state)
    calls = []
    from plugins.fleet_lifecycle import publication
    def consumer(ledger, state, actual_plan, runtime, actual_recipe):
        assert actual_plan.digest == plan.digest and actual_recipe == recipe
        calls.append(state['task_id'])
        return flow.public_state(state)
    monkeypatch.setattr(publication, 'publication_step', consumer)
    # This stage-only fixture does not claim source verification, a native
    # publication grant, network/GitHub work or actual PR delivery.
    return policy, plan, state, prepared[3], calls


def test_public_tick_invokes_declared_publication_consumer(base_held, monkeypatch):
    policy, plan, state, runtime, calls = setup_publication(base_held, monkeypatch)
    out = flow.tick_flow(policy, state['task_id'], board='default', runtime_factory=runtime)
    assert out['stage'] == 'awaiting_publication' and calls == [state['task_id']]


def test_public_tick_rejects_ready_wait_without_recorded_publication(base_held, monkeypatch):
    # Legitimate repeated READY waiting is covered with complete native source,
    # Controller and publication state in test_fleet_flow_ready.py. A stage-only
    # synthetic state may no longer bypass the new READY authority validation.
    from plugins.fleet_lifecycle import publication
    actual_consumer = publication.publication_step
    policy, plan, state, runtime, calls = setup_publication(base_held, monkeypatch)
    monkeypatch.setattr(publication, 'publication_step', actual_consumer)
    state.update(stage='awaiting_ready', intent=None)
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    with Ledger(root) as ledger: ledger.save(state['flow_key'], state)
    out = flow.tick_flow(policy, state['task_id'], board='default', runtime_factory=runtime)
    assert out['stage'] == 'halted' and out['reason'] == 'ready_not_published'
    with Ledger(root) as ledger: persisted = ledger.load(state['flow_key'])
    assert persisted['stage'] == 'halted' and 'publication' not in persisted and calls == []


def test_recurring_worker_reaches_declared_publication_stage(base_held, monkeypatch):
    policy, plan, state, runtime, calls = setup_publication(base_held, monkeypatch)
    actual = flow.tick_flow
    def tick(policy, task_id, *, board):
        return actual(policy, task_id, board=board, runtime_factory=runtime)
    monkeypatch.setattr(flow, 'tick_flow', tick)
    from plugins.fleet_lifecycle.flow_worker import worker_pass
    out = worker_pass(policy, max_steps=1)
    assert out['steps'] == 1 and calls == [state['task_id']]
    assert out['flows'][0]['stage'] == 'awaiting_publication'
