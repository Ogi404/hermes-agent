"""Once-only authenticated source publication to a verified draft/READY stop."""
import re
import subprocess

from plugins.fleet_lifecycle.controller import (
    Halt, Ledger, Native, canonical, digest, fields, require, sha,
)

from plugins.fleet_lifecycle.controller import Halt as _FailureHalt
from plugins.fleet_lifecycle.failure_logging import failure_logger
logger = failure_logger(__name__)

STAGES = frozenset({'awaiting_publication', 'publication_push', 'publication_pr', 'publication_ready', 'awaiting_ready'})
KIND = 'fleet_publication_consumed'


def validate_recipe(recipe):
    require(isinstance(recipe, dict), 'invalid_plan')
    fields({key: value for key, value in recipe.items() if key not in {'merge', 'production', 'delivery'}},
           'schema repository target_branch gh_binary gh_sha256')
    if 'merge' in recipe:
        from plugins.fleet_lifecycle.merge_stage import validate_recipe as validate_merge
        validate_merge(recipe['merge'])
    if 'production' in recipe:
        from plugins.fleet_lifecycle.production import validate_recipe as validate_production
        require('merge' in recipe, 'invalid_plan')
        validate_production(recipe['production'])
    if 'delivery' in recipe:
        from plugins.fleet_lifecycle.delivery import validate_recipe as validate_delivery
        require('production' in recipe, 'invalid_plan')
        validate_delivery(recipe['delivery'])
    require(type(recipe['schema']) is int and recipe['schema'] == 1
            and isinstance(recipe['repository'], str)
            and re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', recipe['repository'])
            and isinstance(recipe['target_branch'], str)
            and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_/-]{0,159}', recipe['target_branch']), 'invalid_plan')
    from plugins.fleet_lifecycle.controller import absolute
    absolute(recipe['gh_binary'])
    sha(recipe['gh_sha256'])


def registered_source(plan):
    with Ledger(plan.data['state_root']) as ledger:
        require(ledger is not None, 'publication_controller_busy')
        state = ledger.load(plan.digest)
    require(state is not None and state['stage'] == 'awaiting_push' and state['intent'] is None
            and ('owned' not in state or state['owned'] == [])
            and not state['outbox'] and state['verification'], 'publication_not_verified')
    head, snapshot = state['head'], state['snapshot']
    sha(head, 40)
    for phase in ['precommit_review', 'exact_review']:
        review = state[phase]
        require(review['verdict'] == 'APPROVE' and review['findings'] == []
                and review['phase'] == phase and review['base'] == plan.data['base']
                and review['head'] == (head if phase == 'exact_review' else plan.data['base'])
                and review['diff_hash'] == snapshot['diff_hash']
                and review['manifest_hash'] == snapshot['manifest_hash'], 'publication_not_verified')
    Native(plan).stable(state)
    return state


def publication_proof(plan, registered):
    return 'fleet-plan={} receipts={} contract={}'.format(
        plan.digest, digest(canonical(registered['verification'])), plan.data['contract_hash'])


def read_gate(plan, registered):
    from hermes_cli.kanban_human_gate import latest_gate
    with Native(plan).connect() as conn:
        gate = latest_gate(conn, plan.data['task_id'], 'push')
    require(gate is not None and gate['request_event_id'] == registered['gate_event']
            and gate['request']['sha'] == registered['head']
            and gate['request']['tests'] == publication_proof(plan, registered)
            and gate['request']['reviewer_verdict'] == 'APPROVE', 'publication_gate_changed')
    return gate


def consume(plan, registered, recipe, *, recover=False):
    from hermes_cli import kanban_db as kb
    from plugins.fleet_lifecycle.controller import strict_json
    from hermes_cli.kanban_human_gate import latest_gate
    payload = {'request_event_id': registered['gate_event'], 'plan_hash': plan.digest,
               'head': registered['head'], 'recipe_hash': digest(canonical(recipe))}
    native = Native(plan)
    with native.connect(True) as conn:
        conn.execute('PRAGMA synchronous=FULL')
        conn.execute('BEGIN IMMEDIATE')
        try:
            gate = latest_gate(conn, plan.data['task_id'], 'push')
            expected = {'actor': plan.data['gate']['actor'], 'decision': 'approve', 'platform': 'slack',
                        'request_event_id': registered['gate_event'], 'sha': registered['head'], 'stage': 'push'}
            require(gate is not None and gate['request_event_id'] == registered['gate_event']
                    and gate['request']['tests'] == publication_proof(plan, registered)
                    and gate['request']['sha'] == registered['head'] and gate['decision'] == expected,
                    'publication_not_approved')
            require(Native.frozen(native.task(conn, True)) == registered['frozen'], 'publication_source_changed')
            prior = conn.execute('SELECT id,task_id,payload FROM task_events WHERE kind=? AND '
                                 '(task_id=? OR json_extract(payload,\'$.request_event_id\')=?)',
                                 (KIND, plan.data['task_id'], registered['gate_event'])).fetchall()
            if prior:
                require(recover is True and len(prior) == 1 and prior[0]['task_id'] == plan.data['task_id']
                        and strict_json(prior[0]['payload']) == payload, 'publication_already_consumed')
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
                and strict_json(row['payload']) == payload, 'publication_consumption_readback_failed')
    return event


def reserved(plan, registered, recipe, pub):
    from plugins.fleet_lifecycle.controller import strict_json
    expected = {'request_event_id': registered['gate_event'], 'plan_hash': plan.digest,
                'head': registered['head'], 'recipe_hash': digest(canonical(recipe))}
    with Native(plan).connect() as conn:
        row = conn.execute('SELECT task_id,kind,payload FROM task_events WHERE id=?',
                           (pub['consumption_event'],)).fetchone()
    require(row is not None and row['task_id'] == plan.data['task_id'] and row['kind'] == KIND
            and strict_json(row['payload']) == expected, 'publication_consumption_changed')
    gate = read_gate(plan, registered)
    require(gate['decision'] == {'actor': plan.data['gate']['actor'], 'decision': 'approve',
            'platform': 'slack', 'request_event_id': registered['gate_event'],
            'sha': registered['head'], 'stage': 'push'}, 'publication_not_approved')
    require(pub['body'] == _body(plan, registered), 'publication_identity_changed')


def _body(plan, registered):
    return ('Reviewed source change for ' + plan.data['task_id'] + '\n\n'
            'Base: ' + plan.data['base'] + '\nHead: ' + registered['head'] + '\n'
            'Admitted plan: ' + plan.digest + '\nDiff: ' + registered['snapshot']['diff_hash'] + '\n'
            'Verification receipt: ' + digest(canonical(registered['verification'])) + '\n\n'
            'Draft publication only. READY, MERGE and production require separate authenticated decisions.\n')


def _start(ledger, state, plan, registered, recipe, remote):
    recovering = state['intent'] == 'consume_publication'
    require(state['intent'] is None or recovering, 'publication_consumption_ambiguous')
    gate = read_gate(plan, registered)
    decision = gate['decision']
    if decision is None:
        return
    expected = {'actor': plan.data['gate']['actor'], 'platform': 'slack', 'stage': 'push',
                'request_event_id': registered['gate_event'], 'sha': registered['head']}
    require(isinstance(decision, dict) and all(decision.get(k) == v for k, v in expected.items())
            and decision.get('decision') in {'approve', 'hold', 'reject'}, 'publication_not_approved')
    if decision['decision'] == 'hold': return
    require(decision['decision'] == 'approve', 'publication_rejected')
    observed = remote.inspect_source(registered)
    require(observed == {'target': plan.data['base'], 'branch': None} and remote.find_pr() is None,
            'publication_remote_changed')
    state['intent'] = 'consume_publication'
    ledger.save(state['flow_key'], state)
    event = consume(plan, registered, recipe, recover=recovering)
    state['publication'] = {'head': registered['head'], 'body': _body(plan, registered),
                            'consumption_event': event, 'request_event_id': registered['gate_event'],
                            'recipe_hash': digest(canonical(recipe))}
    state.update(stage='publication_push', intent=None)
    ledger.save(state['flow_key'], state)


def _push(ledger, state, plan, registered, remote):
    observed = remote.inspect_source(registered)
    require(observed['target'] == plan.data['base'], 'publication_remote_changed')
    head = state['publication']['head']
    if observed['branch'] is None:
        require(state['intent'] is None, 'publication_push_ambiguous')
        state['intent'] = 'publication_push'
        ledger.save(state['flow_key'], state)
        remote.push(head)
    else:
        require(state['intent'] == 'publication_push' and observed['branch'] == head,
                'publication_remote_changed')
    require(remote.inspect_source(registered) == {'target': plan.data['base'], 'branch': head},
            'publication_push_readback_failed')
    state.update(stage='publication_pr', intent=None)
    ledger.save(state['flow_key'], state)


def _draft(ledger, state, registered, remote):
    pub = state['publication']
    pr = remote.find_pr()
    if pr is None:
        require(state['intent'] is None, 'publication_pr_ambiguous')
        state['intent'] = 'publication_create_pr'
        ledger.save(state['flow_key'], state)
        pr = remote.create_pr(pub['head'], pub['body'])
    verified = remote.verify_pr(pr, pub['head'], pub['body'])
    pub['pr'] = verified
    state.update(stage='publication_ready', intent=None)
    ledger.save(state['flow_key'], state)


def _ready(ledger, state, plan, remote):
    from hermes_cli.kanban_human_gate import latest_gate, request_gate
    pub = state['publication']
    remote.verify_pr(pub['pr'], pub['head'], pub['body'])
    proof = 'fleet-draft={} plan={} READY_only_not_merge_or_production'.format(pub['consumption_event'], plan.digest)
    recovering = state['intent'] == 'publication_ready_gate'
    with Native(plan).connect() as conn:
        observed = latest_gate(conn, state['task_id'], 'ready')
    if observed is None:
        require(state['intent'] is None, 'publication_ready_ambiguous')
        state['intent'] = 'publication_ready_gate'
        ledger.save(state['flow_key'], state)
        with Native(plan).connect(True) as conn:
            require(latest_gate(conn, state['task_id'], 'ready') is None, 'publication_gate_changed')
            request_gate(conn, state['task_id'], stage='ready', sha=pub['head'],
                         pr_url=pub['pr']['url'], tests=proof, reviewer_verdict='APPROVE',
                         requested_by=plan.data['profiles']['director']['name'])
        with Native(plan).connect() as conn:
            observed = latest_gate(conn, state['task_id'], 'ready')
    else:
        require(recovering, 'publication_gate_changed')
    require(observed is not None and type(observed['request_event_id']) is int
            and observed['request_event_id'] > 0 and observed['request']['sha'] == pub['head']
            and observed['request']['tests'] == proof and observed['request']['pr_url'] == pub['pr']['url']
            and observed['request']['reviewer_verdict'] == 'APPROVE'
            and observed['request']['requested_by'] == plan.data['profiles']['director']['name'],
            'publication_gate_readback_failed')
    pub['ready_request_event'] = observed['request_event_id']
    state.update(stage='awaiting_ready', intent=None)
    ledger.save(state['flow_key'], state)


def publication_step(ledger, state, plan, runtime, recipe, *, publisher_factory=None):
    from plugins.fleet_lifecycle.flow import public_state
    if state['stage'] == 'awaiting_ready': return public_state(state)
    require(state['stage'] in STAGES, 'publication_stage_invalid')
    try:
        runtime.principal()
        runtime.identity()
        validate_recipe(recipe)
        registered = registered_source(plan)
        if publisher_factory is None:
            from plugins.fleet_lifecycle.publication_github import GitHubPublication
            publisher_factory = GitHubPublication
        if 'publication' in state:
            pub = state['publication']
            require(pub['head'] == registered['head'] and pub['request_event_id'] == registered['gate_event']
                    and pub['recipe_hash'] == digest(canonical(recipe)), 'publication_identity_changed')
            reserved(plan, registered, recipe, pub)
        remote = publisher_factory(plan, runtime, recipe)
        phase = state['stage']
        if phase == 'awaiting_publication': _start(ledger, state, plan, registered, recipe, remote)
        elif phase == 'publication_push': _push(ledger, state, plan, registered, remote)
        elif phase == 'publication_pr': _draft(ledger, state, registered, remote)
        else: _ready(ledger, state, plan, remote)
    except (OSError, subprocess.TimeoutExpired) as exc:
        # An uncertain reply is reconciled from remote state, never replayed.
        state['publication_error'] = type(exc).__name__
        ledger.save(state['flow_key'], state)
    except Exception as exc:
        # Preserve the last durable intent on process interruption; the next
        # tick reconciles committed metadata instead of spending authority again.
        if isinstance(exc, Halt) and exc.code == 'interrupted_action':
            raise
        if not isinstance(exc, _FailureHalt):
            logger.exception('publication_step failed')
        state.update(stage='halted', intent=None,
                     reason=exc.code if isinstance(exc, Halt) else 'publication_failed')
        ledger.save(state['flow_key'], state)
    return public_state(state)


def flow_publication_step(ledger, state, policy, runtime_factory):
    from plugins.fleet_lifecycle.flow import public_state
    from plugins.fleet_lifecycle.flow_source import checked
    from plugins.fleet_lifecycle.intake import project_policy
    try:
        plan, runtime = checked(state, policy, runtime_factory)
        project = project_policy(policy, plan.data['branch'].split('/', 1)[0], board=state['board'])
        if 'release' not in project:
            return {**public_state(state), 'capability_gap': 'publication'}
        from plugins.fleet_lifecycle.production import STAGES as PRODUCTION_STAGES, production_step
        if state['stage'] in PRODUCTION_STAGES:
            return production_step(ledger, state, plan, runtime, project['release'])
        if state['stage'] in {'prepare_merge', 'awaiting_merge', 'merge_workspace', 'merge_stage', 'prepare_production'}:
            from plugins.fleet_lifecycle.merge_stage import merge_step
            return merge_step(ledger, state, plan, runtime, project['release'])
        if state['stage'] in {'awaiting_ready', 'ready_apply'}:
            from plugins.fleet_lifecycle.ready import ready_step
            return ready_step(ledger, state, plan, runtime, project['release'])
        return publication_step(ledger, state, plan, runtime, project['release'])
    except Exception as exc:
        # Preserve the last durable intent on process interruption; the next
        # tick reconciles committed metadata instead of spending authority again.
        if isinstance(exc, Halt) and exc.code == 'interrupted_action':
            raise
        if not isinstance(exc, _FailureHalt):
            logger.exception('flow_publication_step failed')
        state.update(stage='halted', intent=None,
                     reason=exc.code if isinstance(exc, Halt) else 'publication_failed')
        ledger.save(state['flow_key'], state)
        return public_state(state)
