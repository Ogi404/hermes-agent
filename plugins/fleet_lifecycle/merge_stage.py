"""Separately approved local no-ff merge staging; target publication forbidden."""
import subprocess

from plugins.fleet_lifecycle.controller import (
    Halt, Native, canonical, digest, fields, require, sha, strict_json,
)
from plugins.fleet_lifecycle import publication, ready

from plugins.fleet_lifecycle.controller import Halt as _FailureHalt
from plugins.fleet_lifecycle.failure_logging import failure_logger
logger = failure_logger(__name__)

KIND = 'fleet_merge_staging_consumed'
STAGES = {'prepare_merge', 'awaiting_merge', 'merge_workspace', 'merge_stage', 'prepare_production'}


def validate_recipe(recipe):
    fields(recipe, 'schema mode')
    require(type(recipe['schema']) is int and recipe['schema'] == 1
            and recipe['mode'] == 'normal_git_no_ff', 'invalid_plan')


def proof(plan, state, recipe):
    return 'fleet-ready={} plan={} base={} merge-recipe={} STAGING_ONLY_TARGET_PUSH_WITHHELD_UNTIL_PRODUCTION'.format(
        state['ready']['consumption_event'], plan.digest, plan.data['base'], digest(canonical(recipe)))


def gate_matches(plan, state, recipe, gate):
    require(gate is not None and gate['request']['stage'] == 'merge'
            and gate['request']['sha'] == state['publication']['head']
            and gate['request']['pr_url'] == state['publication']['pr']['url']
            and gate['request']['tests'] == proof(plan, state, recipe)
            and gate['request']['reviewer_verdict'] == 'APPROVE'
            and gate['request']['requested_by'] == plan.data['profiles']['director']['name'], 'merge_gate_changed')


def read_gate(plan, state, recipe, conn=None):
    from hermes_cli.kanban_human_gate import latest_gate
    if conn is None:
        with Native(plan).connect() as opened:
            gate = latest_gate(opened, plan.data['task_id'], 'merge')
    else: gate = latest_gate(conn, plan.data['task_id'], 'merge')
    gate_matches(plan, state, recipe, gate)
    require(gate['request_event_id'] == state['merge_gate']['request_event_id'], 'merge_gate_changed')
    return gate


def approved(plan, state, gate):
    decision = gate['decision']
    if decision is None: return False
    expected = {'actor': plan.data['gate']['actor'], 'platform': 'slack', 'stage': 'merge',
                'request_event_id': state['merge_gate']['request_event_id'], 'sha': state['publication']['head']}
    require(isinstance(decision, dict) and all(decision.get(k) == v for k, v in expected.items())
            and decision.get('decision') in {'approve', 'hold', 'reject'}, 'merge_approval_invalid')
    if decision['decision'] == 'hold': return False
    require(decision['decision'] == 'approve', 'merge_rejected')
    return True


def request_gate(ledger, state, plan, recipe):
    from hermes_cli.kanban_human_gate import latest_gate, request_gate as request
    recovering = state['intent'] == 'request_merge'
    with Native(plan).connect() as conn: gate = latest_gate(conn, plan.data['task_id'], 'merge')
    if gate is None:
        require(state['intent'] is None, 'merge_request_ambiguous')
        state['intent'] = 'request_merge'; ledger.save(state['flow_key'], state)
        with Native(plan).connect(True) as conn:
            require(latest_gate(conn, plan.data['task_id'], 'merge') is None, 'merge_gate_changed')
            request(conn, plan.data['task_id'], stage='merge', sha=state['publication']['head'],
                    pr_url=state['publication']['pr']['url'], tests=proof(plan, state, recipe),
                    reviewer_verdict='APPROVE', requested_by=plan.data['profiles']['director']['name'])
        with Native(plan).connect() as conn: gate = latest_gate(conn, plan.data['task_id'], 'merge')
    else: require(recovering, 'merge_gate_changed')
    gate_matches(plan, state, recipe, gate)
    state['merge_gate'] = {'request_event_id': gate['request_event_id'], 'proof': proof(plan, state, recipe)}
    state.update(stage='awaiting_merge', intent=None); ledger.save(state['flow_key'], state)


def payload(plan, state, recipe):
    return {'request_event_id': state['merge_gate']['request_event_id'], 'plan_hash': plan.digest,
            'head': state['publication']['head'], 'base': plan.data['base'],
            'ready_event': state['ready']['consumption_event'],
            'publication_event': state['publication']['consumption_event'],
            'recipe_hash': digest(canonical(recipe))}


def consume(plan, state, recipe, registered, *, recover):
    from hermes_cli import kanban_db as kb
    native, expected = Native(plan), payload(plan, state, recipe)
    with native.connect(True) as conn:
        conn.execute('PRAGMA synchronous=FULL'); conn.execute('BEGIN IMMEDIATE')
        try:
            require(approved(plan, state, read_gate(plan, state, recipe, conn)), 'merge_approval_invalid')
            row = native.task(conn, True)
            require(Native.frozen(row) == registered['frozen'] and row['status'] == 'review'
                    and row['claim_lock'] is None and row['current_run_id'] is None
                    and row['worker_pid'] is None, 'merge_source_changed')
            native.no_workers(conn)
            prior = conn.execute('SELECT id,task_id,payload FROM task_events WHERE kind=? AND '
                '(task_id=? OR json_extract(payload,\'$.request_event_id\')=?)',
                (KIND, plan.data['task_id'], expected['request_event_id'])).fetchall()
            if prior:
                require(recover is True and len(prior) == 1 and prior[0]['task_id'] == plan.data['task_id']
                        and strict_json(prior[0]['payload']) == expected, 'merge_already_consumed')
                event = prior[0]['id']
            else:
                kb._append_event(conn, plan.data['task_id'], KIND, expected)
                event = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
            conn.commit()
        except BaseException:
            conn.rollback(); raise
    with native.connect() as conn:
        row = conn.execute('SELECT task_id,kind,payload FROM task_events WHERE id=?', (event,)).fetchone()
    require(row is not None and row['task_id'] == plan.data['task_id'] and row['kind'] == KIND
            and strict_json(row['payload']) == expected, 'merge_consumption_changed')
    return event


def reserved(plan, state, recipe):
    expected = payload(plan, state, recipe)
    require(state['merge']['payload'] == expected, 'merge_identity_changed')
    with Native(plan).connect() as conn:
        row = conn.execute('SELECT task_id,kind,payload FROM task_events WHERE id=?',
                           (state['merge']['consumption_event'],)).fetchone()
    require(row is not None and row['task_id'] == plan.data['task_id'] and row['kind'] == KIND
            and strict_json(row['payload']) == expected, 'merge_consumption_changed')
    require(approved(plan, state, read_gate(plan, state, recipe)), 'merge_approval_invalid')


def create_workspace(ledger, state, stager, plan):
    observed = stager.inspect()
    if observed is None:
        require(state['intent'] is None, 'merge_workspace_ambiguous')
        state['intent'] = 'create_merge_workspace'; ledger.save(state['flow_key'], state)
        stager.create(); observed = stager.inspect()
    else: require(state['intent'] == 'create_merge_workspace', 'merge_workspace_changed')
    require(observed is not None and observed['state'] == 'workspace' and observed['head'] == plan.data['base'],
            'merge_workspace_changed')
    state.update(stage='merge_stage', intent=None); ledger.save(state['flow_key'], state)


def checked_artifact(artifact, plan, state, registered):
    require(isinstance(artifact, dict) and artifact.get('state') == 'merged'
            and artifact['head'] == registered['head'] and artifact['base'] == plan.data['base']
            and artifact['parents'] == [plan.data['base'], registered['head']]
            and artifact['diff_hash'] == registered['snapshot']['diff_hash'], 'merge_artifact_changed')
    sha(artifact['sha'], 40); sha(artifact['tree'], 40)
    return artifact


def stage_local(ledger, state, stager, plan, registered):
    observed = stager.inspect()
    require(observed is not None, 'merge_workspace_changed')
    if observed['state'] == 'workspace':
        require(state['intent'] is None, 'merge_effect_ambiguous')
        state['intent'] = 'stage_merge'; ledger.save(state['flow_key'], state)
        stager.stage(); observed = stager.inspect()
    else: require(state['intent'] == 'stage_merge', 'merge_artifact_changed')
    state['merge_artifact'] = checked_artifact(observed, plan, state, registered)
    state.update(stage='prepare_production', intent=None); ledger.save(state['flow_key'], state)


def merge_step(ledger, state, plan, runtime, recipe, *, publisher_factory=None, stager_factory=None):
    from plugins.fleet_lifecycle.flow import public_state
    try:
        require(state['stage'] in STAGES, 'merge_stage_invalid')
        runtime.principal(); runtime.identity()
        publication.validate_recipe(recipe)
        if 'merge' not in recipe: return {**public_state(state), 'capability_gap': 'merge'}
        registered = publication.registered_source(plan); pub = state['publication']
        publication.reserved(plan, registered, recipe, pub)
        ready.reserved(plan, pub, recipe, state['ready'])
        if publisher_factory is None:
            from plugins.fleet_lifecycle.publication_github import GitHubPublication
            publisher_factory = GitHubPublication
        remote = publisher_factory(plan, runtime, recipe)
        require(remote.inspect_source(registered) == {'target': plan.data['base'], 'branch': registered['head']},
                'merge_remote_changed')
        remote.verify_pr(pub['pr'], pub['head'], pub['body'], draft=False)
        phase = state['stage']
        if phase == 'prepare_merge': request_gate(ledger, state, plan, recipe)
        elif phase == 'awaiting_merge':
            if approved(plan, state, read_gate(plan, state, recipe)):
                require(state['intent'] in {None, 'consume_merge'}, 'merge_intent_invalid')
                recover = state['intent'] == 'consume_merge'
                state['intent'] = 'consume_merge'; ledger.save(state['flow_key'], state)
                event = consume(plan, state, recipe, registered, recover=recover)
                state['merge'] = {'consumption_event': event, 'payload': payload(plan, state, recipe)}
                state.update(stage='merge_workspace', intent=None); ledger.save(state['flow_key'], state)
        else:
            reserved(plan, state, recipe)
            if stager_factory is None:
                from plugins.fleet_lifecycle.merge_git import GitMergeStager
                stager_factory = GitMergeStager
            stager = stager_factory(plan, runtime, registered)
            if phase == 'merge_workspace': create_workspace(ledger, state, stager, plan)
            elif phase == 'merge_stage': stage_local(ledger, state, stager, plan, registered)
            else:
                observed = checked_artifact(stager.inspect(), plan, state, registered)
                require(observed == state['merge_artifact'], 'merge_artifact_changed')
                return {**public_state(state), 'capability_gap': 'production'}
    except (OSError, subprocess.TimeoutExpired) as exc:
        state['merge_error'] = type(exc).__name__; ledger.save(state['flow_key'], state)
    except Exception as exc:
        if isinstance(exc, Halt) and exc.code == 'interrupted_action':
            raise
        if not isinstance(exc, _FailureHalt):
            logger.exception('merge_step failed')
        state.update(stage='halted', intent=None, reason=exc.code if isinstance(exc, Halt) else 'merge_failed')
        ledger.save(state['flow_key'], state)
    return public_state(state)
