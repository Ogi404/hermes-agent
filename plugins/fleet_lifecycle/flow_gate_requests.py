"""Owned early native gate reconciliation; never decide or spend an approval."""
from .controller import Native, require


def carrier(conn, plan, row, *, title, body, key, recover):
    from hermes_cli.kanban_db_notify import list_notify_subs
    require(recover is True and row['idempotency_key'] == key and row['title'] == title and row['body'] == body
            and row['created_by'] == 'trusted-controller' and row['workspace_kind'] == 'scratch'
            and row['status'] == 'blocked' and row['claim_lock'] is None and row['current_run_id'] is None
            and row['worker_pid'] is None and row['workflow_template_id'] is None, 'flow_gate_carrier_changed')
    require(not conn.execute('SELECT 1 FROM task_runs WHERE task_id=?', (row['id'],)).fetchone(), 'flow_gate_carrier_changed')
    route = plan.data['slack']; rows = list_notify_subs(conn, row['id'])
    require(len(rows) == 1, 'flow_gate_carrier_changed')
    subscription = rows[0]
    expected = {'platform':'slack', 'chat_id':route['channel'], 'notifier_profile':route['profile'], 'delivery_mode':'notify'}
    require(all(subscription.get(key) == value for key,value in expected.items())
            and (subscription.get('thread_id') or '') == route['thread']
            and subscription.get('delivery_metadata') == {'slack_team_id':route['team']}, 'flow_gate_carrier_changed')
    return row['id'], Native.frozen(row)


def request(conn, plan, task_id, *, stage, sha, proof, recover):
    from hermes_cli.kanban_human_gate import latest_gate, request_gate
    observed = latest_gate(conn, task_id, stage)
    if observed is None:
        event, _ = request_gate(conn, task_id, stage=stage, sha=sha, tests=proof,
            reviewer_verdict='APPROVE', requested_by=plan.data['profiles']['director']['name'])
    else:
        require(recover is True, 'flow_gate_changed')
        event = observed['request_event_id']
    observed = latest_gate(conn, task_id, stage)
    expected = {'stage':stage, 'sha':sha, 'tests':proof, 'reviewer_verdict':'APPROVE',
                'requested_by':plan.data['profiles']['director']['name'], 'pr_url':''}
    require(observed is not None and observed['request_event_id'] == event and observed['request'] == expected,
            'flow_gate_changed')
    return event


def gate_step(ledger, state, policy, runtime_factory, reviewer_factory):
    from .flow import public_state
    allowed = {'prepare_eligibility':{None,'prepare_eligibility','request_eligibility_gate'},
               'request_admission':{None,'request_admission_gate'},
               'prepare_execution_gate':{None,'create_execution_gate','request_execution_gate'}}
    require('source_run' not in state and state['stage'] in allowed and state['intent'] in allowed[state['stage']],
            'flow_gate_intent_changed')
    try:
        if state['stage'] == 'prepare_eligibility':
            from .flow_eligibility import request_eligibility
            return request_eligibility(ledger, state, policy, runtime_factory)
        if state['stage'] == 'request_admission':
            from .flow_admission import admission_step
            return admission_step(ledger, state, policy, runtime_factory, reviewer_factory)
        from .flow_source import checked, request_execution
        plan, _runtime = checked(state, policy, runtime_factory)
        request_execution(ledger, state, plan)
        import datetime
        state['last_progress_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        ledger.save(state['flow_key'], state)
        return public_state(state)
    except OSError as exc:
        # Only local idempotent gate metadata is retried; no approval decision,
        # claim, source write, model call or external release effect is here.
        state['gate_request_error'] = type(exc).__name__
        ledger.save(state['flow_key'], state)
        return public_state(state)
