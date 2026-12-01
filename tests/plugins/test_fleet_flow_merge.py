"""Real native/public/local-Git MERGE staging; no model or remote delivery."""
from pathlib import Path

import pytest

from hermes_cli.kanban_human_gate import decide_gate, latest_gate
from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Ledger, Native
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held as base_held, declared_execution
from tests.plugins.test_fleet_source_session_supervision import running as running
from tests.plugins.test_fleet_flow_ready import held as ready_held, complete_ready, interrupt_committed_consumption


@pytest.fixture
def held(base_held):
    raw = ready_held.__wrapped__(base_held)
    raw[0]['projects'][0]['release']['merge'] = {'schema': 1, 'mode': 'normal_git_no_ff'}
    return raw


@pytest.mark.parametrize('driver', ['direct', 'recurring'])
@pytest.mark.parametrize('interruption', [False, True])
def test_public_merge_approval_stages_exact_local_artifact_without_target_publication(running, prepared, monkeypatch, driver, interruption):
    policy, plan, state, runtime, world, tick = complete_ready(running, prepared, monkeypatch)
    assert tick()['stage'] == 'awaiting_merge'
    for _ in range(2): assert tick()['stage'] == 'awaiting_merge'
    assert world['effects'] == ['push', 'create_draft', 'ready']
    with Native(plan).connect(True) as conn:
        gate = latest_gate(conn, state['task_id'], 'merge')
        assert gate['request']['sha'] == world['branch'] and gate['decision'] is None
        decide_gate(conn, state['task_id'], stage='merge', decision='approve', sha=world['branch'],
                    actor=plan.data['gate']['actor'], platform='slack')
    if driver == 'recurring':
        actual = flow.tick_flow
        def controlled_tick(policy, task_id, *, board):
            return actual(policy, task_id, board=board, runtime_factory=runtime)
        monkeypatch.setattr(flow, 'tick_flow', controlled_tick)
    def advance():
        if driver == 'recurring':
            from plugins.fleet_lifecycle.flow_worker import worker_pass
            result = worker_pass(policy, max_steps=1)
            assert result['steps'] == 1, result
            return result['flows'][0]
        return tick()
    committed = None
    if interruption:
        from plugins.fleet_lifecycle import merge_stage
        root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
        committed = interrupt_committed_consumption(monkeypatch, merge_stage, 'consume', advance,
            root, state, plan, world, 'awaiting_merge', 'consume_merge')
    for _ in range(4):
        out = advance()
        if out['stage'] == 'prepare_production': break
    assert out['stage'] == 'prepare_production', out
    assert tick()['stage'] == 'prepare_production'
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    with Ledger(root) as ledger: current = ledger.load(state['flow_key'])
    artifact = current['merge_artifact']
    assert artifact['parents'] == [plan.data['base'], world['branch']]
    assert artifact['sha'] not in artifact['parents'] and Path(artifact['workspace']).is_dir()
    assert world['effects'] == ['push', 'create_draft', 'ready'], 'MERGE must not publish target or deploy'
    assert runtime(plan).git.call('rev-parse', 'HEAD').decode().strip() == world['branch']
    with Native(plan).connect() as conn:
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',
            (state['task_id'], 'fleet_merge_staging_consumed')).fetchone()[0] == 1

    if interruption:
        assert current['merge']['consumption_event'] == committed
