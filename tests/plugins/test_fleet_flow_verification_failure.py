"""Trusted Controller failure must remain visible in the enrolled flow."""
from pathlib import Path

from plugins.fleet_lifecycle.controller import Halt, Ledger
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held, declared_execution
from tests.plugins.test_fleet_source_session import held
from tests.plugins.test_fleet_source_session_supervision import running as running, finish_native
from tests.plugins.test_fleet_flow_source_execution import tick


def test_actual_controller_verification_failure_preserves_native_reason_in_public_flow(running, prepared, monkeypatch):
    plan, state, saved = running
    policy, runtime = prepared[0], prepared[3]
    for relative in plan.data['candidate_paths']:
        path = Path(plan.data['workspace']) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('VALUE = 2\n')
    finish_native(plan, state)
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    with Ledger(root) as ledger: ledger.save(state['flow_key'], state)
    from plugins.fleet_lifecycle import source_session
    monkeypatch.setattr(source_session, 'scope_finished', lambda plan, owned: True)
    assert tick(policy, plan, runtime)['stage'] == 'continue_verification'
    from plugins.fleet_lifecycle.runtime import Runtime
    monkeypatch.setattr(runtime, 'snapshot', Runtime.snapshot, raising=False)
    monkeypatch.setattr(runtime, 'unchanged', Runtime.unchanged, raising=False)
    def failed_action(self, phase, controller_state, native):
        assert phase == 'verify'
        raise Halt('verification_failed')
    monkeypatch.setattr(runtime, 'action', failed_action, raising=False)
    assert tick(policy, plan, runtime)['stage'] == 'continue_verification'
    out = tick(policy, plan, runtime)
    with Ledger(plan.data['state_root']) as ledger: registered = ledger.load(plan.digest)
    assert registered['stage'] == 'halted' and registered['reason_code'] == 'verification_failed'
    assert out['stage'] == 'halted' and out['reason'] == registered['reason_code']
