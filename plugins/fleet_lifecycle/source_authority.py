"""Durable, one-shot source execution reservation, not a runnable supervisor.

An owner must perform fresh deployment/runtime checks, persist its local intent,
then supply the exact reviewed package and a separate authenticated execution
request. This component neither creates that request nor claims/spawns work.
"""
from plugins.fleet_lifecycle.controller import (
    Halt, Native, canonical, digest, require, strict_json,
)
from plugins.fleet_lifecycle.flow_execution import validate_recipe

KIND = 'fleet_source_execution_consumed'


def execution_proof(plan, state):
    from plugins.fleet_lifecycle.reviewer import validate_verdict
    package = state.get('execution_package')
    require(digest(canonical(plan.data)) == plan.digest
            and state.get('task_id') == plan.data['task_id']
            and state.get('board') == plan.data['board']
            and isinstance(package, dict) and package.get('schema') == 1
            and package.get('plan_hash') == plan.digest
            and package.get('admission') == state.get('admission'), 'source_execution_package_changed')
    validate_recipe(package['recipe'])
    package_hash = digest(canonical(package))
    require(package_hash == state.get('execution_package_hash'), 'source_execution_package_changed')
    binding = {'phase': 'execution_scope_review', 'base': plan.data['base'], 'head': plan.data['base'],
               'diff_hash': package_hash, 'manifest_hash': plan.digest}
    review = state.get('execution_review')
    require(isinstance(review, dict) and review.get('verdict') == 'APPROVE', 'flow_scope_not_reviewed')
    validate_verdict({key: review.get(key) for key in (*binding, 'verdict', 'findings')}, binding)
    return 'fleet-source-execution-v1:' + digest(canonical({
        'schema': 1, 'source_sha': plan.data['source_sha'], 'plan_hash': plan.digest,
        'package_hash': package_hash, 'review_receipt_hash': review['receipt_hash'],
        'scope': 'one bounded owned source attempt; no publication, merge or production authority',
    }))


def reserve_source_execution(plan, state, gate_task_id, request_event_id, local_effects):
    """Commit/read back native consumption BEFORE invoking local effects.

    Reply loss, local journal deletion, new gates or callback failure cannot
    renew spent source authority. An uncertain post-commit result is not retried.
    """
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_human_gate import latest_gate
    from plugins.fleet_lifecycle.flow_admission import admission_registration
    proof = execution_proof(plan, state)
    require(callable(local_effects) and isinstance(gate_task_id, str) and gate_task_id
            and gate_task_id not in {state['task_id'], plan.data['gate']['task_id']}
            and type(request_event_id) is int and request_event_id > 0, 'source_execution_not_approved')
    require(admission_registration(state, plan) == state['admission'], 'flow_admission_readback_failed')
    payload = {'request_event_id': request_event_id, 'gate_task_id': gate_task_id,
               'plan_hash': plan.digest, 'package_hash': state['execution_package_hash'], 'proof': proof}
    native = Native(plan)
    with native.connect(True) as conn:
        conn.execute('PRAGMA synchronous=FULL')
        conn.execute('BEGIN IMMEDIATE')
        try:
            observed = latest_gate(conn, gate_task_id, 'push')
            expected = {'actor': plan.data['gate']['actor'], 'decision': 'approve', 'platform': 'slack',
                        'request_event_id': request_event_id, 'sha': plan.data['source_sha'], 'stage': 'push'}
            require(observed is not None and observed['request_event_id'] == request_event_id
                    and observed['request']['sha'] == plan.data['source_sha']
                    and observed['request']['tests'] == proof
                    and observed['request']['reviewer_verdict'] == 'APPROVE'
                    and observed['decision'] == expected, 'source_execution_not_approved')
            require(conn.execute('SELECT 1 FROM task_events WHERE kind=? AND '
                                 '(task_id=? OR json_extract(payload,\'$.request_event_id\')=?) LIMIT 1',
                                 (KIND, state['task_id'], request_event_id)).fetchone() is None,
                    'source_execution_already_consumed')
            row = native.task(conn, True)
            require(row['status'] == 'blocked' and row['current_step_key'] == 'waiting_source'
                    and all(row[key] is None for key in ('claim_lock', 'current_run_id', 'worker_pid'))
                    and conn.execute('SELECT 1 FROM task_runs WHERE task_id=?',
                                     (state['task_id'],)).fetchone() is None, 'source_execution_native_changed')
            admitted = conn.execute('SELECT payload FROM task_events WHERE id=? AND task_id=? AND kind=?',
                                    (state['admission']['native_event'], state['task_id'],
                                     'fleet_controller_admitted')).fetchone()
            require(admitted is not None and strict_json(admitted['payload'])['frozen'] == Native.frozen(row),
                    'source_execution_native_changed')
            kb._append_event(conn, state['task_id'], KIND, payload)
            event = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    with native.connect() as conn:
        record = conn.execute('SELECT task_id,kind,payload FROM task_events WHERE id=?', (event,)).fetchone()
        require(record is not None and record['task_id'] == state['task_id'] and record['kind'] == KIND
                and strict_json(record['payload']) == payload, 'source_execution_consumption_readback_failed')
    try:
        local_effects()
    except Exception as exc:
        raise Halt('source_execution_effects_failed') from exc
    return {'status': 'SOURCE_EXECUTION_AUTHORITY_CONSUMED', 'consumption_event': event,
            'request_event_id': request_event_id, 'plan_hash': plan.digest,
            'package_hash': state['execution_package_hash']}
