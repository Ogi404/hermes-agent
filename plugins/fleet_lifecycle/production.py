"""Separate production authority before an auto-deploying target push."""
import subprocess

from . import merge_stage, production_observation, publication, ready
from .controller import Halt, Native, canonical, digest, fields, require, sha, strict_json
from .failure_logging import failure_logger

logger = failure_logger(__name__)
KIND = 'fleet_production_consumed'
STAGES = {'prepare_production', 'awaiting_production', 'production_publish', 'production_observe', 'awaiting_live_acceptance'}
SDK_FILES = {'package.json', 'lib/requireAuth.js', 'lib/gcp/apphosting.js',
             'lib/gcp/devConnect.js', 'lib/apiv2.js', 'lib/api.js'}


def validate_recipe(recipe):
    from .controller import absolute
    fields(recipe, 'schema mode project project_number region backend repository_resource root_directory '
           'live_url node_binary node_sha256 sdk_root sdk_version sdk_files')
    require(type(recipe['schema']) is int and recipe['schema'] == 1 and recipe['mode'] == 'firebase_branch_auto',
            'invalid_plan')
    for name in ['project', 'project_number', 'region', 'backend', 'repository_resource', 'root_directory', 'live_url', 'sdk_version']:
        require(isinstance(recipe[name], str) and bool(recipe[name]), 'invalid_plan')
    absolute(recipe['node_binary']); absolute(recipe['sdk_root']); sha(recipe['node_sha256'])
    require(isinstance(recipe['sdk_files'], dict) and set(recipe['sdk_files']) == SDK_FILES, 'invalid_plan')
    for value in recipe['sdk_files'].values(): sha(value)


def _proof(state):
    return 'PRODUCTION_EXACT_LOCAL_MERGE_AUTO_BRANCH_NO_FALLBACK_ROLLBACK:' + digest(canonical(state['production_scope']))


def _scope(plan, state, recipe, baseline):
    return {'plan_hash': plan.digest, 'head': state['publication']['head'], 'base': plan.data['base'],
            'artifact': state['merge_artifact'], 'merge_event': state['merge']['consumption_event'],
            'ready_event': state['ready']['consumption_event'],
            'publication_event': state['publication']['consumption_event'],
            'recipe_hash': digest(canonical(recipe)), 'baseline': baseline}


def _card(ledger, state, plan):
    from hermes_cli import kanban_db as kb, kanban_db_notify as notify
    key = 'fleet-production:' + digest(canonical(state['production_scope']))
    body = ('PRODUCTION only: one normal non-force target push of this locally staged merge, '
            'which triggers the observed hosting branch policy. GET-only rollout observation. '
            'No policy mutation, manual rollout, fallback, rollback, data mutation or visual acceptance. '
            'Scope: ' + canonical(state['production_scope']).decode())
    with Native(plan).connect(True) as conn:
        with kb.write_txn(conn):
            row = conn.execute('SELECT * FROM tasks WHERE idempotency_key=?', (key,)).fetchone()
            if row is None:
                require(state['intent'] == 'create_production_card', 'production_card_ambiguous')
                task_id = kb.create_task(conn, title='PRODUCTION exact staged merge: '+plan.data['task_id'],
                    body=body, created_by='trusted-controller', workspace_kind='scratch',
                    initial_status='blocked', idempotency_key=key)
                route = plan.data['slack']
                notify.add_notify_sub(conn, task_id=task_id, platform='slack', chat_id=route['channel'],
                    thread_id=route['thread'], chat_type='channel', notifier_profile=route['profile'],
                    delivery_mode='notify', delivery_metadata={'slack_team_id': route['team']}, allow_nested=True)
                row = conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            row = dict(row)
            require(row['body'] == body and row['status'] == 'blocked' and row['created_by'] == 'trusted-controller'
                    and row['claim_lock'] is None and row['current_run_id'] is None and row['worker_pid'] is None,
                    'production_card_changed')
    state['production_gate'] = {'task_id': row['id'], 'frozen': Native.frozen(row)}
    state['intent'] = 'request_production'; ledger.save(state['flow_key'], state)


def _matches(plan, state, gate):
    require(gate is not None and gate['request']['stage'] == 'merge'
            and gate['request']['sha'] == state['merge_artifact']['sha']
            and gate['request']['pr_url'] == state['publication']['pr']['url']
            and gate['request']['tests'] == _proof(state) and gate['request']['reviewer_verdict'] == 'APPROVE'
            and gate['request']['requested_by'] == plan.data['profiles']['director']['name'], 'production_gate_changed')


def _read_gate(plan, state, conn=None):
    from hermes_cli.kanban_human_gate import latest_gate
    if conn is None:
        with Native(plan).connect() as opened: return _read_gate(plan, state, opened)
    row = conn.execute('SELECT * FROM tasks WHERE id=?', (state['production_gate']['task_id'],)).fetchone()
    require(row is not None and Native.frozen(dict(row)) == state['production_gate']['frozen'], 'production_card_changed')
    gate = latest_gate(conn, state['production_gate']['task_id'], 'merge')
    _matches(plan, state, gate)
    require(gate['request_event_id'] == state['production_gate']['request_event_id'], 'production_gate_changed')
    return gate


def _approved(plan, state, gate):
    decision = gate['decision']
    if decision is None: return False
    expected = {'actor': plan.data['gate']['actor'], 'platform': 'slack', 'stage': 'merge',
                'request_event_id': state['production_gate']['request_event_id'], 'sha': state['merge_artifact']['sha']}
    require(isinstance(decision, dict) and all(decision.get(key) == value for key, value in expected.items())
            and decision.get('decision') in {'approve', 'hold', 'reject'}, 'production_approval_invalid')
    if decision['decision'] == 'hold': return False
    require(decision['decision'] == 'approve', 'production_rejected')
    return True


def _request(ledger, state, plan):
    from hermes_cli.kanban_human_gate import latest_gate, request_gate
    if 'production_gate' not in state: _card(ledger, state, plan)
    require(state['intent'] == 'request_production', 'production_intent_invalid')
    with Native(plan).connect(True) as conn:
        gate = latest_gate(conn, state['production_gate']['task_id'], 'merge')
        if gate is None:
            request_gate(conn, state['production_gate']['task_id'], stage='merge', sha=state['merge_artifact']['sha'],
                pr_url=state['publication']['pr']['url'], tests=_proof(state), reviewer_verdict='APPROVE',
                requested_by=plan.data['profiles']['director']['name'])
    with Native(plan).connect() as conn:
        gate = latest_gate(conn, state['production_gate']['task_id'], 'merge')
    _matches(plan, state, gate)
    state['production_gate']['request_event_id'] = gate['request_event_id']
    _read_gate(plan, state)
    state.update(stage='awaiting_production', intent=None); ledger.save(state['flow_key'], state)


def _payload(plan, state):
    return {'plan_hash': plan.digest, 'request_event_id': state['production_gate']['request_event_id'],
            'gate_task_id': state['production_gate']['task_id'], 'scope_hash': digest(canonical(state['production_scope'])),
            'merge_sha': state['merge_artifact']['sha']}


def _consume(plan, state, registered, *, recover):
    from hermes_cli import kanban_db as kb
    native, expected = Native(plan), _payload(plan, state)
    with native.connect(True) as conn:
        conn.execute('PRAGMA synchronous=FULL'); conn.execute('BEGIN IMMEDIATE')
        try:
            require(_approved(plan, state, _read_gate(plan, state, conn)), 'production_approval_invalid')
            row = native.task(conn, True)
            require(Native.frozen(row) == registered['frozen'] and row['status'] == 'review'
                    and row['claim_lock'] is None and row['current_run_id'] is None and row['worker_pid'] is None,
                    'production_source_changed')
            native.no_workers(conn)
            prior = conn.execute('SELECT id,task_id,payload FROM task_events WHERE kind=? AND '
                '(task_id=? OR json_extract(payload,\'$.request_event_id\')=?)',
                (KIND, plan.data['task_id'], expected['request_event_id'])).fetchall()
            if prior:
                require(recover and len(prior) == 1 and prior[0]['task_id'] == plan.data['task_id']
                        and strict_json(prior[0]['payload']) == expected, 'production_already_consumed')
                event = prior[0]['id']
            else:
                kb._append_event(conn, plan.data['task_id'], KIND, expected)
                event = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
            conn.commit()
        except BaseException:
            conn.rollback(); raise
    return event


def _reserved(plan, state):
    expected = _payload(plan, state)
    require(state['production']['payload'] == expected, 'production_identity_changed')
    with Native(plan).connect() as conn:
        row = conn.execute('SELECT task_id,kind,payload FROM task_events WHERE id=?',
            (state['production']['consumption_event'],)).fetchone()
    require(row is not None and row['task_id'] == plan.data['task_id'] and row['kind'] == KIND
            and strict_json(row['payload']) == expected, 'production_consumption_changed')
    require(_approved(plan, state, _read_gate(plan, state)), 'production_approval_invalid')


def _publish(ledger, state, plan, registered, remote, observer, recipe):
    expected = {'target': state['merge_artifact']['sha'], 'branch': registered['head']}
    observed = remote.inspect_source(registered)
    if observed == {'target': plan.data['base'], 'branch': registered['head']}:
        if state['intent'] == 'publish_production':
            prior = state.get('production_uncertain_readbacks', 0)
            require(type(prior) is int and 0 <= prior < 3, 'production_readback_budget_changed')
            state['production_uncertain_readbacks'] = prior + 1
            state['production_error'] = 'publication_uncertain_readback_only'
            if prior + 1 == 3:
                state.update(stage='production_attention_required', reason='production_target_push_uncertain')
            ledger.save(state['flow_key'], state)
            return
        require(state['intent'] is None, 'production_intent_invalid')
        remote.verify_pr(state['publication']['pr'], registered['head'], state['publication']['body'], draft=False)
        current = production_observation.baseline(recipe, observer.observe(), plan.data['base'])
        require(current == state['production_scope']['baseline'], 'production_baseline_changed')
        state['intent'] = 'publish_production'; ledger.save(state['flow_key'], state)
        remote.publish_merge(state['merge_artifact'])
        observed = remote.inspect_source(registered)
    require(observed == expected and state['intent'] == 'publish_production', 'production_remote_changed')
    state['production_publication'] = remote.verify_merged(state['publication']['pr'], registered['head'],
                                                          state['publication']['body'], state['merge_artifact'])
    state.update(stage='production_observe', intent=None); ledger.save(state['flow_key'], state)


def production_step(ledger, state, plan, runtime, recipe, *, publisher_factory=None, observer_factory=None, stager_factory=None):
    from .flow import public_state
    if state['stage'] == 'production_attention_required': return public_state(state)
    try:
        require(state['stage'] in STAGES, 'production_stage_invalid')
        runtime.principal(); runtime.identity(); publication.validate_recipe(recipe)
        if 'production' not in recipe: return {**public_state(state), 'capability_gap': 'production'}
        registered = publication.registered_source(plan)
        publication.reserved(plan, registered, recipe, state['publication'])
        ready.reserved(plan, state['publication'], recipe, state['ready']); merge_stage.reserved(plan, state, recipe)
        if stager_factory is None:
            from .merge_git import GitMergeStager
            stager_factory = GitMergeStager
        observed = merge_stage.checked_artifact(stager_factory(plan, runtime, registered).inspect(), plan, state, registered)
        require(observed == state['merge_artifact'], 'production_merge_artifact_changed')
        if publisher_factory is None:
            from .production_github import GitHubProduction
            publisher_factory = GitHubProduction
        if observer_factory is None:
            from .production_firebase import FirebaseObservation
            observer_factory = FirebaseObservation
        remote, observer = publisher_factory(plan, runtime, recipe), observer_factory(plan, runtime, recipe)
        phase = state['stage']
        if phase in {'prepare_production', 'awaiting_production'}:
            require(remote.inspect_source(registered) == {'target': plan.data['base'], 'branch': registered['head']},
                    'production_remote_changed')
            remote.verify_pr(state['publication']['pr'], registered['head'], state['publication']['body'], draft=False)
            baseline = production_observation.baseline(recipe, observer.observe(), plan.data['base'])
            scope = _scope(plan, state, recipe, baseline)
            if phase == 'prepare_production':
                if 'production_scope' in state: require(state['production_scope'] == scope, 'production_scope_changed')
                else:
                    state.update(production_scope=scope, intent='create_production_card'); ledger.save(state['flow_key'], state)
                _request(ledger, state, plan)
            else:
                require(state['production_scope'] == scope, 'production_scope_changed')
                if _approved(plan, state, _read_gate(plan, state)):
                    require(state['intent'] in {None, 'consume_production'}, 'production_intent_invalid')
                    recover = state['intent'] == 'consume_production'
                    state['intent'] = 'consume_production'; ledger.save(state['flow_key'], state)
                    event = _consume(plan, state, registered, recover=recover)
                    state['production'] = {'consumption_event': event, 'payload': _payload(plan, state)}
                    _reserved(plan, state)
                    state.update(stage='production_publish', intent=None); ledger.save(state['flow_key'], state)
        else:
            _reserved(plan, state)
            require(state['production_scope'] == _scope(plan, state, recipe, state['production_scope']['baseline']),
                    'production_scope_changed')
            if phase == 'production_publish': _publish(ledger, state, plan, registered, remote, observer, recipe)
            else:
                require(remote.inspect_source(registered) == {'target': state['merge_artifact']['sha'], 'branch': registered['head']},
                        'production_remote_changed')
                remote.verify_merged(state['publication']['pr'], registered['head'], state['publication']['body'], state['merge_artifact'])
                if phase == 'production_observe':
                    hosted = production_observation.rollout(recipe, observer.observe(), state['merge_artifact']['sha'])
                    state['hosting_observation'] = hosted
                    if hosted['status'] == 'hosted_verified': state.update(stage='awaiting_live_acceptance', hosted=hosted)
                    ledger.save(state['flow_key'], state)
    except (OSError, subprocess.TimeoutExpired) as exc:
        state['production_error'] = type(exc).__name__; ledger.save(state['flow_key'], state)
    except Exception as exc:
        if isinstance(exc, Halt) and exc.code == 'interrupted_action':
            raise
        if not isinstance(exc, Halt): logger.exception('production_step failed')
        state.update(stage='halted', reason=exc.code if isinstance(exc, Halt) else 'production_failed')
        ledger.save(state['flow_key'], state)
    return public_state(state)
