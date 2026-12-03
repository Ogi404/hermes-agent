"""Execution review sees enforcement and distinct authority/hash domains."""
import copy

from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import canonical, digest, Halt
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held, held, declared_execution, native_snapshot
from tests.plugins.test_fleet_flow_scope_review import read_state


def test_actual_execution_review_supplies_guard_and_identity_roles_without_execution(prepared, monkeypatch):
    policy, row, _proposal, runtime, *_ = prepared
    start, plan, runtime = declared_execution(prepared, monkeypatch)
    flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    before = native_snapshot(row['id'])
    frozen = read_state(policy, start['flow_key'])
    seen = []

    class InspectingReviewer:
        def __init__(self, runtime):
            pass

        def review(self, envelope, state):
            seen.append(copy.deepcopy(envelope))
            evidence = envelope['review_evidence']
            roles = evidence['authorization']
            assert roles['implementation_task_id'] == plan.data['task_id']
            assert roles['approval_carrier_task_id'] == plan.data['gate']['task_id']
            assert roles['implementation_task_id'] != roles['approval_carrier_task_id']
            assert roles['approval_purpose'] == 'controller_admission'
            assert roles['admission'] == frozen['admission']
            assert roles['plan_sha256'] == plan.digest
            brief = evidence['brief']
            assert brief['content_sha256'] == digest(envelope['candidate']['owner_brief'].encode())
            assert brief['provenance_identity_scope'] == ['team', 'channel', 'ts', 'project']
            assert brief['hashes_cover_different_data'] is True
            guard = evidence['enforcement']
            assert guard['installed_source_sha'] == plan.data['source_sha']
            assert guard['sha256'] == digest(guard['source'].encode())
            # Execute the supplied policy data against disposable fixture paths,
            # rather than source-shape assertions or a replacement audit double.
            namespace = {}
            exec(compile(guard['source'], guard['path'], 'exec'), namespace)
            namespace['_audit_command'](['sed', '-n', '1p', '/workspace/example.py'], plan)
            for argv in [['sed', '-i', 's/a/b/', '/workspace/example.py'],
                         ['sed', '-n', 'w /workspace/other.py', '/workspace/example.py']]:
                try:
                    namespace['_audit_command'](argv, plan)
                except Halt:
                    pass
                else:
                    raise AssertionError('supplied enforcement accepted a write')
            assert envelope['candidate']['execution_package'] == frozen['execution_package']
            assert envelope['binding']['diff_hash'] == frozen['execution_package_hash']
            return {**envelope['binding'], 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}

    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime,
                         reviewer_factory=InspectingReviewer)
    assert seen and 'review_evidence' in seen[0], 'execution review omitted enforcement and identity/hash roles'
    assert out['stage'] == 'prepare_execution_gate'
    assert len(seen) == 1 and native_snapshot(row['id']) == before
    assert read_state(policy, start['flow_key'])['execution_package'] == frozen['execution_package']
