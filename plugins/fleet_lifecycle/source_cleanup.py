"""Bounded cleanup of a consumed source attempt, including partial startup."""
import subprocess

from plugins.fleet_lifecycle.controller import Halt, Native, Plan, canonical, digest, require, strict_json
from plugins.fleet_lifecycle.source_observation import clear_context, scope_finished
from plugins.fleet_lifecycle.source_authority import KIND

from plugins.fleet_lifecycle.controller import Halt as _FailureHalt
from plugins.fleet_lifecycle.failure_logging import failure_logger
logger = failure_logger(__name__)


def cleanup_plan(state):
    plan = Plan(state['staged_plan'], state['staging']['plan_hash'])
    Plan.validate(plan.data)
    require(digest(canonical(plan.data)) == plan.digest and plan.data['task_id'] == state['task_id']
            and plan.data['board'] == state['board'], 'source_cleanup_identity_changed')
    owned, native = state['source_run'], Native(plan)
    with native.connect() as conn:
        rows = conn.execute('SELECT * FROM task_runs WHERE task_id=? ORDER BY id',
                            (state['task_id'],)).fetchall()
        event = conn.execute('SELECT task_id,kind,payload FROM task_events WHERE id=?',
                             (owned['consumption_event'],)).fetchone()
    require(event is not None and event['task_id'] == state['task_id'] and event['kind'] == KIND,
            'source_cleanup_identity_changed')
    payload = strict_json(event['payload'])
    require(payload['plan_hash'] == plan.digest and payload['request_event_id'] == owned['request_event_id']
            and payload['gate_task_id'] == owned['gate_task_id'], 'source_cleanup_identity_changed')
    # Admission/reservation required zero prior runs. Only this one freshly
    # claimed native run may now exist; missing local readback is not a retry.
    require(len(rows) <= 1, 'source_cleanup_identity_changed')
    if rows:
        row = rows[0]
        require(row['profile'] == plan.data['profiles']['builder']['name']
                and row['step_key'] == 'waiting_source' and row['claim_lock']
                and owned.get('run_id', row['id']) == row['id']
                and owned.get('claim_lock', row['claim_lock']) == row['claim_lock'],
                'source_cleanup_identity_changed')
        pid = row['worker_pid'] if row['worker_pid'] is not None else owned.get('pid')
        require(type(pid) is int and pid > 0 and owned.get('pid', pid) == pid,
                'source_cleanup_pid_uncertain')
        fingerprint = row['worker_started_at'] if row['worker_started_at'] is not None else owned.get('worker_started_at')
        require(fingerprint is not None, 'source_cleanup_pid_uncertain')
        scope = 'hermes-worker-kanban-' + state['task_id'] + '-run-' + str(row['id']) + '.scope'
        require(owned.get('scope', scope) == scope, 'source_cleanup_identity_changed')
        owned.update(run_id=row['id'], pid=pid, worker_started_at=fingerprint,
                     claim_lock=row['claim_lock'], scope=scope)
    else:
        require(not any(key in owned for key in ['run_id', 'pid', 'claim_lock', 'scope']),
                'source_cleanup_identity_changed')
    return plan


def _context(plan, state, persist):
    clear_context(plan, state, persist)


def cleanup_step(ledger, state):
    from hermes_cli import kanban_db as kb
    from plugins.fleet_lifecycle.flow import public_state
    require(state['stage'] == 'source_cleanup' and state['intent'] in {None, 'stop_source'},
            'source_cleanup_invalid')
    attempts = state.get('cleanup_attempts', 0)
    require(type(attempts) is int and 0 <= attempts <= 3, 'source_cleanup_invalid')
    if attempts == 3:
        state.update(stage='cleanup_blocked', intent=None, reason='source_cleanup_needs_input')
        ledger.save(state['flow_key'], state)
        return public_state(state)
    state.update(intent='stop_source', cleanup_attempts=attempts + 1)
    ledger.save(state['flow_key'], state)
    try:
        plan = cleanup_plan(state)
        owned = state['source_run']
        ledger.save(state['flow_key'], state)
        if 'run_id' in owned:
            result = subprocess.run(['/usr/bin/systemctl', '--user', 'stop', owned['scope']],
                                    capture_output=True, text=True, timeout=30)
            owned['stop_exit'] = result.returncode
            # A previously collected unit can make stop return nonzero. Only
            # independent exact-scope/PID quiescence authorizes context cleanup.
            require(scope_finished(plan, owned), 'source_scope_uncertain')
        if not owned.get('context_removed'):
            _context(plan, state, lambda value: ledger.save(state['flow_key'], value))
            ledger.save(state['flow_key'], state)
        native = Native(plan)
        with native.connect(True) as conn:
            row = native.task(conn, True)
            if row['status'] in {'running', 'ready'}:
                run_id = owned.get('run_id')
                require(row['current_run_id'] == run_id, 'source_cleanup_identity_changed')
                reason = 'Owned source attempt stopped: ' + state['source_failure_reason'] if run_id else None
                require(kb.block_task(conn, state['task_id'], kind='transient', reason=reason,
                                      expected_run_id=run_id), 'source_cleanup_native_failed')
            if 'run_id' in owned:
                run = conn.execute('SELECT * FROM task_runs WHERE id=? AND task_id=?',
                                   (owned['run_id'], state['task_id'])).fetchone()
                require(run is not None and run['ended_at'] is not None, 'source_cleanup_native_failed')
        state.update(stage='halted', intent=None, reason=state['source_failure_reason'])
        state.pop('cleanup_error', None)
    except Exception as exc:
        if not isinstance(exc, _FailureHalt):
            logger.exception('cleanup_step failed')
        state.update(intent=None, cleanup_error=exc.code if isinstance(exc, Halt) else type(exc).__name__)
    ledger.save(state['flow_key'], state)
    return public_state(state)


def queue_cleanup(ledger, state, exc):
    """Retain cleanup ownership after failed start or observation; never retry."""
    reason = exc.code if isinstance(exc, Halt) else 'source_observation_failed'
    state.update(stage='source_cleanup', intent=None, source_failure_reason=reason)
    ledger.save(state['flow_key'], state)
    from plugins.fleet_lifecycle.flow import public_state
    return public_state(state)
