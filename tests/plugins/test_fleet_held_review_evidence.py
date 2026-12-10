"""Held review receives source provenance without mistaking planning for authority."""
import copy
from pathlib import Path

import pytest

from hermes_cli.kanban_contract_guard import _extract_contract
from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Halt, canonical, digest
from plugins.fleet_lifecycle.review_context import held_review_evidence
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_task_intake import source as source
from tests.plugins.test_fleet_task_staging import staging as staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging
from tests.plugins.test_fleet_flow_enrollment import snapshot
from tests.plugins.test_fleet_flow_scope_review import read_state


def test_held_review_supplies_current_source_and_unpublished_gate_roles(held_staging):
    policy, row, proposal, _git, runtime, _calls = held_staging
    contract, error = _extract_contract(row['body'])
    assert error is None
    start = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    frozen = copy.deepcopy(read_state(policy, start['flow_key']))
    before = snapshot()
    seen = []

    class InspectingReviewer:
        def __init__(self, _runtime):
            pass

        def review(self, envelope, state):
            seen.append(copy.deepcopy(envelope))
            evidence = envelope['review_evidence']
            assert evidence['stage'] == frozen['held_scope']['stage']
            assert evidence['execution_authorized'] is False
            roles = evidence['authorization']
            assert roles['implementation_task_id'] == row['id']
            assert roles['planning_gate_task_id'] == frozen['held_scope']['plan']['gate']['task_id']
            assert roles['planning_gate_task_id'] != row['id']
            assert roles['approval_carrier_task_id'] is None
            assert roles['approval_purpose'] == 'unpublished_syntax_placeholder'
            assert roles['admission'] is None
            assert roles['plan_sha256'] == envelope['binding']['manifest_hash']
            source_record = evidence['source']
            for key in ['issue_id', 'linear_id', 'title', 'relations']:
                assert source_record[key] == contract[key]
            assert source_record['contract_sha256'] == contract['contract_sha256']
            assert source_record['brief_sha256'] == digest(envelope['candidate']['owner_brief'].encode())
            assert envelope['candidate']['owner_brief'] == contract['description']
            assert envelope['candidate']['scope'] == proposal
            assert snapshot() == before
            return {**envelope['binding'], 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}

    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime,
                         reviewer_factory=InspectingReviewer)
    assert seen and 'review_evidence' in seen[0], 'held review omitted planning authority/source provenance'
    assert out['stage'] == 'prepare_eligibility'
    assert snapshot() == before and not Path(row['workspace_path']).exists()
    after = read_state(policy, start['flow_key'])
    assert after['held_scope'] == frozen['held_scope']
    assert after['proposal'] == frozen['proposal']
    assert after['source'] == frozen['source']
    assert after['attempts'] == ['held_scope_review']


@pytest.mark.parametrize('case', ['phase', 'stage', 'execution', 'refresh', 'manifest', 'contract', 'brief'])
def test_held_evidence_rejects_inconsistent_phase_or_source(held_staging, case):
    policy, row, proposal, _git, runtime, _calls = held_staging
    contract, error = _extract_contract(row['body'])
    assert error is None
    start = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    state = read_state(policy, start['flow_key'])
    envelope = {'binding': {'phase': 'held_scope_review', 'manifest_hash': start['held_plan_hash']}}
    before = snapshot()
    if case == 'phase':
        envelope['binding']['phase'] = 'execution_scope_review'
    elif case == 'stage':
        state['held_scope']['stage'] = 'admitted'
    elif case == 'execution':
        state['held_scope']['execution_authorized'] = True
    elif case == 'refresh':
        state['held_scope']['requires_eligibility_refresh'] = False
    elif case == 'manifest':
        envelope['binding']['manifest_hash'] = 'f' * 64
    elif case == 'contract':
        contract['contract_sha256'] = 'f' * 64
    else:
        contract['description'] += '\nUnbound scope change.'
    frozen_inputs = copy.deepcopy((envelope, state, contract))
    with pytest.raises(Halt, match='review_failed|flow_source_changed'):
        held_review_evidence(envelope, state, contract)
    assert (envelope, state, contract) == frozen_inputs
    assert snapshot() == before and not Path(row['workspace_path']).exists()
