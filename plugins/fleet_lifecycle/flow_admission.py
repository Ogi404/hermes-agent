"""Staged-plan scope review and separate admission gate; no worker launch."""
from __future__ import annotations

import datetime

from plugins.fleet_lifecycle.controller import Halt, Plan, Native, canonical, digest, require

from plugins.fleet_lifecycle.controller import Halt as _FailureHalt
from plugins.fleet_lifecycle.failure_logging import failure_logger
logger = failure_logger(__name__)


def staged_runtime(state, policy, runtime_factory):
    from plugins.fleet_lifecycle.runtime import Runtime
    from plugins.fleet_lifecycle.planning import prepare_plan
    from plugins.fleet_lifecycle.intake import _read_source
    plan = Plan.load(state['staging']['plan_path'])
    require(plan.digest == state['staging']['plan_hash'] and plan.data == state['staged_plan'],
            'flow_identity_changed')
    require(Native.frozen(_read_source(state['board'], state['task_id'])) == state['eligible_source'],
            'flow_identity_changed')
    runtime = (runtime_factory or Runtime)(plan)
    runtime.principal()
    runtime.identity()
    require(prepare_plan(plan, state['proposal'], runtime.git).digest == plan.digest, 'flow_identity_changed')
    native = Native(plan)
    with native.connect() as conn:
        from plugins.fleet_lifecycle.controller import WORKFLOW
        recovering = state['stage'] == 'awaiting_admission' and state['intent'] == 'controller_admission'
        admitted = recovering and conn.execute(
            'SELECT 1 FROM tasks WHERE id=? AND workflow_template_id=?',
            (state['task_id'], WORKFLOW)).fetchone() is not None
        native.task(conn, admitted=admitted)
    return plan, runtime


def request_admission(ledger, state, plan):
    from hermes_cli.kanban_human_gate import latest_gate
    from plugins.fleet_lifecycle.reviewer import validate_verdict
    from plugins.fleet_lifecycle.flow import public_state
    binding = {'phase': 'admission_scope_review', 'base': plan.data['base'], 'head': plan.data['base'],
               'diff_hash': digest(canonical(state['proposal'])), 'manifest_hash': plan.digest}
    review = state.get('admission_review')
    require(isinstance(review, dict) and review.get('verdict') == 'APPROVE', 'flow_scope_not_reviewed')
    validate_verdict({key: review.get(key) for key in (*binding, 'verdict', 'findings')}, binding)
    recovering_request = state['intent'] == 'request_admission_gate'
    state['intent'] = 'request_admission_gate'
    ledger.save(state['flow_key'], state)
    native = Native(plan)
    with native.connect(True) as conn:
        from plugins.fleet_lifecycle.flow_gate_requests import request
        event = request(conn, plan, plan.data['gate']['task_id'], stage=plan.data['gate']['stage'],
                        sha=plan.data['source_sha'], proof=Native.approval_tests(plan), recover=recovering_request)
    with native.connect() as conn:
        observed = latest_gate(conn, plan.data['gate']['task_id'], plan.data['gate']['stage'])
        require(observed is not None and observed['request_event_id'] == event
                and observed['request']['tests'] == Native.approval_tests(plan)
                and observed['request']['sha'] == plan.data['source_sha']
                and observed['request']['reviewer_verdict'] == 'APPROVE',
                'flow_gate_changed')
    state.update(stage='awaiting_admission', intent=None, admission_request_event=event,
                 last_progress_at=datetime.datetime.now(datetime.UTC).isoformat())
    ledger.save(state['flow_key'], state)
    return public_state(state)


def admission_registration(state, plan):
    """Independently observe the committed native and private admission records."""
    import sqlite3
    from pathlib import Path
    from plugins.fleet_lifecycle.controller import safe_path, strict_json, WORKFLOW
    root = safe_path(Path(plan.data['state_root']), directory=True, private=True)
    path = safe_path(root / 'ledger.sqlite3', private=True)
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as conn:
        conn.execute('PRAGMA query_only=ON')
        record = conn.execute('SELECT state FROM plans WHERE hash=?', (plan.digest,)).fetchone()
        authorization = conn.execute('SELECT event FROM authorizations WHERE board=? AND plan=?',
                                     (plan.data['database'], plan.digest)).fetchone()
    require(record is not None and authorization is not None
            and authorization[0] == state['admission_request_event'], 'flow_admission_readback_failed')
    registered = strict_json(record[0])
    require(registered['stage'] == 'waiting_source' and registered['intent'] is None
            and registered['authorization_event'] == state['admission_request_event'],
            'flow_admission_readback_failed')
    with Native(plan).connect() as conn:
        row = Native(plan).task(conn, True)
        require(row['status'] == 'blocked' and row['workflow_template_id'] == WORKFLOW
                and row['current_step_key'] == 'waiting_source'
                and all(row[key] is None for key in ('claim_lock', 'current_run_id', 'worker_pid')),
                'flow_admission_readback_failed')
        require(not conn.execute('SELECT 1 FROM task_runs WHERE task_id=?', (state['task_id'],)).fetchone(),
                'flow_admission_readback_failed')
        events = conn.execute('SELECT id,payload FROM task_events WHERE task_id=? AND kind=?',
                              (state['task_id'], 'fleet_controller_admitted')).fetchall()
        require(len(events) == 1 and events[0]['id'] == registered['admission_event'],
                'flow_admission_readback_failed')
        payload = strict_json(events[0]['payload'])
        require(payload['plan_hash'] == plan.digest and payload['request_event_id'] == state['admission_request_event']
                and payload['contract_hash'] == plan.data['contract_hash']
                and payload['frozen'] == Native.frozen(row) == registered['frozen'],
                'flow_admission_readback_failed')
    return {'plan_hash': plan.digest, 'native_event': registered['admission_event'],
            'authorization_event': registered['authorization_event'], 'stage': 'waiting_source'}


def consume_admission(ledger, state, plan, runtime, observed):
    from plugins.fleet_lifecycle.flow import public_state
    from plugins.fleet_lifecycle.controller import Controller
    require(state['intent'] in {None, 'controller_admission'}, 'flow_admission_ambiguous')
    decision = observed['decision']
    if decision is None:
        return public_state(state)
    expected = {'actor': plan.data['gate']['actor'], 'platform': 'slack', 'stage': plan.data['gate']['stage'],
                'sha': plan.data['source_sha'], 'request_event_id': state['admission_request_event']}
    require(isinstance(decision, dict) and all(decision.get(key) == value for key,value in expected.items())
            and decision.get('decision') in {'approve', 'hold', 'reject'}, 'flow_approval_invalid')
    if decision['decision'] == 'hold':
        return public_state(state)
    if decision['decision'] == 'reject':
        state.update(stage='halted', reason='flow_human_rejected')
        ledger.save(state['flow_key'], state)
        return public_state(state)
    state['intent'] = 'controller_admission'
    ledger.save(state['flow_key'], state)
    result = Controller(plan, runtime).admit()
    require(result['stage'] == 'waiting_source' and result['intent'] is None, 'flow_admission_failed')
    observed_registration = admission_registration(state, plan)
    state.update(stage='prepare_execution', intent=None, admission=observed_registration,
                 last_progress_at=datetime.datetime.now(datetime.UTC).isoformat())
    ledger.save(state['flow_key'], state)
    return public_state(state)


def admission_step(ledger, state, policy, runtime_factory, reviewer_factory):
    from plugins.fleet_lifecycle.flow import _scope_review, public_state
    from hermes_cli.kanban_human_gate import latest_gate
    plan, runtime = staged_runtime(state, policy, runtime_factory)
    if state['stage'] == 'request_admission':
        return request_admission(ledger, state, plan)
    if state['stage'] == 'awaiting_admission':
        with Native(plan).connect() as conn:
            observed = latest_gate(conn, plan.data['gate']['task_id'], plan.data['gate']['stage'])
        require(observed is not None and observed['request_event_id'] == state['admission_request_event']
                and observed['request']['tests'] == Native.approval_tests(plan)
                and observed['request']['sha'] == plan.data['source_sha']
                and observed['request']['reviewer_verdict'] == 'APPROVE', 'flow_gate_changed')
        return consume_admission(ledger, state, plan, runtime, observed)
    try:
        return _scope_review(ledger, state, runtime, reviewer_factory, phase='admission_scope_review')
    except Exception as exc:  # health: allow BLE001 -- Terminal review boundary converts the failure to typed metadata and never renders private exception values.
        from plugins.fleet_lifecycle.review_failure import retain_scope_failure
        retain_scope_failure(policy, state, 'admission_scope_review', exc)
        if not isinstance(exc, _FailureHalt):
            logger.warning('scope review failed; retaining typed failure evidence')
        if state['owned']:
            runtime.cleanup(state)
        state.update(stage='halted', reason=exc.code if isinstance(exc, Halt) else 'flow_action_failed', intent=None)
        ledger.save(state['flow_key'], state)
        return public_state(state)
