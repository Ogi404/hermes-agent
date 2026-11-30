"""Owner-confirmed live acceptance, verified source closure and native completion."""
import subprocess

from . import production, production_observation, publication, ready, merge_stage
from .controller import Halt, Native, canonical, digest, fields, require, strict_json
from .failure_logging import failure_logger

logger = failure_logger(__name__)
KIND = 'fleet_live_acceptance_consumed'
STAGES = {'awaiting_live_acceptance', 'awaiting_live_decision', 'delivery_source', 'delivery_native'}
TERMINAL = {'delivered', 'delivery_attention_required'}


def validate_recipe(recipe):
    fields(recipe, 'schema mode completed_state')
    require(type(recipe['schema']) is int and recipe['schema'] == 1
            and recipe['mode'] == 'owner_live_then_linear'
            and isinstance(recipe['completed_state'], str) and 0 < len(recipe['completed_state']) <= 120
            and not any(ord(char) < 32 for char in recipe['completed_state']), 'invalid_plan')


def _verified(state, plan, runtime, recipe, publisher_factory, observer_factory, stager_factory):
    runtime.principal(); runtime.identity()
    registered = publication.registered_source(plan)
    publication.reserved(plan, registered, recipe, state['publication'])
    ready.reserved(plan, state['publication'], recipe, state['ready'])
    merge_stage.reserved(plan, state, recipe); production._reserved(plan, state)
    require(state['production_scope'] == production._scope(plan, state, recipe, state['production_scope']['baseline']),
            'delivery_production_changed')
    if publisher_factory is None:
        from .production_github import GitHubProduction
        publisher_factory = GitHubProduction
    if observer_factory is None:
        from .production_firebase import FirebaseObservation
        observer_factory = FirebaseObservation
    if stager_factory is None:
        from .merge_git import GitMergeStager
        stager_factory = GitMergeStager
    artifact = merge_stage.checked_artifact(stager_factory(plan, runtime, registered).inspect(), plan, state, registered)
    require(artifact == state['merge_artifact'], 'delivery_artifact_changed')
    remote = publisher_factory(plan, runtime, recipe)
    require(remote.inspect_source(registered) == {'target': artifact['sha'], 'branch': registered['head']},
            'delivery_remote_changed')
    remote.verify_merged(state['publication']['pr'], registered['head'], state['publication']['body'], artifact)
    hosted = production_observation.rollout(recipe, observer_factory(plan, runtime, recipe).observe(), artifact['sha'])
    require(hosted.get('status') == 'hosted_verified' and hosted == state['hosted'], 'delivery_hosted_changed')
    return registered


def _contract(plan, registered):
    from hermes_cli.kanban_contract_guard import _extract_contract
    with Native(plan).connect() as conn:
        row = Native(plan).task(conn, True)
        require(Native.frozen(row) == registered['frozen'] and row['status'] == 'review'
                and row['current_run_id'] is None and row['claim_lock'] is None and row['worker_pid'] is None,
                'delivery_native_changed')
        Native(plan).no_workers(conn)
        contract, error = _extract_contract(row['body'])
    require(error is None, 'delivery_source_changed')
    return contract


def _source_before(value, contract):
    require(isinstance(value, dict) and set(value) == {'detail', 'normalized'}
            and isinstance(value['detail'], dict) and isinstance(value['normalized'], dict)
            and len(canonical(value)) <= 192*1024, 'delivery_source_changed')
    require({key: data for key, data in value['normalized'].items() if key != 'fetched_at'}
            == {key: data for key, data in contract.items() if key != 'fetched_at'}, 'delivery_source_changed')
    raw = value['detail']
    for target, source in {'id':'issue_id', 'uuid':'linear_id', 'title':'title', 'description':'description',
                           'status':'status', 'url':'url', 'labels':'labels', 'relations':'relations', 'updatedAt':'source_updated_at'}.items():
        require(raw.get(target) == contract[source], 'delivery_source_changed')
    require(raw.get('statusType') != 'completed', 'delivery_source_already_completed')


def _source_after(value, state, recipe):
    require(isinstance(value, dict) and set(value) == {'detail', 'normalized'}
            and isinstance(value['detail'], dict) and isinstance(value['normalized'], dict)
            and len(canonical(value)) <= 192*1024, 'delivery_source_changed')
    before = state['delivery_scope']['source_before']
    raw, old = value['detail'], before['detail']
    require({key:data for key,data in raw.items() if key not in {'status','statusType','updatedAt','completedAt'}}
            == {key:data for key,data in old.items() if key not in {'status','statusType','updatedAt','completedAt'}},
            'delivery_source_changed')
    changed = {'status','source_updated_at','fetched_at','contract_sha256'}
    require({key:data for key,data in value['normalized'].items() if key not in changed}
            == {key:data for key,data in before['normalized'].items() if key not in changed}, 'delivery_source_changed')
    require(raw.get('status') == value['normalized'].get('status') == recipe['delivery']['completed_state']
            and raw.get('statusType') == 'completed' and isinstance(raw.get('completedAt'), str)
            and bool(raw['completedAt']) and isinstance(raw.get('updatedAt'), str) and bool(raw['updatedAt']),
            'delivery_source_not_completed')
    from hermes_cli.kanban_contract_guard import _contract_hash
    require(value['normalized'].get('source_updated_at') == raw['updatedAt']
            and value['normalized'].get('contract_sha256') == _contract_hash(value['normalized']), 'delivery_source_changed')


def _proof(state):
    return 'LIVE_ACCEPTANCE_SOURCE_AND_NATIVE_CLOSURE_NO_DEPLOY:' + digest(canonical(state['delivery_scope']))


def _matches(plan, state, gate):
    require(gate is not None and gate['request']['stage'] == 'merge'
            and gate['request']['sha'] == state['merge_artifact']['sha']
            and gate['request']['pr_url'] == state['publication']['pr']['url']
            and gate['request']['tests'] == _proof(state) and gate['request']['reviewer_verdict'] == 'APPROVE'
            and gate['request']['requested_by'] == plan.data['profiles']['director']['name'], 'delivery_gate_changed')


def _gate(plan, state, conn):
    from hermes_cli.kanban_human_gate import latest_gate
    row = conn.execute('SELECT * FROM tasks WHERE id=?', (state['delivery_gate']['task_id'],)).fetchone()
    require(row is not None and Native.frozen(dict(row)) == state['delivery_gate']['frozen'], 'delivery_gate_changed')
    gate = latest_gate(conn, row['id'], 'merge'); _matches(plan, state, gate)
    require(gate['request_event_id'] == state['delivery_gate']['request_event_id'], 'delivery_gate_changed')
    return gate


def _approved(plan, state, gate):
    decision = gate['decision']
    if decision is None: return False
    expected = {'actor':plan.data['gate']['actor'], 'platform':'slack', 'stage':'merge',
                'sha':state['merge_artifact']['sha'], 'request_event_id':state['delivery_gate']['request_event_id']}
    require(isinstance(decision, dict) and all(decision.get(key) == value for key,value in expected.items())
            and decision.get('decision') in {'approve','hold','reject'}, 'delivery_approval_invalid')
    if decision['decision'] == 'hold': return False
    require(decision['decision'] == 'approve', 'delivery_rejected')
    return True


def _request(ledger, state, plan):
    from hermes_cli import kanban_db as kb, kanban_db_notify as notify
    from hermes_cli.kanban_human_gate import latest_gate, request_gate
    key = 'fleet-live-acceptance:' + digest(canonical(state['delivery_scope']))
    body = ('LIVE ACCEPTANCE by owner: confirm the intended feature at the exact hosted source/URL. '
            'Then close only the bound source issue and native task, with readback. No deploy, retry, policy change or rollback. '
            'Scope: '+canonical(state['delivery_scope']).decode())
    with Native(plan).connect(True) as conn:
        with kb.write_txn(conn):
            row = conn.execute('SELECT * FROM tasks WHERE idempotency_key=?', (key,)).fetchone()
            if row is None:
                require(state['intent'] == 'create_live_gate', 'delivery_gate_ambiguous')
                task_id = kb.create_task(conn, title='LIVE ACCEPTANCE: '+plan.data['task_id'], body=body,
                    created_by='trusted-controller', workspace_kind='scratch', initial_status='blocked', idempotency_key=key)
                route = plan.data['slack']
                notify.add_notify_sub(conn, task_id=task_id, platform='slack', chat_id=route['channel'], thread_id=route['thread'],
                    chat_type='channel', notifier_profile=route['profile'], delivery_mode='notify',
                    delivery_metadata={'slack_team_id':route['team']}, allow_nested=True)
                row = conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            require(row['body'] == body and row['status'] == 'blocked' and row['created_by'] == 'trusted-controller',
                    'delivery_gate_changed')
            frozen, task_id = Native.frozen(row), row['id']
    if 'delivery_gate' in state:
        require(state['delivery_gate']['task_id'] == task_id and state['delivery_gate']['frozen'] == frozen, 'delivery_gate_changed')
    state['delivery_gate'] = {'task_id':task_id, 'frozen':frozen}
    state['intent'] = 'request_live_gate'; ledger.save(state['flow_key'], state)
    with Native(plan).connect(True) as conn:
        gate = latest_gate(conn, task_id, 'merge')
        if gate is None:
            request_gate(conn, task_id, stage='merge', sha=state['merge_artifact']['sha'], pr_url=state['publication']['pr']['url'],
                tests=_proof(state), reviewer_verdict='APPROVE', requested_by=plan.data['profiles']['director']['name'])
    with Native(plan).connect() as conn: gate = latest_gate(conn, task_id, 'merge')
    _matches(plan, state, gate)
    state['delivery_gate']['request_event_id'] = gate['request_event_id']
    state.update(stage='awaiting_live_decision', intent=None); ledger.save(state['flow_key'], state)


def _payload(plan, state):
    return {'plan_hash':plan.digest, 'gate_task_id':state['delivery_gate']['task_id'],
            'request_event_id':state['delivery_gate']['request_event_id'], 'scope_hash':digest(canonical(state['delivery_scope']))}


def _reserve(plan, state, registered, recover):
    from hermes_cli import kanban_db as kb
    expected = _payload(plan, state)
    with Native(plan).connect(True) as conn:
        conn.execute('PRAGMA synchronous=FULL'); conn.execute('BEGIN IMMEDIATE')
        try:
            require(_approved(plan, state, _gate(plan, state, conn)), 'delivery_approval_invalid')
            row = Native(plan).task(conn, True)
            require(Native.frozen(row) == registered['frozen'] and row['status'] == 'review'
                    and row['current_run_id'] is None and row['claim_lock'] is None and row['worker_pid'] is None,
                    'delivery_native_changed')
            Native(plan).no_workers(conn)
            rows = conn.execute('SELECT id,task_id,payload FROM task_events WHERE kind=? AND '
                '(task_id=? OR json_extract(payload,\'$.request_event_id\')=?)',
                (KIND,plan.data['task_id'],expected['request_event_id'])).fetchall()
            if rows:
                require(recover and len(rows) == 1 and rows[0]['task_id'] == plan.data['task_id']
                        and strict_json(rows[0]['payload']) == expected, 'delivery_already_consumed')
                event = rows[0]['id']
            else:
                kb._append_event(conn, plan.data['task_id'], KIND, expected)
                event = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
            conn.commit()
        except BaseException:
            conn.rollback(); raise
    return {'consumption_event':event, 'payload':expected}


def _reserved(plan, state):
    expected = _payload(plan, state)
    require(state['delivery']['payload'] == expected, 'delivery_identity_changed')
    with Native(plan).connect() as conn:
        event = conn.execute('SELECT task_id,kind,payload FROM task_events WHERE id=?', (state['delivery']['consumption_event'],)).fetchone()
        require(event is not None and event['task_id'] == plan.data['task_id'] and event['kind'] == KIND
                and strict_json(event['payload']) == expected, 'delivery_consumption_changed')
        require(_approved(plan, state, _gate(plan, state, conn)), 'delivery_approval_invalid')


def _close_source(ledger, state, plan, recipe, source):
    value = source.inspect()
    before = state['delivery_scope']['source_before']
    if value == before:
        if state['intent'] == 'close_source':
            count = state.get('delivery_uncertain_readbacks', 0)
            require(type(count) is int and 0 <= count < 3, 'delivery_readback_budget_changed')
            state['delivery_uncertain_readbacks'] = count+1
            if count+1 == 3: state.update(stage='delivery_attention_required', reason='delivery_source_update_uncertain')
            ledger.save(state['flow_key'], state); return
        require(state['intent'] is None, 'delivery_intent_invalid')
        state['intent'] = 'close_source'; ledger.save(state['flow_key'], state)
        source.complete(); value = source.inspect()
    require(state['intent'] == 'close_source', 'delivery_source_changed')
    _source_after(value, state, recipe)
    require(source.inspect() == value, 'delivery_source_changed')
    state.update(stage='delivery_native', intent=None, source_closed=value); ledger.save(state['flow_key'], state)


def _completion_text(state):
    return 'LIVE_ACCEPTED merge={} scope={} source={}'.format(state['merge_artifact']['sha'],
        digest(canonical(state['delivery_scope'])), state['delivery_scope']['contract']['issue_id'])


def _native_done(plan, state):
    with Native(plan).connect() as conn:
        row = conn.execute('SELECT * FROM tasks WHERE id=?', (plan.data['task_id'],)).fetchone()
        require(row is not None and Native.frozen(row) == state['delivery_scope']['native_frozen'], 'delivery_native_changed')
        if row['status'] != 'done': return None
        require(state['intent'] == 'complete_native' and row['result'] == _completion_text(state)
                and row['claim_lock'] is None and row['current_run_id'] is None and row['worker_pid'] is None,
                'delivery_native_changed')
        events = conn.execute('SELECT id,payload FROM task_events WHERE task_id=? AND kind=?',
                              (plan.data['task_id'],'completed')).fetchall()
        require(len(events) == 1 and strict_json(events[0]['payload'])['summary'] == _completion_text(state), 'delivery_native_changed')
        Native(plan).subscription(conn)
        return events[0]['id']


def _finish(ledger, state, plan, event):
    state['delivery_receipt'] = {'source_status':state['source_closed']['detail']['status'],
        'issue_id':state['delivery_scope']['contract']['issue_id'], 'merge_sha':state['merge_artifact']['sha'],
        'acceptance_event':state['delivery']['consumption_event'], 'native_completed_event':event,
        'notification':'native_completed_event_queued_not_delivery_confirmation'}
    state.update(stage='delivered', intent=None); ledger.save(state['flow_key'], state)


def _complete_native(plan, state):
    """Retry only an owned pending local completion, never a reopened task."""
    import sqlite3
    from hermes_cli import kanban_db as kb
    native = Native(plan)
    try:
        with native.connect(True) as conn:
            row = native.task(conn, True)
            require(Native.frozen(row) == state['delivery_scope']['native_frozen'] and row['status'] == 'review'
                    and all(row[key] is None for key in ('claim_lock', 'current_run_id', 'worker_pid')),
                    'delivery_native_changed')
            native.no_workers(conn)
            require(conn.execute('SELECT 1 FROM task_events WHERE task_id=? AND kind=?',
                                 (plan.data['task_id'], 'completed')).fetchone() is None
                    and conn.execute('SELECT 1 FROM task_runs WHERE task_id=? AND outcome=?',
                                     (plan.data['task_id'], 'completed')).fetchone() is None,
                    'delivery_native_changed')
            require(kb.complete_task(conn, plan.data['task_id'], result=_completion_text(state), summary=_completion_text(state),
                metadata={'published_pr':state['publication']['pr']['url'], 'delivery_scope_hash':digest(canonical(state['delivery_scope'])),
                          'source_closed':state['source_closed']['detail']['url'], 'accepted_merge':state['merge_artifact']['sha']},
                fire_lifecycle_hook=False), 'delivery_native_incomplete')
    except sqlite3.OperationalError as exc:
        if getattr(exc, 'sqlite_errorcode', -1) & 255 not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            raise
        raise OSError('native completion temporarily unavailable') from exc


def delivery_step(ledger, state, plan, runtime, recipe, *, policy, source_factory=None,
                  publisher_factory=None, observer_factory=None, stager_factory=None):
    from .flow import public_state
    if state['stage'] in TERMINAL: return public_state(state)
    try:
        runtime.principal(); publication.validate_recipe(recipe)
        require(state['stage'] in STAGES, 'delivery_stage_invalid')
        if 'delivery' not in recipe: return {**public_state(state), 'capability_gap':'live_acceptance'}
        if state['stage'] == 'delivery_native':
            _reserved(plan, state)
            event = _native_done(plan, state)
            if event is not None:
                _finish(ledger, state, plan, event); return public_state(state)
        registered = _verified(state, plan, runtime, recipe, publisher_factory, observer_factory, stager_factory)
        contract = _contract(plan, registered)
        if source_factory is None:
            from .delivery_linear import LinearClosure
            source_factory = LinearClosure
        source = source_factory(plan, runtime, recipe, policy, contract)
        phase = state['stage']
        if phase == 'awaiting_live_acceptance':
            before = source.inspect(); _source_before(before, contract)
            scope = {'plan_hash':plan.digest, 'recipe_hash':digest(canonical(recipe)), 'contract':contract,
                'source_before':before, 'hosted':state['hosted'], 'merge_artifact':state['merge_artifact'],
                'production_event':state['production']['consumption_event'], 'native_frozen':registered['frozen']}
            if 'delivery_scope' in state: require(state['delivery_scope'] == scope, 'delivery_scope_changed')
            else:
                state.update(delivery_scope=scope, intent='create_live_gate'); ledger.save(state['flow_key'], state)
            _request(ledger, state, plan)
        elif phase == 'awaiting_live_decision':
            require(source.inspect() == state['delivery_scope']['source_before'], 'delivery_source_changed')
            with Native(plan).connect() as conn: approved = _approved(plan, state, _gate(plan, state, conn))
            if approved:
                require(state['intent'] in {None,'consume_live'}, 'delivery_intent_invalid')
                recover = state['intent'] == 'consume_live'; state['intent'] = 'consume_live'; ledger.save(state['flow_key'], state)
                state['delivery'] = _reserve(plan, state, registered, recover); _reserved(plan, state)
                state.update(stage='delivery_source', intent=None); ledger.save(state['flow_key'], state)
        else:
            _reserved(plan, state)
            require(state['delivery_scope']['recipe_hash'] == digest(canonical(recipe))
                    and state['delivery_scope']['contract'] == contract, 'delivery_scope_changed')
            if phase == 'delivery_source': _close_source(ledger, state, plan, recipe, source)
            else:
                _source_after(source.inspect(), state, recipe)
                require(source.inspect() == state['source_closed'], 'delivery_source_changed')
                require(state['intent'] in {None, 'complete_native'}, 'delivery_native_ambiguous')
                state['intent'] = 'complete_native'; ledger.save(state['flow_key'], state)
                _complete_native(plan, state)
                event = _native_done(plan, state); require(event is not None, 'delivery_native_incomplete')
                _finish(ledger, state, plan, event)
    except (OSError, subprocess.TimeoutExpired) as exc:
        state['delivery_error'] = type(exc).__name__; ledger.save(state['flow_key'], state)
    except Exception as exc:
        if isinstance(exc, Halt) and exc.code == 'interrupted_action':
            raise
        if not isinstance(exc, Halt): logger.exception('delivery_step failed')
        state.update(stage='halted', reason=exc.code if isinstance(exc, Halt) else 'delivery_failed')
        ledger.save(state['flow_key'], state)
    return public_state(state)


def flow_delivery_step(ledger, state, policy, runtime_factory=None):
    from .controller import Plan
    from .runtime import Runtime
    from .intake import project_policy
    from .flow import public_state
    try:
        plan = Plan.load(state['staging']['plan_path'])
        require(plan.digest == state['staging']['plan_hash'] and plan.data == state['staged_plan'], 'flow_identity_changed')
        runtime = (runtime_factory or Runtime)(plan)
        runtime.principal(); runtime.installation_identity()
        project = project_policy(policy, plan.data['branch'].split('/',1)[0], board=state['board'])
        if not isinstance(project.get('release'), dict) or 'delivery' not in project['release']:
            return {**public_state(state), 'capability_gap':'live_acceptance'}
        return delivery_step(ledger, state, plan, runtime, project['release'], policy=policy)
    except Exception as exc:
        if isinstance(exc, Halt) and exc.code == 'interrupted_action':
            raise
        if not isinstance(exc, Halt): logger.exception('flow_delivery_step failed')
        state.update(stage='halted', reason=exc.code if isinstance(exc, Halt) else 'delivery_failed')
        ledger.save(state['flow_key'], state)
        return public_state(state)
