"""Flow-owned eligibility request; never decide the human approval."""
from __future__ import annotations

import datetime

from plugins.fleet_lifecycle.controller import Plan, Native, canonical, digest, require


def request_eligibility(ledger, state, policy, runtime_factory):
    from plugins.fleet_lifecycle.reviewer import validate_verdict
    from plugins.fleet_lifecycle.eligibility import prepare_eligibility
    from plugins.fleet_lifecycle.flow import public_state
    review = state.get('scope_review')
    require(isinstance(review, dict), 'flow_scope_not_reviewed')
    plan = state['held_scope']['plan']
    binding = {'phase': 'held_scope_review', 'base': plan['base'], 'head': plan['base'],
               'diff_hash': digest(canonical(state['proposal'])), 'manifest_hash': state['held_scope']['plan_hash']}
    require(review.get('verdict') == 'APPROVE', 'flow_scope_not_reviewed')
    validate_verdict({key: review.get(key) for key in (*binding, 'verdict', 'findings')}, binding)
    recovering_request = state['intent'] == 'request_eligibility_gate'
    state['intent'] = 'prepare_eligibility'
    ledger.save(state['flow_key'], state)
    prepared = prepare_eligibility(policy, state['task_id'], state['proposal'], board=state['board'],
                                   runtime_factory=runtime_factory)
    require(prepared['held_plan_hash'] == state['held_scope']['plan_hash'], 'flow_identity_changed')
    state.update(eligibility=prepared, intent='request_eligibility_gate')
    ledger.save(state['flow_key'], state)
    native = Native(Plan(plan, state['held_scope']['plan_hash']))
    with native.connect(True) as conn:
        from plugins.fleet_lifecycle.flow_gate_requests import request
        event = request(conn, Plan(plan, state['held_scope']['plan_hash']), prepared['gate_task_id'],
                        stage='push', sha=prepared['source_sha'], proof=prepared['proof'], recover=recovering_request)
    observed = read_request(state)
    require(observed['request_event_id'] == event, 'flow_gate_changed')
    state.update(stage='awaiting_eligibility', intent=None, eligibility_request_event=event,
                 last_progress_at=datetime.datetime.now(datetime.timezone.utc).isoformat())
    ledger.save(state['flow_key'], state)
    return public_state(state)


def read_request(state):
    from hermes_cli.kanban_human_gate import latest_gate
    prepared = state['eligibility']
    with Native(Plan(state['held_scope']['plan'], state['held_scope']['plan_hash'])).connect() as conn:
        observed = latest_gate(conn, prepared['gate_task_id'], 'push')
    require(observed is not None and observed['request']['sha'] == prepared['source_sha']
            and observed['request']['tests'] == prepared['proof']
            and observed['request']['reviewer_verdict'] == 'APPROVE'
            and observed['request']['requested_by'] == state['held_scope']['plan']['profiles']['director']['name'], 'flow_gate_changed')
    return observed


def wait_eligibility(ledger, state, policy, runtime_factory):
    from plugins.fleet_lifecycle.flow import public_state
    observed = read_request(state)
    require(observed['request_event_id'] == state['eligibility_request_event'], 'flow_gate_changed')
    decision = observed['decision']
    if decision is None:
        return public_state(state)
    prepared = state['eligibility']
    expected = {'actor': policy['approval']['actor'], 'platform': 'slack', 'stage': 'push',
                'sha': prepared['source_sha'], 'request_event_id': state['eligibility_request_event']}
    require(isinstance(decision, dict) and all(decision.get(key) == value for key, value in expected.items()),
            'flow_approval_invalid')
    require(decision.get('decision') in {'approve', 'hold', 'reject'}, 'flow_approval_invalid')
    if decision['decision'] == 'hold':
        return public_state(state)
    if decision['decision'] == 'reject':
        state.update(stage='halted', reason='flow_human_rejected')
        ledger.save(state['flow_key'], state)
        return public_state(state)
    state['intent'] = 'publish_eligibility'
    ledger.save(state['flow_key'], state)
    from plugins.fleet_lifecycle.eligibility import publish_eligibility
    outcome = publish_eligibility(policy, state['task_id'], board=state['board'], runtime_factory=runtime_factory)
    require(outcome['stage'] == 'eligible_native_still_blocked'
            and outcome['fresh_staging_required'] is True and outcome['execution_authorized'] is False,
            'flow_eligibility_incomplete')
    from plugins.fleet_lifecycle.intake import _read_source
    state.update(stage='fresh_staging', intent=None, eligibility_outcome=outcome,
                 eligible_source=Native.frozen(_read_source(state['board'], state['task_id'])),
                 last_progress_at=datetime.datetime.now(datetime.timezone.utc).isoformat())
    ledger.save(state['flow_key'], state)
    return public_state(state)


def fresh_staging(ledger, state, policy, runtime_factory):
    from plugins.fleet_lifecycle.intake import stage_task, _read_source
    from plugins.fleet_lifecycle.flow import public_state
    require(Native.frozen(_read_source(state['board'], state['task_id'])) == state['eligible_source'],
            'flow_identity_changed')
    state['intent'] = 'fresh_staging'
    ledger.save(state['flow_key'], state)
    staged = stage_task(policy, state['task_id'], state['proposal'], board=state['board'],
                        runtime_factory=runtime_factory)
    plan = Plan.load(staged['plan_path'])
    ignored = {'contract_hash', 'gate'}
    require({key: value for key, value in plan.data.items() if key not in ignored}
            == {key: value for key, value in state['held_scope']['plan'].items() if key not in ignored},
            'flow_staged_scope_changed')
    require(plan.digest == staged['plan_hash'], 'flow_identity_changed')
    state.update(stage='admission_scope_review', intent=None, staging=staged,
                 staged_plan=plan.data,
                 last_progress_at=datetime.datetime.now(datetime.timezone.utc).isoformat())
    ledger.save(state['flow_key'], state)
    return public_state(state)
