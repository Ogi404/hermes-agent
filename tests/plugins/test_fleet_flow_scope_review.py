"""Scope-review continuation with real private/native ledgers, fake inference only."""
import argparse
import copy
import json
from pathlib import Path
import sqlite3

import pytest

from plugins.fleet_lifecycle.controller import Halt, canonical, digest, setup_cli
from plugins.fleet_lifecycle import flow, reviewer
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source, BRIEF
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging
from tests.plugins.test_fleet_flow_enrollment import snapshot


def tick():
    fn = getattr(flow, 'tick_flow', None)
    assert callable(fn), 'no installed normal-flow scope-review continuation'
    return fn


def instruction():
    fn = getattr(reviewer, 'review_instruction', None)
    assert callable(fn), 'native reviewer cannot distinguish proposed scope from implemented code'
    return fn


def read_state(policy, key):
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    with sqlite3.connect((root / 'ledger.sqlite3').as_uri() + '?mode=ro', uri=True) as conn:
        return json.loads(conn.execute('SELECT state FROM plans WHERE hash=?', (key,)).fetchone()[0])


def test_scope_review_tick_uses_frozen_brief_context_and_reserves_one_attempt(held_staging):
    policy, row, proposal, git, runtime, calls = held_staging
    result = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    before = snapshot()
    reviews = []
    class FakeReviewer:
        def __init__(self, rt): self.runtime = rt
        def review(self, envelope, state):
            reviews.append(copy.deepcopy(envelope))
            assert state['intent'] == 'held_scope_review' and state['attempts'] == ['held_scope_review']
            observed = read_state(policy, result['flow_key'])
            assert observed['intent'] == 'held_scope_review'
            return {**envelope['binding'], 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}
    output = tick()(policy, row['id'], board='default', runtime_factory=runtime, reviewer_factory=FakeReviewer)
    assert output['stage'] == 'prepare_eligibility' and output['execution_authorized'] is False
    assert len(reviews) == 1 and reviews[0]['review_kind'] == 'scope'
    assert reviews[0]['binding']['phase'] == 'held_scope_review'
    assert reviews[0]['candidate']['owner_brief'] == BRIEF
    assert reviews[0]['candidate']['scope'] == proposal
    assert reviews[0]['context'][0]['base_context'] == 'VALUE = 1\n'
    state = read_state(policy, result['flow_key'])
    assert state['attempts'] == ['held_scope_review'] and state['intent'] is None
    assert state['scope_review']['verdict'] == 'APPROVE' and state['owned'] == []
    assert snapshot() == before and not Path(row['workspace_path']).exists()


@pytest.mark.parametrize('failure', ['rejected', 'wrong_binding'])
def test_scope_review_cannot_advance_on_rejection_or_unbound_verdict(held_staging, failure):
    policy, row, proposal, git, runtime, calls = held_staging
    result = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    before = snapshot()
    class InvalidReviewer:
        def __init__(self, rt): pass
        def review(self, envelope, state):
            if failure == 'rejected': raise Halt('review_rejected')
            return {**envelope['binding'], 'head': 'f' * 40, 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': 'a' * 64}
    output = tick()(policy, row['id'], board='default', runtime_factory=runtime, reviewer_factory=InvalidReviewer)
    assert output['stage'] == 'halted' and output['reason'] in {'review_rejected', 'review_failed'}
    assert read_state(policy, result['flow_key'])['attempts'] == ['held_scope_review']
    assert snapshot() == before


def test_interrupted_scope_review_is_not_replayed(held_staging):
    policy, row, proposal, git, runtime, calls = held_staging
    result = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    state = read_state(policy, result['flow_key'])
    state.update(intent='held_scope_review', attempts=['held_scope_review'])
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    with sqlite3.connect(root / 'ledger.sqlite3') as conn:
        conn.execute('UPDATE plans SET state=? WHERE hash=?', (canonical(state).decode(), result['flow_key']))
    def forbidden(*args): raise AssertionError('spent or ambiguous review must not be invoked again')
    output = tick()(policy, row['id'], board='default', runtime_factory=runtime, reviewer_factory=forbidden)
    assert output['stage'] == 'halted' and output['reason'] == 'flow_ambiguous_action'
    assert read_state(policy, result['flow_key'])['attempts'] == ['held_scope_review']


def test_scope_and_code_review_instructions_have_distinct_phase_bindings():
    fn = instruction()
    scope = fn({'review_kind': 'scope', 'binding': {'phase': 'held_scope_review'}})
    code = fn({'binding': {'phase': 'precommit_review'}})
    assert 'not implemented' in scope and 'scope' in scope.lower()
    assert 'candidate bytes' in code and scope != code
    for envelope in [{'review_kind': 'scope', 'binding': {'phase': 'precommit_review'}},
                     {'review_kind': 'code', 'binding': {'phase': 'held_scope_review'}},
                     {'review_kind': 'unapproved', 'binding': {'phase': 'held_scope_review'}}]:
        with pytest.raises(Halt): fn(envelope)


def test_scope_review_continuation_has_native_cli(tmp_path):
    parser = argparse.ArgumentParser();setup_cli(parser)
    assert parser.parse_args(['hash', '--plan', str(tmp_path / 'none')]).action == 'hash'
    try: args = parser.parse_args(['flow-tick', '--board', 'default', '--task', 't_12345678'])
    except SystemExit: pytest.fail('no installed flow-tick caller')
    assert args.action == 'flow-tick' and not hasattr(args, 'approve')
