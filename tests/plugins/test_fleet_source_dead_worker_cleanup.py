"""A dead source worker without a terminal handoff must release native ownership."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace

from hermes_cli import kanban_db as kb
from plugins.fleet_lifecycle.controller import Ledger
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held, declared_execution, native_snapshot
from tests.plugins.test_fleet_source_session import held
from tests.plugins.test_fleet_source_session_supervision import running as running, observer


def test_dead_source_without_handoff_queues_cleanup_then_releases_original_native_claim(running, monkeypatch):
    plan, state, saved = running
    log = kb.worker_logs_dir(board=plan.data['board']) / (plan.data['task_id'] + '.log')
    log.write_text('\n'.join(json.dumps(e) for e in [
        {'type': 'system', 'subtype': 'init', 'model': 'gpt-6.1-sol', 'session_id': 'fixture-crash'},
        {'type': 'result', 'session_id': 'fixture-crash', 'exit_code': 1},
    ]))
    owner = observer(plan, state, monkeypatch, True)
    before = native_snapshot(plan.data['task_id'])
    out = owner.observe(lambda value: saved.append(copy.deepcopy(value)))
    assert out['stage'] == 'source_cleanup' and out['source_failure_reason'] == 'source_stream_failed'
    assert Path(state['source_run']['context_directory']).is_dir()
    assert native_snapshot(plan.data['task_id']) == before
    from plugins.fleet_lifecycle import source_cleanup
    stops = []
    monkeypatch.setattr(source_cleanup, 'subprocess', SimpleNamespace(
        run=lambda argv, **kw: stops.append(argv) or SimpleNamespace(returncode=0)))
    monkeypatch.setattr(source_cleanup, 'scope_finished', lambda plan, owned: True)
    root = Path(plan.data['profiles']['builder']['home']) / 'dead-source-cleanup-fixture'
    root.mkdir(mode=0o700)
    with Ledger(root) as ledger:
        ledger.save(out['flow_key'], out)
        final = source_cleanup.cleanup_step(ledger, out)
    assert final['stage'] == 'halted'
    after = native_snapshot(plan.data['task_id'])
    assert after['task']['status'] == 'blocked' and after['task']['claim_lock'] is None
    assert after['task']['current_run_id'] is None and after['task']['worker_pid'] is None
    assert len(after['runs']) == 1 and after['runs'][0]['outcome'] == 'blocked'
    assert stops == [['/usr/bin/systemctl', '--user', 'stop', state['source_run']['scope']]]
    assert not Path(state['source_run']['context_directory']).exists()
