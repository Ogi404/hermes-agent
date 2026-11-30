"""Review regressions: reject one invalid entry without blocking valid work."""
import copy
from pathlib import Path

import pytest

from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Halt, Ledger, canonical, digest
from plugins.fleet_lifecycle.intake import prepare_held_scope, project_policy
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging
from tests.plugins.test_fleet_flow_enrollment import snapshot


@pytest.mark.parametrize('corruption', ['stale_policy', 'missing_binding', 'invalid_poll_time'])
def test_worker_isolates_one_invalid_enrollment_and_advances_real_valid_scope(held_staging, monkeypatch, corruption):
    from plugins.fleet_lifecycle.flow_worker import worker_pass
    policy, row, proposal, git, runtime, calls = held_staging
    start = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    bad_task = 't_99999999' if row['id'] != 't_99999999' else 't_88888888'
    bad_key = flow.flow_identity(policy, 'default', bad_task)
    with Ledger(root) as ledger:
        bad = copy.deepcopy(ledger.load(start['flow_key']))
        bad.update(flow_key=bad_key, task_id=bad_task, created_at='2000-01-01T00:00:00+00:00')
        if corruption == 'stale_policy': bad['binding']['policy_sha256'] = '0' * 64
        elif corruption == 'missing_binding': del bad['binding']
        else: bad['last_polled_at'] = []
        ledger.save(bad_key, bad)
    before = snapshot()
    seen = []
    original = flow.tick_flow
    class ApprovingScopeReviewer:
        def __init__(self, rt): pass
        def review(self, envelope, state):
            seen.append(envelope['binding']['phase'])
            return {**envelope['binding'], 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}
    def actual_valid_tick(policy, task_id, *, board):
        assert task_id == row['id'], 'invalid enrollment reached the native/reviewer entry point'
        return original(policy, task_id, board=board, runtime_factory=runtime,
                        reviewer_factory=ApprovingScopeReviewer)
    monkeypatch.setattr(flow, 'tick_flow', actual_valid_tick)
    out = worker_pass(policy, max_steps=1)
    assert out['steps'] == 1 and out['execution_authorized'] is False
    rejected = next(item for item in out['flows'] if item['flow_key'] == bad_key)
    assert rejected['state'] == 'blocked' and rejected['reason'] == 'flow_identity_changed'
    advanced = next(item for item in out['flows'] if item['flow_key'] == start['flow_key'])
    assert advanced['stage'] == 'prepare_eligibility' and advanced['state'] == 'observed'
    assert seen == ['held_scope_review']
    with Ledger(root) as ledger:
        assert ledger.load(bad_key) == bad, 'invalid flow must not be rewritten or adopted'
    assert snapshot() == before and not Path(row['workspace_path']).exists()


@pytest.mark.parametrize('field,value', [('source_execution', {}), ('verification_profiles', {'bad': 42})])
def test_malformed_other_project_capability_cannot_block_actual_held_preparation(held_staging, field, value):
    policy, row, proposal, git, runtime, calls = held_staging
    before = snapshot()
    expected = prepare_held_scope(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    unrelated = copy.deepcopy(policy['projects'][0])
    unrelated.update(slug='isolated-other-project')
    unrelated[field] = value
    policy['projects'].append(unrelated)
    slug = expected['plan']['branch'].split('/', 1)[0]
    assert project_policy(policy, slug, board='default')['slug'] == slug
    actual = prepare_held_scope(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    assert actual == expected
    with pytest.raises(Halt, match='invalid_plan'):
        project_policy(policy, unrelated['slug'], board='default')
    assert snapshot() == before and not Path(row['workspace_path']).exists()


def _worker_failure_pair(held_staging):
    policy, row, proposal, git, runtime, calls = held_staging
    start = flow.start_flow(policy, row['id'], proposal, board='default', runtime_factory=runtime)
    directory = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    task = 't_99999999' if row['id'] != 't_99999999' else 't_88888888'
    key = flow.flow_identity(policy, 'default', task)
    with Ledger(directory) as ledger:
        bad = copy.deepcopy(ledger.load(start['flow_key']))
        bad.update(flow_key=key, task_id=task, created_at='2000-01-01T00:00:00+00:00')
        bad['held_scope']['plan']['task_id'] = task
        bad['held_scope']['plan_hash'] = digest(canonical(bad['held_scope']['plan']))
        bad['binding']['held_plan_hash'] = bad['held_scope']['plan_hash']
        ledger.save(key, bad)
    return policy, row, runtime, start, directory, bad


@pytest.mark.parametrize('failure', ['sqlite_locked', 'missing_file'])
def test_worker_isolates_real_storage_error_then_advances_real_healthy_scope(held_staging, monkeypatch, tmp_path, failure):
    import sqlite3
    from plugins.fleet_lifecycle.flow_worker import worker_pass
    policy, row, runtime, start, directory, bad = _worker_failure_pair(held_staging)
    database = tmp_path / 'locked-native-read-fixture.sqlite3'
    with sqlite3.connect(database) as conn:
        conn.execute('CREATE TABLE fixture(value INTEGER)')
    locked = sqlite3.connect(database, isolation_level=None)
    locked.execute('BEGIN EXCLUSIVE')
    before = snapshot()
    seen, reviews = [], []
    original = flow.tick_flow
    class Reviewer:
        def __init__(self, rt): pass
        def review(self, envelope, state):
            reviews.append(envelope['binding']['phase'])
            return {**envelope['binding'], 'verdict': 'APPROVE', 'findings': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                    'receipt_hash': digest(canonical(envelope))}
    def tick(policy, task_id, *, board):
        seen.append(task_id)
        if task_id == bad['task_id']:
            # The failed tick boundary is doubled, but both errors are real I/O;
            # the sibling drives actual tick/native/private state with fake inference.
            if failure == 'sqlite_locked':
                with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=0) as conn:
                    conn.execute('SELECT * FROM fixture').fetchall()
            else:
                (tmp_path / 'missing-identity-file').read_bytes()
            pytest.fail('the intended real storage operation did not fail')
        return original(policy, task_id, board=board, runtime_factory=runtime, reviewer_factory=Reviewer)
    monkeypatch.setattr(flow, 'tick_flow', tick)
    try:
        result = worker_pass(policy, max_steps=2)
    finally:
        locked.rollback(); locked.close()
    assert seen == [bad['task_id'], row['id']] and reviews == ['held_scope_review']
    assert result['steps'] == 2 and result['execution_authorized'] is False
    blocked = next(value for value in result['flows'] if value['flow_key'] == bad['flow_key'])
    assert blocked['state'] == 'blocked' and blocked['reason'] == 'flow_io_failed'
    assert any(value.get('flow_key') == start['flow_key'] and value['stage'] == 'prepare_eligibility' for value in result['flows'])
    with Ledger(directory) as ledger:
        after = ledger.load(bad['flow_key'])
        assert 'last_polled_at' in after
        after.pop('last_polled_at')
        assert after == bad
    assert snapshot() == before and not Path(row['workspace_path']).exists()


@pytest.mark.parametrize('delivery', ['raised', 'returned_halted'])
def test_actual_cli_sigterm_stops_pass_before_any_sibling_tick(held_staging, monkeypatch, capsys, delivery):
    import argparse
    import signal
    from plugins.fleet_lifecycle import controller, flow_worker
    policy, row, runtime, start, directory, bad = _worker_failure_pair(held_staging)
    before = snapshot()
    seen = []
    previous = signal.getsignal(signal.SIGTERM)
    def tick(policy, task_id, *, board):
        seen.append(task_id)
        if task_id != bad['task_id']:
            return {'stage': 'scope_review', 'task_id': task_id}
        if delivery == 'raised':
            signal.raise_signal(signal.SIGTERM)
        else:
            try:
                signal.raise_signal(signal.SIGTERM)
            except Halt as error:
                # Model a stage which persists the actual interruption before
                # returning its real public-state formatter; no inference here.
                with Ledger(directory) as ledger:
                    state = ledger.load(bad['flow_key'])
                    state.update(stage='halted', reason=error.code, intent=None)
                    ledger.save(bad['flow_key'], state)
                return flow.public_state(state)
    monkeypatch.setattr(flow, 'tick_flow', tick)
    def configured_worker(args):
        # Only policy/principal loading is injected. Real CLI handler, SIGTERM,
        # worker loop, enrollment scan and private Ledger remain in the call chain.
        result = flow_worker.worker_pass(policy, max_steps=args.max_steps)
        print(canonical(result).decode())
        return 1 if any(item['state'] in {'halted', 'blocked', 'capability_gap'} for item in result['flows']) else 0
    monkeypatch.setattr(flow_worker, 'worker_command', configured_worker)
    result = controller.command(argparse.Namespace(action='flow-worker', max_steps=2))
    output = capsys.readouterr()
    assert result == 1 and seen == [bad['task_id']]
    assert output.out.strip() == 'fleet_lifecycle: interrupted_action'
    assert 'Traceback' not in output.err
    assert signal.getsignal(signal.SIGTERM) == previous
    with Ledger(directory) as ledger:
        assert ledger.load(start['flow_key'])['stage'] == 'scope_review'
    assert snapshot() == before and not Path(row['workspace_path']).exists()
