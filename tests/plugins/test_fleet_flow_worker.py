"""Bounded recurring caller over durable enrolled flows; no implicit activation."""
import argparse
import copy
import importlib.util
import json
from pathlib import Path

import pytest

from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Halt, Ledger, canonical, setup_cli
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging
from tests.plugins.test_fleet_flow_enrollment import snapshot


def worker():
    name = 'plugins.fleet_lifecycle.flow_worker'
    assert importlib.util.find_spec(name) is not None, 'no recurring caller consumes enrolled flow stages'
    from plugins.fleet_lifecycle.flow_worker import worker_pass
    return worker_pass


def root(policy):
    return Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'


def test_worker_drives_supported_flow_through_actual_scope_review_without_native_writes(held_staging, monkeypatch):
    policy, row, proposal, git, runtime, calls = held_staging
    start = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    before = snapshot()
    observed = []
    original = flow.tick_flow
    from plugins.fleet_lifecycle.controller import digest
    class ScopeReviewer:
        def __init__(self, rt): pass
        def review(self, envelope, state):
            observed.append(envelope['binding']['phase'])
            return {**envelope['binding'], 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}
    def controlled_tick(policy, task_id, *, board):
        return original(policy, task_id, board=board, runtime_factory=runtime, reviewer_factory=ScopeReviewer)
    monkeypatch.setattr(flow, 'tick_flow', controlled_tick)
    output = worker()(policy, max_steps=1)
    assert observed == ['held_scope_review']
    assert output['steps'] == 1 and output['flows'][0]['stage'] == 'prepare_eligibility'
    assert output['flows'][0]['flow_key'] == start['flow_key']
    assert snapshot() == before and not Path(row['workspace_path']).exists()


def test_worker_enforces_pass_budget_skips_halted_and_reports_unsupported_execution(held_staging, monkeypatch):
    policy, row, proposal, git, runtime, calls = held_staging
    start = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    with Ledger(root(policy)) as ledger:
        original = ledger.load(start['flow_key'])
        original['stage'] = 'prepare_execution'
        ledger.save(start['flow_key'], original)
    seen = []
    monkeypatch.setattr(flow, 'tick_flow', lambda *args, **kwargs: seen.append(args))
    out = worker()(policy, max_steps=1)
    assert out['steps'] == 0 and seen == []
    assert out['flows'][0]['state'] == 'capability_gap' and out['flows'][0]['stage'] == 'prepare_execution'
    with Ledger(root(policy)) as ledger:
        original['stage'] = 'halted';original['reason'] = 'fixture_failed'
        ledger.save(start['flow_key'], original)
    out = worker()(policy, max_steps=1)
    assert out['steps'] == 0 and seen == [] and out['flows'][0]['state'] == 'halted'
    for invalid in [0, 9, True, '1']:
        with pytest.raises(Halt, match='invalid_plan'): worker()(policy, max_steps=invalid)


def test_worker_does_not_create_ledger_or_run_without_enrollment(held_staging, monkeypatch):
    policy, row, proposal, git, runtime, calls = held_staging
    before = snapshot()
    monkeypatch.setattr(flow, 'tick_flow', lambda *args, **kwargs: pytest.fail('no enrolled flow may be invoked'))
    assert not root(policy).exists()
    out = worker()(policy, max_steps=2)
    assert out['steps'] == 0 and out['flows'] == [] and not root(policy).exists()
    assert snapshot() == before


def test_bounded_worker_does_not_starve_a_second_enrolled_flow(held_staging, monkeypatch):
    from plugins.fleet_lifecycle.controller import digest
    policy, row, proposal, git, runtime, calls = held_staging
    start = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    second_task = 't_99999999' if row['id'] != 't_99999999' else 't_88888888'
    second_key = flow.flow_identity(policy, 'default', second_task)
    with Ledger(root(policy)) as ledger:
        other = copy.deepcopy(ledger.load(start['flow_key']))
        other.update(task_id=second_task, flow_key=second_key)
        other['held_scope']['plan']['task_id'] = second_task
        other['held_scope']['plan_hash'] = digest(canonical(other['held_scope']['plan']))
        other['binding']['held_plan_hash'] = other['held_scope']['plan_hash']
        ledger.save(second_key, other)
    seen = []
    def recording_tick(policy, task_id, *, board):
        seen.append(task_id)
        return {'stage': 'awaiting_eligibility', 'task_id': task_id}
    monkeypatch.setattr(flow, 'tick_flow', recording_tick)
    worker()(policy, max_steps=1)
    worker()(policy, max_steps=1)
    assert len(seen) == 2 and set(seen) == {row['id'], second_task}


def test_worker_cli_is_bounded_and_does_not_offer_activation_or_approval():
    parser = argparse.ArgumentParser();setup_cli(parser)
    try: args = parser.parse_args(['flow-worker', '--max-steps', '2'])
    except SystemExit: pytest.fail('missing recurring flow-worker CLI consumer')
    assert args.action == 'flow-worker' and args.max_steps == 2
    assert not any(hasattr(args, field) for field in ['activate', 'approve', 'execute', 'policy'])
