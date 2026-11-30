"""Separate authenticated READY authority; never merge or deploy."""
import subprocess

from plugins.fleet_lifecycle.controller import (
    Halt, Native, canonical, digest, require, strict_json,
)
from plugins.fleet_lifecycle import publication

from plugins.fleet_lifecycle.controller import Halt as _FailureHalt
from plugins.fleet_lifecycle.failure_logging import failure_logger
logger = failure_logger(__name__)

KIND = 'fleet_ready_consumed'


def ready_gate(plan, pub):
    from hermes_cli.kanban_human_gate import latest_gate
    with Native(plan).connect() as conn:
        gate = latest_gate(conn, plan.data['task_id'], 'ready')
    proof = 'fleet-draft={} plan={} READY_only_not_merge_or_production'.format(pub['consumption_event'], plan.digest)
    require(gate is not None and gate['request_event_id'] == pub['ready_request_event']
            and gate['request']['sha'] == pub['head'] and gate['request']['stage'] == 'ready'
            and gate['request']['pr_url'] == pub['pr']['url'] and gate['request']['tests'] == proof
            and gate['request']['requested_by'] == plan.data['profiles']['director']['name']
            and gate['request']['reviewer_verdict'] == 'APPROVE', 'ready_gate_changed')
    return gate


def approved(plan, pub, gate):
    decision = gate['decision']
    if decision is None: return False
    expected = {'actor': plan.data['gate']['actor'], 'platform': 'slack', 'stage': 'ready',
                'request_event_id': pub['ready_request_event'], 'sha': pub['head']}
    require(isinstance(decision, dict) and all(decision.get(k) == v for k, v in expected.items())
            and decision.get('decision') in {'approve', 'hold', 'reject'}, 'ready_approval_invalid')
    if decision['decision'] == 'hold': return False
    require(decision['decision'] == 'approve', 'ready_rejected')
    return True


def reservation_payload(plan, pub, recipe):
    return {'request_event_id': pub['ready_request_event'], 'plan_hash': plan.digest,
            'head': pub['head'], 'publication_event': pub['consumption_event'],
            'pr_url': pub['pr']['url'], 'recipe_hash': digest(canonical(recipe))}


def consume(plan, registered, pub, recipe, *, recover=False):
    from hermes_cli import kanban_db as kb
    native = Native(plan)
    payload = reservation_payload(plan, pub, recipe)
    with native.connect(True) as conn:
        conn.execute('PRAGMA synchronous=FULL')
        conn.execute('BEGIN IMMEDIATE')
        try:
            from hermes_cli.kanban_human_gate import latest_gate
            gate = latest_gate(conn, plan.data['task_id'], 'ready')
            require(gate is not None and approved(plan, pub, gate), 'ready_approval_invalid')
            require(gate == ready_gate(plan, pub), 'ready_gate_changed')
            row = native.task(conn, True)
            require(Native.frozen(row) == registered['frozen'] and row['status'] == 'review'
                    and row['claim_lock'] is None and row['current_run_id'] is None
                    and row['worker_pid'] is None, 'ready_source_changed')
            native.no_workers(conn)
            prior = conn.execute('SELECT id,task_id,payload FROM task_events WHERE kind=? AND '
                '(task_id=? OR json_extract(payload,\'$.request_event_id\')=?)',
                (KIND, plan.data['task_id'], pub['ready_request_event'])).fetchall()
            if prior:
                require(recover is True and len(prior) == 1 and prior[0]['task_id'] == plan.data['task_id']
                        and strict_json(prior[0]['payload']) == payload, 'ready_already_consumed')
                event = prior[0]['id']
            else:
                kb._append_event(conn, plan.data['task_id'], KIND, payload)
                event = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    with native.connect() as conn:
        row = conn.execute('SELECT task_id,kind,payload FROM task_events WHERE id=?', (event,)).fetchone()
        require(row is not None and row['task_id'] == plan.data['task_id'] and row['kind'] == KIND
                and strict_json(row['payload']) == payload, 'ready_consumption_readback_failed')
    return event


def reserved(plan, pub, recipe, ready):
    require(ready['head'] == pub['head'] and ready['request_event_id'] == pub['ready_request_event']
            and ready['recipe_hash'] == digest(canonical(recipe)), 'ready_identity_changed')
    with Native(plan).connect() as conn:
        row = conn.execute('SELECT task_id,kind,payload FROM task_events WHERE id=?',
                           (ready['consumption_event'],)).fetchone()
    require(row is not None and row['task_id'] == plan.data['task_id'] and row['kind'] == KIND
            and strict_json(row['payload']) == reservation_payload(plan, pub, recipe),
            'ready_consumption_changed')
    require(approved(plan, pub, ready_gate(plan, pub)), 'ready_approval_invalid')


def apply_ready(ledger, state, plan, remote, registered):
    pub = state['publication']
    require(remote.inspect_source(registered) == {'target': plan.data['base'], 'branch': pub['head']},
            'ready_remote_changed')
    observed = remote.find_pr()
    require(isinstance(observed, dict) and type(observed.get('draft')) is bool, 'ready_pr_changed')
    if observed['draft']:
        require(state['intent'] is None, 'ready_effect_ambiguous')
        remote.verify_pr(pub['pr'], pub['head'], pub['body'])
        state['intent'] = 'mark_ready'
        ledger.save(state['flow_key'], state)
        remote.mark_ready(pub['pr'], pub['head'], pub['body'])
    else:
        require(state['intent'] == 'mark_ready', 'ready_pr_changed')
    verified = remote.verify_pr(pub['pr'], pub['head'], pub['body'], draft=False)
    state['ready']['pr'] = verified
    state.update(stage='prepare_merge', intent=None)
    ledger.save(state['flow_key'], state)


def ready_step(ledger, state, plan, runtime, recipe, *, publisher_factory=None):
    from plugins.fleet_lifecycle.flow import public_state
    try:
        require(state['stage'] in {'awaiting_ready', 'ready_apply', 'prepare_merge'}, 'ready_stage_invalid')
        runtime.principal()
        runtime.identity()
        publication.validate_recipe(recipe)
        require(isinstance(state.get('publication'), dict), 'ready_not_published')
        registered = publication.registered_source(plan)
        pub = state['publication']
        require(pub['head'] == registered['head'] and pub['request_event_id'] == registered['gate_event']
                and pub['recipe_hash'] == digest(canonical(recipe)), 'ready_identity_changed')
        publication.reserved(plan, registered, recipe, pub)
        if state['stage'] != 'awaiting_ready':
            reserved(plan, pub, recipe, state['ready'])
            if state['stage'] == 'prepare_merge':
                return {**public_state(state), 'capability_gap': 'merge'}
        gate = ready_gate(plan, pub)
        if not approved(plan, pub, gate): return public_state(state)
        if publisher_factory is None:
            from plugins.fleet_lifecycle.publication_github import GitHubPublication
            publisher_factory = GitHubPublication
        remote = publisher_factory(plan, runtime, recipe)
        if state['stage'] == 'ready_apply':
            apply_ready(ledger, state, plan, remote, registered)
            return public_state(state)
        require(remote.inspect_source(registered) == {'target': plan.data['base'], 'branch': pub['head']},
                'ready_remote_changed')
        remote.verify_pr(pub['pr'], pub['head'], pub['body'])
        require(state['intent'] in {None, 'consume_ready'}, 'ready_intent_invalid')
        recover = state['intent'] == 'consume_ready'
        state['intent'] = 'consume_ready'
        ledger.save(state['flow_key'], state)
        event = consume(plan, registered, pub, recipe, recover=recover)
        state['ready'] = {'consumption_event': event, 'request_event_id': pub['ready_request_event'],
                          'head': pub['head'], 'recipe_hash': digest(canonical(recipe))}
        state.update(stage='ready_apply', intent=None)
        ledger.save(state['flow_key'], state)
    except (OSError, subprocess.TimeoutExpired) as exc:
        state['ready_error'] = type(exc).__name__
        ledger.save(state['flow_key'], state)
    except Exception as exc:
        if isinstance(exc, Halt) and exc.code == 'interrupted_action':
            raise
        if not isinstance(exc, _FailureHalt):
            logger.exception('ready_step failed')
        state.update(stage='halted', intent=None, reason=exc.code if isinstance(exc, Halt) else 'ready_failed')
        ledger.save(state['flow_key'], state)
    return public_state(state)
