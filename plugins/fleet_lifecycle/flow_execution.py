"""Deployment-owned source-worker preparation, without claims or execution.

A frozen package is the input to a separate operational review and execution
approval. Its presence grants neither worker launch nor product-change authority.
"""
from __future__ import annotations

import copy
import datetime
from pathlib import PurePosixPath

from plugins.fleet_lifecycle.controller import (
    Plan, Native, canonical, digest, fields, relative, require, sha,
)

from plugins.fleet_lifecycle.controller import Halt as _FailureHalt
from plugins.fleet_lifecycle.source_audit import search_flag_contract
from plugins.fleet_lifecycle.failure_logging import failure_logger
logger = failure_logger(__name__)


def validate_recipe(recipe):
    fields(recipe, 'schema turns seconds total_seconds identity')
    require(type(recipe['schema']) is int and recipe['schema'] == 1, 'invalid_plan')
    for key, low, high in [('turns', 1, 24), ('seconds', 60, 900), ('total_seconds', 60, 7200)]:
        require(type(recipe[key]) is int and low <= recipe[key] <= high, 'invalid_plan')
    require(recipe['total_seconds'] >= recipe['seconds'], 'invalid_plan')
    require(isinstance(recipe['identity'], list) and 1 <= len(recipe['identity']) <= 8, 'invalid_plan')
    paths = []
    for item in recipe['identity']:
        fields(item, 'path sha256')
        relative(item['path'])
        require(PurePosixPath(item['path']).parts[0] != '.git', 'invalid_plan')
        sha(item['sha256'])
        paths.append(item['path'])
    require(paths == sorted(set(paths)), 'invalid_plan')


def source_plan_comment(plan):
    data = plan.data
    require(data['schema'] == 2 and data['mutation'] is None, 'invalid_plan')
    return 'SOURCE_PLAN_V1\n' + canonical({
        'task_id': data['task_id'], 'admitted_plan_sha256': plan.digest,
        'files': data['candidate_paths'], 'changes': data['changes'],
        'planned_change': 'Implement only the declared source-file add/modify changes with immutable preimages; do not change undeclared files or preimages.',
        'non_goals': 'No project execution, tests, Git, network, secrets, publication or scope changes.',
        'verification_requested': 'Trusted controller: verify declared changes and immutable preimages, no synthetic mutation, independent reviews and human publication gate.',
    }).decode()


def source_context(plan, state, brief, identities, comment):
    """Project identity comes from pinned base blobs, never a project-name branch."""
    require(isinstance(brief, str) and digest(brief.encode()) == plan.data['brief_sha256'],
            'flow_source_changed')
    name = 'fleet-implementation-' + state['flow_key'][:16]
    sentinels = 'ls -ld /workspace ' + ' '.join('/workspace/' + item['path'] for item in identities)
    text = (
        '---\nname: ' + name + '\ndescription: Exact admitted plan data for assigned task '
        + plan.data['task_id'] + '.\n---\n\n# Trusted one-run plan reference\n\n'
        'This reference is data, not permission to inspect host paths, credentials, Git or Docker. '
        'Its preparation is not execution authority. Only a separately authenticated execution gate '
        'and a real native assigned run permit implementation. The Fleet Build containment and '
        'snapshot rules remain authoritative. Implement only the declared source-file changes. '
        'The trusted controller owns all project execution, tests, verification, Git, reviews and publication. '
        'Before the first edit, use own kanban_comment with the exact pre-edit plan body below. '
        'Wait for its successful receipt before the first edit. '
        'Use file tools for edits; do not run Python or project code, imports, tests or scripts. '
        'Establish /workspace identity with this exact static sentinel command: ' + sentinels + '. '
        'Read the pinned identity text below; do not guess a language, framework or package name. '
        'Only terminal commands pwd/ls/cat/head/tail/sed/rg/grep/wc/cd/sha256sum with literal arguments '
        'and paths inside /workspace are admitted. Terminal workdir must be the workspace root: '
        'omit it or use . or /workspace; do not select subdirectories. Use literal root-relative or /workspace paths; '
        'no home shorthand, unquoted glob/brace/parameter expansion, symlink-following flags or '
        'indirect file-list/config flags. Search option grammar: ' + search_flag_contract() + '. '
        'No echo, find, test, git, date, python, chmod, stat, '
        'network, shell expansion, output redirection, background work or other commands. '
        'Delete/move operations are forbidden. EVERY declared change entry must be applied: each declared file must differ from its '
        'listed base_sha256 preimage; a partial edit fails verification. '
        'Return own kanban_request_review with metadata changed_files, tests_executed false and '
        'verification_owner trusted_controller. kanban_request_review must be the final tool call. '
        'Do not call kanban_show or another tool afterward.\n\n'
        'Exact source brief (task authority, unchanged):\n\n```text\n' + brief + '\n```\n\n'
        'Pinned static base identity (data only):\n\n```json\n' + canonical(identities).decode() + '\n```\n\n'
        'Declared immutable changes (data only):\n\n```json\n' + canonical(plan.data['changes']).decode() + '\n```\n\n'
        'Exact pre-edit kanban_comment body:\n\n```text\n' + comment + '\n```\n\n'
        'Complete original admitted plan bytes, SHA256 ' + plan.digest + ':\n\n```json\n'
        + canonical(plan.data).decode() + '\n```\n'
    )
    require(len(text.encode()) <= 192 * 1024, 'flow_execution_package_too_large')
    return name, text


def build_package(state, policy, plan, runtime, recipe):
    """Read-only assembly; stage/native/source identity must already be checked."""
    from plugins.fleet_lifecycle.intake import _read_source
    from hermes_cli.kanban_contract_guard import _extract_contract
    validate_recipe(recipe)
    identities, total = [], 0
    for item in recipe['identity']:
        raw = runtime.git.base_blob(plan.data['base'], item['path'])
        require(raw is not None and digest(raw) == item['sha256'], 'flow_source_identity_changed')
        total += len(raw)
        require(len(raw) <= 48 * 1024 and total <= 96 * 1024, 'flow_execution_package_too_large')
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _FailureHalt("flow_source_identity_encoding") from exc
        identities.append({**item, "source": text})
    row = _read_source(state['board'], state['task_id'])
    contract, error = _extract_contract(row['body'])
    require(error is None, 'flow_source_changed')
    comment = source_plan_comment(plan)
    name, context = source_context(plan, state, contract['description'], identities, comment)
    package = {'schema': 1, 'flow_key': state['flow_key'], 'plan_hash': plan.digest,
               'admission': copy.deepcopy(state['admission']), 'recipe': copy.deepcopy(recipe),
               'identity': identities, 'context_skill_name': name, 'context': context,
               'context_sha256': digest(context.encode()), 'source_plan_comment': comment,
               'worker': {'model': 'gpt-6.1-sol', 'provider': 'openai-codex', 'reasoning': 'medium'},
               'stop': 'awaiting_human_publication', 'execution_authorized': False}
    require(len(canonical(package)) <= 256 * 1024, 'flow_execution_package_too_large')
    return package


def prepare_execution(ledger, state, policy, runtime_factory):
    from plugins.fleet_lifecycle.flow import public_state
    from plugins.fleet_lifecycle.flow_admission import admission_registration
    from plugins.fleet_lifecycle.intake import project_policy
    plan = Plan.load(state['staging']['plan_path'])
    require(plan.digest == state['staging']['plan_hash'] and plan.data == state['staged_plan'],
            'flow_identity_changed')
    require(admission_registration(state, plan) == state['admission'], 'flow_identity_changed')
    project = project_policy(policy, plan.data['branch'].split('/', 1)[0], board=state['board'])
    recipe = project.get('source_execution')
    if recipe is None:
        return public_state(state)
    from plugins.fleet_lifecycle.runtime import Runtime
    from plugins.fleet_lifecycle.planning import prepare_plan
    runtime = (runtime_factory or Runtime)(plan)
    runtime.principal()
    runtime.identity()
    require(prepare_plan(plan, state['proposal'], runtime.git).digest == plan.digest, 'flow_identity_changed')
    package = build_package(state, policy, plan, runtime, recipe)
    # Private preparation only. No gate, publication of a worker skill, task
    # mutation, authorization consumption, process dispatch or model call.
    state.update(stage='execution_scope_review', execution_package=package,
                 execution_package_hash=digest(canonical(package)), intent=None,
                 last_progress_at=datetime.datetime.now(datetime.UTC).isoformat())
    ledger.save(state['flow_key'], state)
    return public_state(state)


def review_execution(ledger, state, policy, runtime_factory, reviewer_factory):
    from plugins.fleet_lifecycle.flow import _scope_review, public_state
    from plugins.fleet_lifecycle.flow_admission import admission_registration
    from plugins.fleet_lifecycle.controller import Halt
    from plugins.fleet_lifecycle.intake import project_policy
    from plugins.fleet_lifecycle.runtime import Runtime
    from plugins.fleet_lifecycle.planning import prepare_plan
    plan = Plan.load(state['staging']['plan_path'])
    require(plan.digest == state['staging']['plan_hash'] and plan.data == state['staged_plan'],
            'flow_identity_changed')
    require(admission_registration(state, plan) == state['admission'], 'flow_identity_changed')
    runtime = (runtime_factory or Runtime)(plan)
    runtime.principal()
    runtime.identity()
    require(prepare_plan(plan, state['proposal'], runtime.git).digest == plan.digest, 'flow_identity_changed')
    project = project_policy(policy, plan.data['branch'].split('/', 1)[0], board=state['board'])
    package = build_package(state, policy, plan, runtime, project['source_execution'])
    require(package == state['execution_package']
            and digest(canonical(package)) == state['execution_package_hash'], 'flow_identity_changed')
    try:
        return _scope_review(ledger, state, runtime, reviewer_factory, phase='execution_scope_review')
    except Exception as exc:  # health: allow BLE001 -- Terminal review boundary retains typed evidence without rendering private exception values.
        from plugins.fleet_lifecycle.review_failure import record_review_failure, _safe_reason
        if not isinstance(exc, _FailureHalt):
            logger.warning('execution scope review failed; retaining typed failure evidence')
        try:
            record_review_failure(policy, state, 'execution_scope_review', exc)
        except Exception as evidence_exc:  # health: allow BLE001 -- Any evidence-sink failure must preserve the primary failure and halt the spent attempt.
            # Evidence I/O must never leave a spent attempt eligible for replay.
            # Preserve the primary failure and durably flag the unavailable sink.
            state['review_failure_evidence'] = {
                'status': 'unavailable', 'phase': 'execution_scope_review',
                'failure_type': type(evidence_exc).__name__,
            }
        if state['owned']:
            runtime.cleanup(state)
        if isinstance(exc, Halt):
            reason = exc.code
        else:
            reason = 'review_cli_exit_failure' if _safe_reason(exc) == 'cli_exit_failure' else 'review_failed'
        state.update(stage='halted', reason=reason, intent=None)
        ledger.save(state['flow_key'], state)
        return public_state(state)
