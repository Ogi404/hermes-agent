"""Durable shared planning-to-admission flow, inactive until authorised activation.

Existing held tasks are enrolled, independently scope-reviewed, and advanced
through distinct eligibility and admission approvals by bounded CLI ticks. An
admitted task remains blocked with zero runs. Optional deployment-owned source
capabilities prepare and review an execution package; prepare_execution_gate is
still an explicit capability gap. Worker execution and release are not yet
implemented. No background work starts at import or registration.
"""
from __future__ import annotations

import copy
import datetime
from pathlib import Path

from plugins.fleet_lifecycle.controller import (
    Ledger, canonical, digest, read_regular, require, safe_path, strict_json, token,
)

from plugins.fleet_lifecycle.controller import Halt as _FailureHalt
from plugins.fleet_lifecycle.failure_logging import failure_logger
logger = failure_logger(__name__)


def flow_identity(policy, board, task_id):
    require(isinstance(policy, dict) and isinstance(policy.get('projects'), list), 'invalid_plan')
    token(board, r'[a-z0-9][a-z0-9_-]{0,79}')
    token(task_id, r't_[0-9a-f]{8}')
    require(any(isinstance(project, dict) and project.get('board') == board
                for project in policy['projects']), 'flow_project_not_allowed')
    return digest(canonical({'board': board, 'task_id': task_id}))


def public_state(state):
    result = {'stage': state['stage'], 'board': state['board'], 'task_id': state['task_id'],
            'flow_key': state['flow_key'], 'held_plan_hash': state['held_scope']['plan_hash'],
            'execution_authorized': False}
    if 'reason' in state:
        result['reason'] = state['reason']
    return result


def start_flow(policy, task_id, proposal, *, board, runtime_factory=None):
    """Enroll a fully validated held source once, without native/source writes."""
    from plugins.fleet_lifecycle.intake import prepare_held_scope, _read_source
    from plugins.fleet_lifecycle.controller import Native
    policy, proposal = copy.deepcopy(policy), copy.deepcopy(proposal)
    key = flow_identity(policy, board, task_id)
    before = _read_source(board, task_id)
    held_scope = prepare_held_scope(policy, task_id, proposal, board=board,
                                   runtime_factory=runtime_factory)
    require(_read_source(board, task_id) == before, 'flow_source_changed')
    plan = held_scope['plan']
    root = Path(plan['profiles']['director']['home']) / 'fleet-flows'
    # The preparation above performs real principal/installation/held-source
    # validation before any private flow ledger is created.
    binding = {'policy_sha256': digest(canonical(policy)), 'proposal_sha256': digest(canonical(proposal)),
               'held_plan_hash': held_scope['plan_hash']}
    source = Native.frozen(before)
    with Ledger(root) as ledger:
        require(ledger is not None, 'flow_busy')
        prior = ledger.load(key)
        if prior is not None:
            require(prior['binding'] == binding and prior['source'] == source, 'flow_identity_changed')
            require(prior['stage'] == 'scope_review' and prior['intent'] is None, 'flow_already_started')
            return public_state(prior)
        now = datetime.datetime.now(datetime.UTC).isoformat()
        state = {'schema': 1, 'flow_key': key, 'board': board, 'task_id': task_id,
                 'stage': 'scope_review', 'intent': None, 'binding': binding, 'source': source,
                 'proposal': proposal, 'held_scope': held_scope,
                 'attempts': [], 'owned': [], 'created_at': now, 'last_progress_at': now}
        ledger.save(key, state)
        require(ledger.load(key) == state, 'flow_state_readback_failed')
        return public_state(state)


def start_command(args):
    from hermes_constants import get_hermes_home
    policy_path = safe_path(get_hermes_home() / 'fleet-lifecycle-policy.json', private=True)
    policy = strict_json(read_regular(policy_path, 128 * 1024))
    proposal = strict_json(read_regular(Path(args.proposal), 64 * 1024))
    result = start_flow(policy, args.task, proposal, board=args.board)
    print(canonical(result).decode())
    return 0


def scope_envelope(state, runtime, *, phase='held_scope_review'):
    """Review proposed work, never mislabel it as implemented candidate bytes."""
    import ast
    require(phase in {'held_scope_review', 'admission_scope_review', 'execution_scope_review'}, 'review_failed')
    plan = state['held_scope']['plan'] if phase == 'held_scope_review' else state['staged_plan']
    plan_hash = digest(canonical(plan))
    context = []
    for entry in plan['context']:
        raw = runtime.git.base_blob(plan['base'], entry['path'])
        require(raw is not None and len(raw) <= 48 * 1024, 'review_failed')
        text = raw.decode('utf-8')
        if entry['functions']:
            nodes = [node for node in ast.parse(text).body
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                     and node.name in entry['functions']]
            require(len(nodes) == len(entry['functions']), 'review_failed')
            text = '\n\n'.join(ast.get_source_segment(text, node) for node in nodes)
        context.append({'path': entry['path'], 'base_context': text})
    from plugins.fleet_lifecycle.intake import _read_source
    from hermes_cli.kanban_contract_guard import _extract_contract
    row = _read_source(state['board'], state['task_id'])
    contract, error = _extract_contract(row['body'])
    require(error is None and digest(contract['description'].encode()) == plan['brief_sha256'],
            'flow_source_changed')
    binding = {'phase': phase, 'base': plan['base'], 'head': plan['base'],
               'diff_hash': digest(canonical(state['proposal'])), 'manifest_hash': plan_hash}
    envelope = {'review_kind': 'scope', 'binding': binding, 'context': context,
                'candidate': {'owner_brief': contract['description'], 'scope': state['proposal'],
                              'plan': plan},
                'verification': {'state': 'proposed_not_executed', 'recipe': plan.get('verification')}}
    if phase == 'held_scope_review':
        from plugins.fleet_lifecycle.review_context import held_review_evidence
        envelope['review_evidence'] = held_review_evidence(envelope, state, contract)
    if phase == 'execution_scope_review':
        require(state['execution_package_hash'] == digest(canonical(state['execution_package'])), 'flow_identity_changed')
        envelope['binding']['diff_hash'] = state['execution_package_hash']
        envelope['candidate']['execution_package'] = state['execution_package']
        from plugins.fleet_lifecycle.review_context import execution_review_evidence
        envelope['review_evidence'] = execution_review_evidence(envelope, state, runtime)
    require(len(canonical(envelope)) <= 192 * 1024, 'review_failed')
    return envelope


def _scope_review(ledger, state, runtime, reviewer_factory, *, phase='held_scope_review'):
    from plugins.fleet_lifecycle.reviewer import Reviewer, validate_verdict
    from plugins.fleet_lifecycle.controller import sha
    envelope = scope_envelope(state, runtime, phase=phase)
    prior_attempts = {'held_scope_review': [], 'admission_scope_review': ['held_scope_review'],
                      'execution_scope_review': ['held_scope_review', 'admission_scope_review']}[phase]
    require(state['attempts'] == prior_attempts, 'flow_review_already_attempted')
    state.update(intent=phase, attempts=[*prior_attempts, phase])
    ledger.save(state['flow_key'], state)
    runtime.plan = __import__('types').SimpleNamespace(data=runtime.p,
                                                      digest=envelope['binding']['manifest_hash'])
    def persist():
        ledger.save(state['flow_key'], state)
    runtime.persist = persist

    response = (reviewer_factory or Reviewer)(runtime).review(envelope, state)
    verdict = {key: response[key] for key in (*envelope['binding'], 'verdict', 'findings')}
    validate_verdict(verdict, envelope['binding'])
    require(verdict['verdict'] == 'APPROVE', 'review_rejected')
    usage = response.get('usage')
    require(isinstance(usage, dict) and set(usage) == {'prompt_tokens', 'completion_tokens', 'total_tokens'}
            and all(type(value) is int and value > 0 for value in usage.values())
            and usage['total_tokens'] == usage['prompt_tokens'] + usage['completion_tokens'], 'review_failed')
    sha(response.get('receipt_hash'))
    review_key, next_stage = {
        'held_scope_review': ('scope_review', 'prepare_eligibility'),
        'admission_scope_review': ('admission_review', 'request_admission'),
        'execution_scope_review': ('execution_review', 'prepare_execution_gate'),
    }[phase]
    state.update({review_key: response})
    state.update(stage=next_stage, intent=None,
                 last_progress_at=datetime.datetime.now(datetime.UTC).isoformat())
    ledger.save(state['flow_key'], state)
    return public_state(state)


def tick_flow(policy, task_id, *, board, runtime_factory=None, reviewer_factory=None):
    """One durable flow step. An uncertain review is halted, never replayed."""
    from plugins.fleet_lifecycle.controller import Halt, Plan, Native
    from plugins.fleet_lifecycle.runtime import Runtime
    from plugins.fleet_lifecycle.intake import prepare_held_scope, _read_source
    key = flow_identity(policy, board, task_id)
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    safe_path(root, directory=True, private=True)
    with Ledger(root) as ledger:
        require(ledger is not None, 'flow_busy')
        state = ledger.load(key)
        require(state is not None and state['flow_key'] == key and state['board'] == board
                and state['task_id'] == task_id, 'flow_identity_changed')
        require(state['binding']['policy_sha256'] == digest(canonical(policy)), 'flow_identity_changed')
        plan = Plan(state['held_scope']['plan'], state['held_scope']['plan_hash'])
        Plan.validate(plan.data)
        require(plan.digest == digest(canonical(plan.data)), 'flow_identity_changed')
        runtime = (runtime_factory or Runtime)(plan)
        runtime.principal()
        runtime.installation_identity()
        if state['stage'] in {'halted', 'production_attention_required', 'delivered', 'delivery_attention_required'}:
            return public_state(state)
        from plugins.fleet_lifecycle.delivery import STAGES as DELIVERY_STAGES, flow_delivery_step
        if state['stage'] in DELIVERY_STAGES:
            return flow_delivery_step(ledger, state, policy, runtime_factory)
        from plugins.fleet_lifecycle.production import STAGES as PRODUCTION_STAGES
        if state['stage'] in PRODUCTION_STAGES | {'awaiting_publication', 'publication_push', 'publication_pr', 'publication_ready', 'awaiting_ready', 'ready_apply', 'prepare_merge', 'awaiting_merge', 'merge_workspace', 'merge_stage', 'prepare_production'}:
            from plugins.fleet_lifecycle.publication import flow_publication_step
            return flow_publication_step(ledger, state, policy, runtime_factory)
        if state['stage'] == 'source_cleanup':
            from plugins.fleet_lifecycle.source_cleanup import cleanup_step
            return cleanup_step(ledger, state)
        if state['stage'] in {'prepare_eligibility','request_admission','prepare_execution_gate'}:
            from plugins.fleet_lifecycle.flow_gate_requests import gate_step
            return gate_step(ledger, state, policy, runtime_factory, reviewer_factory)
        if 'source_run' in state and state['intent'] is not None:
            if (state['stage'], state['intent']) in {
                    ('source_running', 'audit_source'), ('continue_verification', 'controller_tick')}:
                # Controller continuation validates context removal/handoff before
                # reading its journal; it never repeats an uncertain action.
                # Re-run only readonly stream/native audit and its durable owned
                # removal. Other ambiguous source intents never gain replay.
                from plugins.fleet_lifecycle.flow_source import source_step
                return source_step(ledger, state, policy, runtime_factory)
            from plugins.fleet_lifecycle.source_cleanup import queue_cleanup
            return queue_cleanup(ledger, state, Halt('flow_ambiguous_action'))
        if (state['stage'], state['intent']) == ('awaiting_admission', 'controller_admission'):
            from plugins.fleet_lifecycle.flow_admission import admission_step
            return admission_step(ledger, state, policy, runtime_factory, reviewer_factory)
        if state['intent'] is not None:
            # Cleanup is owned by the existing resource machinery; never infer
            # a review result from process disappearance or spend a second call.
            if state['owned']:
                runtime.cleanup(state)
            state.update(stage='halted', reason='flow_ambiguous_action', intent=None)
            ledger.save(key, state)
            return public_state(state)
        if state['stage'] == 'awaiting_eligibility':
            from plugins.fleet_lifecycle.flow_eligibility import wait_eligibility
            return wait_eligibility(ledger, state, policy, runtime_factory)
        if state['stage'] == 'fresh_staging':
            from plugins.fleet_lifecycle.flow_eligibility import fresh_staging
            return fresh_staging(ledger, state, policy, runtime_factory)
        from plugins.fleet_lifecycle.flow_source import STAGES, source_step
        if state['stage'] in STAGES:
            return source_step(ledger, state, policy, runtime_factory)
        if state['stage'] == 'prepare_execution':
            from plugins.fleet_lifecycle.flow_execution import prepare_execution
            return prepare_execution(ledger, state, policy, runtime_factory)
        if state['stage'] == 'execution_scope_review':
            from plugins.fleet_lifecycle.flow_execution import review_execution
            return review_execution(ledger, state, policy, runtime_factory, reviewer_factory)
        if state['stage'] in {'admission_scope_review', 'request_admission', 'awaiting_admission'}:
            from plugins.fleet_lifecycle.flow_admission import admission_step
            return admission_step(ledger, state, policy, runtime_factory, reviewer_factory)
        require(state['stage'] in {'scope_review', 'prepare_eligibility'}, 'flow_stage_not_supported')
        prepared = prepare_held_scope(policy, task_id, state['proposal'], board=board,
                                      runtime_factory=runtime_factory)
        require(prepared == state['held_scope'] and Native.frozen(_read_source(board, task_id)) == state['source'],
                'flow_identity_changed')
        # Held preparation uses the source repository, while the plan's future
        # worktree intentionally does not exist yet.
        from plugins.fleet_lifecycle.intake import project_policy
        project = project_policy(policy, plan.data['branch'].split('/', 1)[0], board=board)
        from plugins.fleet_lifecycle.runtime import Git
        runtime.git = Git(runtime.git_binary, project['repository'], runtime.env)
        try:
            return _scope_review(ledger, state, runtime, reviewer_factory)
        except Exception as exc:  # health: allow BLE001 -- Terminal review boundary converts the failure to typed metadata and never renders private exception values.
            from plugins.fleet_lifecycle.review_failure import retain_scope_failure
            retain_scope_failure(policy, state, 'held_scope_review', exc)
            if not isinstance(exc, _FailureHalt):
                logger.warning('scope review failed; retaining typed failure evidence')
            if state['owned']:
                runtime.cleanup(state)
            state.update(stage='halted', reason=exc.code if isinstance(exc, Halt) else 'flow_action_failed', intent=None)
            ledger.save(key, state)
            return public_state(state)


def tick_command(args):
    from hermes_constants import get_hermes_home
    policy_path = safe_path(get_hermes_home() / 'fleet-lifecycle-policy.json', private=True)
    policy = strict_json(read_regular(policy_path, 128 * 1024))
    result = tick_flow(policy, args.task, board=args.board)
    print(canonical(result).decode())
    return 1 if result['stage'] == 'halted' else 0
