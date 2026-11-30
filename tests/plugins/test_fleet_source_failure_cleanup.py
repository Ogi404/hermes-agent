"""Failed source observation must retain a runnable owned-cleanup path."""
import copy
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from plugins.fleet_lifecycle.controller import Halt, Ledger
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held, declared_execution, native_snapshot
from tests.plugins.test_fleet_source_session import held
from tests.plugins.test_fleet_source_session_supervision import running as running


def cleanup_module():
    import importlib.util
    assert importlib.util.find_spec('plugins.fleet_lifecycle.source_cleanup') is not None, 'missing owned source failure cleanup consumer'
    from plugins.fleet_lifecycle import source_cleanup
    return source_cleanup


@pytest.mark.parametrize('failure', ['scope_timeout', 'identity_check'])
def test_failed_public_source_step_keeps_cleanup_runnable_then_stops_only_owned_scope(running, monkeypatch, failure):
    plan, state, saved = running
    from plugins.fleet_lifecycle import flow_source, source_session
    source_cleanup = cleanup_module()
    p = Path(plan.data['profiles']['builder']['home']) / 'fleet-flows-fixture'
    p.mkdir(mode=0o700)
    context = Path(state['source_run']['context_directory'])
    def checked(state, policy, runtime_factory):
        if failure == 'identity_check': raise Halt('flow_identity_changed')
        return plan, None
    monkeypatch.setattr(flow_source, 'checked', checked)
    def timeout(plan, owned): raise subprocess.TimeoutExpired('systemctl', 15)
    monkeypatch.setattr(source_session, 'scope_finished', timeout)
    with Ledger(p) as ledger:
        ledger.save(state['flow_key'], state)
        out = flow_source.source_step(ledger, state, {}, None)
        assert out['stage'] == 'source_cleanup'
        assert context.exists(), 'never unlink source context before owned child quiescence'
        assert state['source_failure_reason'] in {'flow_identity_changed', 'source_observation_failed'}
        stops = []
        def stop(argv, **kwargs):
            stops.append(argv)
            return SimpleNamespace(returncode=0, stderr='', stdout='')
        monkeypatch.setattr(source_cleanup, 'subprocess', SimpleNamespace(run=stop))
        monkeypatch.setattr(source_cleanup, 'scope_finished', lambda plan, owned: True)
        out = flow_source.source_step(ledger, state, {}, None)
        assert out['stage'] == 'halted' and state['source_run']['context_removed'] is True
        assert not context.exists() and stops == [[
            '/usr/bin/systemctl', '--user', 'stop', state['source_run']['scope']]]
        native = native_snapshot(plan.data['task_id'])
        assert native['task']['status'] == 'blocked' and native['task']['worker_pid'] is None
        assert len(native['runs']) == 1 and native['runs'][0]['outcome'] == 'blocked'
        assert ledger.load(state['flow_key']) == state


def test_cleanup_failure_is_persisted_and_retry_does_not_relaunch_source(running, monkeypatch):
    plan, state, saved = running
    source_cleanup = cleanup_module()
    state.update(stage='source_cleanup', intent=None, source_failure_reason='source_scope_uncertain')
    p = Path(plan.data['profiles']['builder']['home']) / 'fleet-cleanup-fixture'
    p.mkdir(mode=0o700)
    def timeout(argv, **kwargs): raise subprocess.TimeoutExpired('systemctl', 15)
    monkeypatch.setattr(source_cleanup, 'subprocess', SimpleNamespace(run=timeout))
    before = native_snapshot(plan.data['task_id'])
    with Ledger(p) as ledger:
        ledger.save(state['flow_key'], state)
        out = source_cleanup.cleanup_step(ledger, state)
        assert out['stage'] == 'source_cleanup' and state['cleanup_attempts'] == 1
        assert state['cleanup_error'] == 'TimeoutExpired'
        assert Path(state['source_run']['context_directory']).exists()
        assert native_snapshot(plan.data['task_id']) == before
        monkeypatch.setattr(source_cleanup, 'subprocess', SimpleNamespace(
            run=lambda *a, **kw: SimpleNamespace(returncode=0, stderr='', stdout='')))
        monkeypatch.setattr(source_cleanup, 'scope_finished', lambda plan, owned: True)
        out = source_cleanup.cleanup_step(ledger, state)
        assert out['stage'] == 'halted' and len(native_snapshot(plan.data['task_id'])['runs']) == 1
