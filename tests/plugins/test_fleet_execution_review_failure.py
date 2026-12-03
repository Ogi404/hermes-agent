"""Typed execution-review outcomes retain safe evidence without privileged raw output."""
import copy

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


def state_path(policy, key):
    from pathlib import Path
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    return root / 'review-events' / (key + '.jsonl')


def last_event(path):
    import json
    line = path.read_text().splitlines()[-1]
    return json.loads(line)


@pytest.mark.parametrize('failure', ['rejected', 'provider', 'unexpected'])
def test_review_failure_is_typed_preserves_raw_and_discloses_no_privileged_exception(prepared, monkeypatch, failure):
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
    assert calls == ['execution_scope_review']
    assert native_snapshot(row['id']) == before
    path = state_path(policy, start['flow_key'])
    assert path.exists(), 'real failure evidence must exist even for typed rejection'
    assert len(path.read_text().splitlines()) == 1, 'one event per spent review attempt'
    record = last_event(path)
    assert record['phase'] == 'execution_scope_review'
    assert record['failure']['type'] == {'rejected': 'Halt',
                                        'provider': 'VisibleProviderFailure',
                                        'unexpected': 'UnrenderableFailure'}[failure]
    if failure != 'unexpected':
        assert record['failure']['reason'] == {'rejected': 'review_rejected',
                                              'provider': 'cli_exit_failure'}[failure]
    assert 'private exception value' not in canonical(record).decode()
    assert 'Traceback' not in canonical(record).decode()
    assert not record['raw_disclosed']
    frozen = read_state(policy, start['flow_key'])
    assert 'execution_review' not in frozen and frozen['attempts'][-1] == 'execution_scope_review'


def test_untrusted_reason_is_not_written_to_failure_evidence(prepared, monkeypatch):
    from plugins.fleet_lifecycle.review_failure import record_review_failure

    policy, _row, _runtime, start, _plan = attempt(prepared, monkeypatch)
    exc = VisibleProviderFailure()
    exc.reason = 'SYNTHETIC_PRIVATE_FIXTURE_MARKER'
    record = record_review_failure(policy, read_state(policy, start['flow_key']),
                                   'execution_scope_review', exc)
    assert record['failure']['reason'] is None
    assert 'SYNTHETIC_PRIVATE_FIXTURE_MARKER' not in state_path(policy, start['flow_key']).read_text()


def test_failure_evidence_write_error_still_halts_spent_review(prepared, monkeypatch):
    from plugins.fleet_lifecycle import review_failure

    policy, row, runtime, start, _plan = attempt(prepared, monkeypatch)
    before = native_snapshot(row['id'])
    calls = []

    class FailingReviewer:
        def __init__(self, runtime):
            pass

        def review(self, envelope, state):
            calls.append(envelope['binding']['phase'])
            raise UnrenderableFailure()

    def unavailable(*args):
        raise OSError('synthetic unavailable evidence sink')

    monkeypatch.setattr(review_failure, 'record_review_failure', unavailable)
    out = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime,
                         reviewer_factory=FailingReviewer)
    assert out['stage'] == 'halted' and out['reason'] == 'review_failed'
    assert calls == ['execution_scope_review']
    assert native_snapshot(row['id']) == before
    frozen = read_state(policy, start['flow_key'])
    assert frozen['attempts'][-1] == 'execution_scope_review'
    assert frozen['intent'] is None and 'execution_review' not in frozen
    assert frozen['review_failure_evidence'] == {
        'status': 'unavailable', 'phase': 'execution_scope_review', 'failure_type': 'OSError',
    }


from tests.plugins.test_fleet_lifecycle_controller import (
    recording_native_facade as recording_native_facade,
    embedded_native_helper as embedded_native_helper,
)


def test_embedded_helper_retains_safe_native_failure(embedded_native_helper, monkeypatch, capsys):
    import json

    helper = embedded_native_helper

    class FixtureNativeFailure(RuntimeError):
        reason = 'cli_exit_failure'

    def fail(self, **kwargs):
        raise FixtureNativeFailure('SYNTHETIC_PRIVATE_FIXTURE_MARKER')

    monkeypatch.setattr(helper.facade, 'create', fail)
    with pytest.raises(SystemExit) as caught:
        helper.invoke()
    assert caught.value.code == 1
    out = capsys.readouterr()
    response = json.loads(out.out)
    assert response == {'error': 'review_failed', 'failure': {
        'type': 'FixtureNativeFailure', 'reason': 'cli_exit_failure',
    }}
    assert 'SYNTHETIC_PRIVATE_FIXTURE_MARKER' not in out.out + out.err
    assert helper.calls[-1] == ('close',)


@pytest.mark.parametrize('failure, expected', [
    ({'type': 'FixtureNativeFailure', 'reason': 'cli_exit_failure'}, 'review_cli_exit_failure'),
    ({'type': 'FixtureNativeFailure', 'reason': 'SYNTHETIC_PRIVATE_FIXTURE_MARKER'}, 'review_failed'),
    ({'type': 'Traceback\nprivate', 'reason': 'cli_exit_failure'}, 'review_failed'),
    ({'type': 'FixtureNativeFailure', 'reason': 'cli_exit_failure', 'extra': 'private'}, 'review_failed'),
])
def test_real_reviewer_parent_preserves_only_valid_typed_failure(
        embedded_native_helper, monkeypatch, failure, expected):
    from pathlib import Path
    from types import SimpleNamespace
    from plugins.fleet_lifecycle import reviewer, runtime as runtime_module
    from plugins.fleet_lifecycle.review_failure import record_review_failure

    helper = embedded_native_helper
    plan = helper.plan
    Path(plan['state_root']).mkdir(parents=True, mode=0o700)
    owning_argv = ['unit-only-never-execute', '-I', '-c',
                  "import runpy;runpy.run_module('hermes_cli.main',run_name='__main__',alter_sys=True)"]
    plan['native']['runtime_command_sha256'] = digest(canonical(owning_argv))
    calls, owned = [], []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv == [plan['native']['launcher_entry'], '--print-runtime-command']:
            return SimpleNamespace(returncode=0, stdout=canonical(owning_argv), stderr=b'')
        if argv[0] == 'unit-systemctl':
            return SimpleNamespace(returncode=0, stdout=b'LoadState=not-found\nActiveState=inactive\n', stderr=b'')
        assert argv[0] == 'unit-systemd-run', 'no unplanned external process'
        return SimpleNamespace(returncode=1, stdout=canonical({'error': 'review_failed', 'failure': failure}),
                               stderr=b'unit-only private stderr must stay private')

    monkeypatch.setattr(runtime_module, 'run', fake_run)
    rt = SimpleNamespace(p=plan, plan=SimpleNamespace(digest='a' * 64), env={},
                         systemd_run='unit-systemd-run', systemctl='unit-systemctl',
                         own=lambda state, resource: owned.append(resource),
                         release=lambda state, resource: owned.remove(resource))
    with pytest.raises(Halt) as caught:
        reviewer.Reviewer(rt).review(helper.envelope, {})
    assert caught.value.code == expected
    assert not owned
    assert sum(argv[0] == 'unit-systemd-run' for argv in calls) == 1
    policy = {'installation': {'profiles': {'director': {'home': str(Path(plan['state_root']).parent)}}}}
    (Path(plan['state_root']).parent / 'fleet-flows').mkdir(mode=0o700)
    record = record_review_failure(policy, {'flow_key': 'f' * 64}, 'execution_scope_review', caught.value)
    if expected == 'review_cli_exit_failure':
        assert record['failure'] == failure
    else:
        assert record['failure'] == {'type': 'Halt', 'reason': 'review_failed'}
    assert 'private' not in canonical(record).decode()
    assert 'SYNTHETIC_PRIVATE_FIXTURE_MARKER' not in canonical(record).decode()
