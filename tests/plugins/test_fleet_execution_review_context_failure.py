"""Review-context evidence addition restores explicit execution-review meaning."""
from pathlib import Path
import copy
import json

import pytest

from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Halt, canonical, digest
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held, held, declared_execution, native_snapshot
from tests.plugins.test_fleet_flow_scope_review import read_state


class VisibleProviderFailure(Exception):
    def __init__(self):
        self.reason = 'cli_exit_failure'
        super().__init__('fleet-claude-cli: cli_exit_failure')


class UnrenderableFailure(Exception):
    def __str__(self):
        raise RuntimeError('private exception value must not execute')


def attempt(prepared, monkeypatch):
    policy, row, _proposal, runtime, *_ = prepared
    start, plan, runtime = declared_execution(prepared, monkeypatch)
    flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
    return policy, row, runtime, start, plan


def test_execution_review_supplies_guard_and_authorization_domains_without_execution(prepared, monkeypatch):
    policy, row, runtime, start, plan = attempt(prepared, monkeypatch)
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
    assert seen and 'review_evidence' in seen[0]
    assert out['stage'] == 'prepare_execution_gate'
    assert native_snapshot(row['id']) == before
    assert read_state(policy, start['flow_key'])['execution_package'] == frozen['execution_package']


@pytest.mark.parametrize('failure', ['rejected', 'provider', 'unexpected'])
def test_execution_review_failure_is_typed_without_raw_exception_or_replay(prepared, monkeypatch, failure):
    policy, row, runtime, start, _plan = attempt(prepared, monkeypatch)
    before = native_snapshot(row['id'])
    calls = []

    class FailingReviewer:
        def __init__(self, runtime):
            pass

        def review(self, envelope, state):
            calls.append(envelope['binding']['phase'])
            if failure == 'rejected':
                return {**envelope['binding'], 'verdict': 'CHANGESREQUESTED',
                        'findings': ['Actionable fixture defect'],
                        'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                        'receipt_hash': digest(canonical(envelope))}
            if failure == 'provider':
                raise VisibleProviderFailure()
            raise UnrenderableFailure()

    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime,
                         reviewer_factory=FailingReviewer)
    reasons = {'rejected': 'review_rejected', 'provider': 'review_cli_exit_failure',
               'unexpected': 'review_failed'}
    assert out['stage'] == 'halted' and out['reason'] == reasons[failure]
    assert calls == ['execution_scope_review'] and native_snapshot(row['id']) == before
    frozen = read_state(policy, start['flow_key'])
    assert frozen['stage'] == 'halted' and frozen['reason'] == reasons[failure]
    assert 'execution_review' not in frozen and frozen['attempts'][-1] == 'execution_scope_review'
    assert 'private exception value' not in canonical(frozen).decode()
    assert 'Traceback' not in canonical(frozen).decode()
    if failure != 'rejected':
        root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
        path = root / 'review-events' / (start['flow_key'] + '.jsonl')
        record = json.loads(path.read_text().splitlines()[-1])
        assert record['phase'] == 'execution_scope_review'
        assert record['failure']['reason'] == 'cli_exit_failure' if failure == 'provider' else record['failure']['reason'] is None
        assert record['raw_disclosed'] is False
    assert flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime,
                          reviewer_factory=FailingReviewer) == out
    assert calls == ['execution_scope_review']
