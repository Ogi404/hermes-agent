"""Enrolled execution gates, owned source and existing trusted Controller.

Inactive until the separately reviewed deployment and recurring caller are
installed. Publication/merge/production remain distinct later authorities.
"""
import datetime
import time
from pathlib import Path

from plugins.fleet_lifecycle.controller import (
    Controller, Halt, Native, Plan, canonical, digest, require,
)
from plugins.fleet_lifecycle.source_authority import execution_proof
from plugins.fleet_lifecycle.source_session import SourceSession

from plugins.fleet_lifecycle.controller import Halt as _FailureHalt
from plugins.fleet_lifecycle.failure_logging import failure_logger
logger = failure_logger(__name__)

STAGES = frozenset({'prepare_execution_gate', 'awaiting_execution', 'source_running', 'continue_verification', 'source_cleanup'})


def checked(state, policy, runtime_factory):
    from plugins.fleet_lifecycle.runtime import Runtime
    plan = Plan.load(state['staging']['plan_path'])
    require(plan.digest == state['staging']['plan_hash'] and plan.data == state['staged_plan'],
            'flow_identity_changed')
    runtime = (runtime_factory or Runtime)(plan)
    runtime.principal()
    runtime.identity()
    execution_proof(plan, state)
    if state['stage'] in {'prepare_execution_gate', 'awaiting_execution'}:
        from plugins.fleet_lifecycle.flow_admission import admission_registration
        from plugins.fleet_lifecycle.flow_execution import build_package
        from plugins.fleet_lifecycle.intake import project_policy
        from plugins.fleet_lifecycle.planning import prepare_plan
        require(admission_registration(state, plan) == state['admission'], 'flow_admission_readback_failed')
        require(prepare_plan(plan, state['proposal'], runtime.git).digest == plan.digest, 'flow_identity_changed')
        project = project_policy(policy, plan.data['branch'].split('/', 1)[0], board=state['board'])
        package = build_package(state, policy, plan, runtime, project['source_execution'])
        require(package == state['execution_package'] and digest(canonical(package)) == state['execution_package_hash'],
                'flow_identity_changed')
    return plan, runtime


def _gate_card(plan, state, proof, *, recover=False):
    from hermes_cli import kanban_db as kb, kanban_db_notify as notify
    p, package = plan.data, state['execution_package']
    key = 'fleet-source-execution:' + state['flow_key'] + ':' + plan.digest
    scope = {'task_id': p['task_id'], 'board': p['board'], 'plan_hash': plan.digest,
             'package_hash': state['execution_package_hash'], 'proof': proof,
             'worker': package['worker'], 'bounds': package['recipe'], 'changes': p['changes'],
             'mechanism': 'One native claimed source attempt, trusted verification and independent reviews to human publication stop.',
             'exclusions': 'No publication, merge, production, unrelated edits or replay of spent authority.'}
    with Native(plan).connect(True) as conn:
        with kb.write_txn(conn):
            existing = conn.execute('SELECT * FROM tasks WHERE idempotency_key=?', (key,)).fetchone()
            if existing is not None:
                from plugins.fleet_lifecycle.flow_gate_requests import carrier
                task_id, frozen = carrier(conn, plan, existing, title='Bounded source execution: '+p['task_id'],
                                          body=canonical(scope).decode(), key=key, recover=recover)
                return {'task_id':task_id, 'frozen':frozen, 'proof':proof}
            task_id = kb.create_task(conn, title='Bounded source execution: ' + p['task_id'],
                                     body=canonical(scope).decode(), created_by='trusted-controller',
                                     initial_status='blocked', workspace_kind='scratch', idempotency_key=key)
            route = p['slack']
            notify.add_notify_sub(conn, task_id=task_id, platform='slack', chat_id=route['channel'],
                                  thread_id=route['thread'], chat_type='channel', notifier_profile=route['profile'],
                                  delivery_mode='notify', delivery_metadata={'slack_team_id': route['team']},
                                  allow_nested=True)
            row = dict(conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone())
    return {'task_id': task_id, 'frozen': Native.frozen(row), 'proof': proof}


def read_gate(plan, state):
    from hermes_cli.kanban_human_gate import latest_gate
    gate = state['execution_gate']
    require(gate['proof'] == execution_proof(plan, state), 'flow_gate_changed')
    with Native(plan).connect() as conn:
        row = conn.execute('SELECT * FROM tasks WHERE id=?', (gate['task_id'],)).fetchone()
        observed = latest_gate(conn, gate['task_id'], 'push')
    require(row is not None and Native.frozen(row) == gate['frozen'] and observed is not None
            and observed['request_event_id'] == gate['request_event_id']
            and observed['request']['sha'] == plan.data['source_sha']
            and observed['request']['tests'] == gate['proof']
            and observed['request']['reviewer_verdict'] == 'APPROVE', 'flow_gate_changed')
    return observed


def request_execution(ledger, state, plan):
    from plugins.fleet_lifecycle.flow_gate_requests import request
    recovering = state['intent'] in {'create_execution_gate','request_execution_gate'}
    recovering_request = state['intent'] == 'request_execution_gate'
    proof = execution_proof(plan, state)
    state['intent'] = 'create_execution_gate'
    ledger.save(state['flow_key'], state)
    state['execution_gate'] = _gate_card(plan, state, proof, recover=recovering)
    state['intent'] = 'request_execution_gate'
    ledger.save(state['flow_key'], state)
    with Native(plan).connect(True) as conn:
        gate = state['execution_gate']
        event = request(conn, plan, gate['task_id'], stage='push', sha=plan.data['source_sha'],
                        proof=proof, recover=recovering_request)
    state['execution_gate']['request_event_id'] = event
    read_gate(plan, state)
    state.update(stage='awaiting_execution', intent=None)
    ledger.save(state['flow_key'], state)
    return state


def wait_execution(ledger, state, plan):
    observed = read_gate(plan, state)
    decision = observed['decision']
    if decision is None:
        return state
    expected = {'actor': plan.data['gate']['actor'], 'platform': 'slack',
                'request_event_id': state['execution_gate']['request_event_id'],
                'sha': plan.data['source_sha'], 'stage': 'push'}
    require(isinstance(decision, dict)
            and all(decision.get(key) == value for key, value in expected.items())
            and decision.get('decision') in {'approve', 'hold', 'reject'}, 'flow_approval_invalid')
    if decision['decision'] == 'hold':
        return state
    require(decision['decision'] == 'approve', 'source_execution_rejected')
    gate = state['execution_gate']
    return SourceSession(plan, state).start(gate['task_id'], gate['request_event_id'],
                                             lambda value: ledger.save(state['flow_key'], value))


def continue_verification(ledger, state, plan, runtime):
    owned = state['source_run']
    require(time.time() <= owned['started_at'] + state['execution_package']['recipe']['total_seconds'],
            'source_execution_deadline')
    require(owned.get('context_removed') is True and owned['handoff']['run_id'] == owned['run_id'],
            'source_handoff_invalid')
    state['intent'] = 'controller_tick'
    ledger.save(state['flow_key'], state)
    result = Controller(plan, runtime).tick()
    phase = result['stage']
    require(phase in {'overlap', 'waiting_source', 'verify', 'precommit_review', 'commit', 'exact_review',
                      'request_push', 'awaiting_push', 'halted'}, 'flow_controller_changed')
    state['controller_stage'] = phase
    state['intent'] = None
    if phase == 'halted':
        state.update(stage='halted', reason=result['reason_code'])
    elif phase == 'awaiting_push':
        state['stage'] = 'awaiting_publication'
    ledger.save(state['flow_key'], state)
    return state


def source_step(ledger, state, policy, runtime_factory):
    from plugins.fleet_lifecycle.flow import public_state
    if state['stage'] == 'source_cleanup':
        from plugins.fleet_lifecycle.source_cleanup import cleanup_step
        return cleanup_step(ledger, state)
    try:
        plan, runtime = checked(state, policy, runtime_factory)
        phase = state['stage']
        if phase == 'prepare_execution_gate':
            request_execution(ledger, state, plan)
        elif phase == 'awaiting_execution':
            wait_execution(ledger, state, plan)
        elif phase == 'source_running':
            SourceSession(plan, state).observe(lambda value: ledger.save(state['flow_key'], value))
        else:
            continue_verification(ledger, state, plan, runtime)
        state['last_progress_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        ledger.save(state['flow_key'], state)
    except Exception as exc:
        if (isinstance(exc, Halt) and exc.code == 'interrupted_action'
                and state['stage'] == 'continue_verification'
                and state.get('source_run', {}).get('context_removed') is True):
            raise
        if not isinstance(exc, _FailureHalt):
            logger.exception('source_step failed')
        if 'source_run' in state and not state['source_run'].get('context_removed'):
            from plugins.fleet_lifecycle.source_cleanup import queue_cleanup
            return queue_cleanup(ledger, state, exc)
        state.update(stage='halted', reason=exc.code if isinstance(exc, Halt) else 'flow_source_action_failed', intent=None)
        ledger.save(state['flow_key'], state)
    return public_state(state)
