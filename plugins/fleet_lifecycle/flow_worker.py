"""Finite recurring consumer for explicitly enrolled flows, inactive by default.

An authorised Director-owned schedule may poll only separately gated stages.
Import/discovery starts no work. Retained history is never deleted or replayed.
"""
from __future__ import annotations

import datetime
from pathlib import Path
import sqlite3

from plugins.fleet_lifecycle.controller import (
    Halt, Ledger, canonical, digest, read_regular, require, safe_path, strict_json,
)
from plugins.fleet_lifecycle.production import STAGES as PRODUCTION_STAGES
from plugins.fleet_lifecycle.delivery import STAGES as DELIVERY_STAGES


RUNNABLE = frozenset({'scope_review', 'prepare_eligibility', 'awaiting_eligibility',
                      'fresh_staging', 'admission_scope_review', 'request_admission', 'awaiting_admission',
                      'prepare_execution', 'execution_scope_review', 'prepare_execution_gate',
                      'awaiting_execution', 'source_running', 'continue_verification', 'source_cleanup', 'awaiting_publication',
                      'publication_push', 'publication_pr', 'publication_ready', 'awaiting_ready', 'ready_apply', 'prepare_merge', 'awaiting_merge', 'merge_workspace', 'merge_stage'})
PUBLICATION_STAGES = frozenset({'awaiting_publication', 'publication_push', 'publication_pr',
                               'publication_ready', 'awaiting_ready', 'ready_apply'})
MERGE_STAGES = frozenset({'prepare_merge', 'awaiting_merge', 'merge_workspace', 'merge_stage'})
SCAN_WINDOW = 32


def _recipe(project, path):
    value = project
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return False
        value = value[key]
    return True


def _pollable(policy, state):
    stage = state['stage']
    if stage not in RUNNABLE | PRODUCTION_STAGES | DELIVERY_STAGES:
        return False
    projects = [project for project in policy['projects'] if project['board'] == state['board']
                and project['slug'] == state['held_scope']['plan']['branch'].split('/', 1)[0]]
    requirements = [path for stages, path in (
        ({'prepare_execution'}, ('source_execution',)),
        (PUBLICATION_STAGES, ('release',)), (MERGE_STAGES, ('release', 'merge')),
        (PRODUCTION_STAGES, ('release', 'production')), (DELIVERY_STAGES, ('release', 'delivery')),
    ) if stage in stages]
    return all(any(_recipe(project, path) for project in projects) for path in requirements)


def _schedule_key(state):
    return state.get('last_polled_at', state['created_at']), state['flow_key']


def _scan_state(policy, key, raw):
    from plugins.fleet_lifecycle.flow import flow_identity
    state = strict_json(raw)
    require(isinstance(state, dict) and type(state.get('schema')) is int
            and state['schema'] == 1, 'flow_identity_changed')
    require(key == state.get('flow_key') == flow_identity(policy, state['board'], state['task_id']),
            'flow_identity_changed')
    require(state['binding']['policy_sha256'] == digest(canonical(policy)), 'flow_identity_changed')
    require(isinstance(state['stage'], str) and isinstance(state['created_at'], str)
            and isinstance(state.get('last_polled_at', state['created_at']), str)
            and isinstance(state['held_scope']['plan']['branch'], str), 'flow_identity_changed')
    return state


def enrolled(policy):
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    if not root.exists():
        return root, []
    safe_path(root, directory=True, private=True)
    path = safe_path(root / 'ledger.sqlite3', private=True)
    candidates, reports = [], []
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as conn:
        conn.execute('PRAGMA query_only=ON')
        # Stream retained history instead of making lifetime row count a fleet
        # capacity limit. Only the oldest eligible window is retained in RAM.
        cursor = conn.execute('SELECT hash,state FROM plans ORDER BY hash')
        while True:
            rows = cursor.fetchmany(SCAN_WINDOW)
            if not rows:
                break
            for key, raw in rows:
                try:
                    state = _scan_state(policy, key, raw)
                    if _pollable(policy, state):
                        candidates.append(state)
                        candidates.sort(key=_schedule_key)
                        del candidates[SCAN_WINDOW:]
                    elif state['stage'] != 'delivered' and len(reports) < SCAN_WINDOW:
                        reports.append(state)
                except (Halt, KeyError, TypeError):
                    if len(reports) < SCAN_WINDOW:
                        reports.append({'flow_key': key, 'stage': 'invalid', '_invalid': True, 'created_at': ''})
    # Reports consume neither the candidate window nor a runnable pass slot.
    return root, reports + candidates


def _worker_failure_reason(exc):
    if isinstance(exc, Halt):
        if exc.code == "interrupted_action":
            raise exc
        return exc.code
    return "flow_io_failed" if isinstance(exc, (OSError, sqlite3.Error)) else "flow_identity_changed"


def worker_pass(policy, *, max_steps=4):
    from plugins.fleet_lifecycle import flow
    require(type(max_steps) is int and 1 <= max_steps <= 8, 'invalid_plan')
    root, states = enrolled(policy)
    result = {'stage': 'flow_worker_pass', 'steps': 0, 'flows': [], 'execution_authorized': False}
    for state in states:
        if state.get('_invalid'):
            result['flows'].append({'flow_key': state['flow_key'], 'stage': 'invalid',
                                    'state': 'blocked', 'reason': 'flow_identity_changed'})
            continue
        try:
            if not _pollable(policy, state):
                result['flows'].append({'flow_key': state['flow_key'], 'stage': state['stage'],
                                        'state': 'halted' if state['stage'] == 'halted' else 'capability_gap'})
                continue
            if result['steps'] >= max_steps:
                break
            with Ledger(root) as ledger:
                if ledger is None:
                    result['flows'].append({'flow_key': state['flow_key'], 'state': 'busy', 'stage': state['stage']})
                    break
                current = ledger.load(state['flow_key'])
                require(current == state, 'flow_identity_changed')
                current['last_polled_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                ledger.save(state['flow_key'], current)
            result['steps'] += 1
            out = flow.tick_flow(policy, state['task_id'], board=state['board'])
            result['flows'].append({**out, 'state': 'halted' if out['stage'] == 'halted' else 'observed'})
            require(out.get("reason") != "interrupted_action", "interrupted_action")
        except (Halt, KeyError, TypeError, OSError, sqlite3.Error) as exc:
            result['flows'].append({'flow_key': state['flow_key'], 'stage': state['stage'],
                                    'state': 'blocked', 'reason': _worker_failure_reason(exc)})
    return result


def worker_command(args):
    from hermes_constants import get_hermes_home
    from hermes_cli.profiles import get_active_profile_name
    path = safe_path(get_hermes_home() / 'fleet-lifecycle-policy.json', private=True)
    policy = strict_json(read_regular(path, 128 * 1024))
    profile = policy['installation']['profiles']['director']
    require(get_hermes_home() == Path(profile['home']) and get_active_profile_name() == profile['name'],
            'flow_principal_changed')
    result = worker_pass(policy, max_steps=args.max_steps)
    print(canonical(result).decode())
    return 1 if any(item['state'] in {'halted', 'blocked', 'capability_gap'} for item in result['flows']) else 0
