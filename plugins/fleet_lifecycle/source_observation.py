"""Observe only the consumed source run; never relaunch or claim verification."""
import os
from pathlib import Path
import stat
import subprocess

from plugins.fleet_lifecycle.controller import Halt, Ledger, Native, digest, require, strict_json
from plugins.fleet_lifecycle.source_authority import KIND, execution_proof
from plugins.fleet_lifecycle.source_audit import audit_source_stream

from plugins.fleet_lifecycle.controller import Halt as _FailureHalt
from plugins.fleet_lifecycle.failure_logging import failure_logger
logger = failure_logger(__name__)


def scope_finished(plan, owned):
    from hermes_cli.kanban_db_dispatch import _worker_alive
    scope = 'hermes-worker-kanban-' + plan.data['task_id'] + '-run-' + str(owned['run_id']) + '.scope'
    require(owned.get('scope') == scope and type(owned.get('pid')) is int and owned['pid'] > 0,
            'source_scope_invalid')
    result = subprocess.run(['/usr/bin/systemctl', '--user', 'show', scope,
                             '--property=LoadState,ActiveState,ControlGroup'],
                            capture_output=True, text=True, timeout=15)
    require(result.returncode in {0, 4}, 'source_scope_uncertain')
    props = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition('=')
        require(separator and key in {'LoadState', 'ActiveState', 'ControlGroup'} and key not in props,
                'source_scope_uncertain')
        props[key] = value
    require(set(props) == {'LoadState', 'ActiveState', 'ControlGroup'}, 'source_scope_uncertain')
    if props['LoadState'] == 'loaded' and props['ActiveState'] == 'active':
        require(props['ControlGroup'].endswith('/' + scope), 'source_scope_uncertain')
        return False
    require(props['LoadState'] in {'loaded', 'not-found'}
            and props['ActiveState'] == 'inactive' and props['ControlGroup'] == '', 'source_scope_uncertain')
    require(not _worker_alive(owned['pid'], owned['worker_started_at']), 'source_scope_uncertain')
    return True


def _source_log(plan):
    from hermes_cli import kanban_db as kb
    require(str(kb.kanban_db_path(board=plan.data['board'])) == plan.data['database'], 'source_log_namespace')
    path = kb.worker_logs_dir(board=plan.data['board']) / (plan.data['task_id'] + '.log')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid()
                and not stat.S_IMODE(before.st_mode) & 0o022 and before.st_size <= 4 * 1024 * 1024,
                'source_log_invalid')
        raw = stream.read(4 * 1024 * 1024 + 1)
        after = os.fstat(stream.fileno())
    require(before.st_size == after.st_size == len(raw) and before.st_mtime_ns == after.st_mtime_ns,
            'source_log_changed')
    try:
        return raw.decode('utf-8')
    except UnicodeError as exc:
        raise Halt('source_log_invalid') from exc


def _consumed(native, state):
    owned, p = state['source_run'], native.p
    with native.connect() as conn:
        row = conn.execute('SELECT task_id,kind,payload FROM task_events WHERE id=?',
                           (owned['consumption_event'],)).fetchone()
    require(row is not None and row['task_id'] == p['task_id'] and row['kind'] == KIND
            and strict_json(row['payload']) == {
                'request_event_id': owned['request_event_id'], 'gate_task_id': owned['gate_task_id'],
                'plan_hash': native.plan.digest, 'package_hash': state['execution_package_hash'],
                'proof': execution_proof(native.plan, state)}, 'source_execution_consumption_readback_failed')


def _native_audit(plan, state, audit):
    native = Native(plan)
    _consumed(native, state)
    with Ledger(plan.data['state_root']) as ledger:
        require(ledger is not None, 'source_controller_busy')
        registered = ledger.load(plan.digest)
        require(registered is not None and registered['stage'] == 'waiting_source'
                and registered['intent'] is None, 'source_controller_changed')
    handoff = native.handoff(registered)
    require(handoff is not None and handoff['run_id'] == state['source_run']['run_id']
            == audit['handoff_run_id'], 'source_handoff_invalid')
    with native.connect() as conn:
        run = conn.execute('SELECT * FROM task_runs WHERE id=? AND task_id=?',
                           (handoff['run_id'], plan.data['task_id'])).fetchone()
        comment = conn.execute('SELECT * FROM task_comments WHERE id=?',
                               (audit['pre_edit_plan_comment_id'],)).fetchone()
    require(run is not None and comment is not None and comment['task_id'] == plan.data['task_id']
            and comment['author'] == plan.data['profiles']['builder']['name']
            and comment['body'] == state['execution_package']['source_plan_comment']
            and run['claim_lock'] == state['source_run']['claim_lock']
            and run['started_at'] <= comment['created_at'] <= run['ended_at'], 'source_plan_native_record')
    return handoff


def clear_context(plan, state, persist):
    """Persist exact removal ownership before unlink/rmdir; resume only that removal."""
    from plugins.fleet_lifecycle.controller import safe_path
    require(callable(persist), 'source_context_changed')
    owned, package = state['source_run'], state['execution_package']
    context = Path(owned['context_directory'])
    expected = Path(plan.data['profiles']['builder']['home']) / 'skills' / package['context_skill_name']
    require(context == expected and owned['context_sha256'] == package['context_sha256'], 'source_context_changed')
    proof = {'path': str(context), 'device': owned['context_device'],
             'inode': owned['context_inode'], 'sha256': owned['context_sha256']}
    removal = owned.get('context_removal')
    require(removal is None or removal == proof, 'source_context_changed')
    safe_path(context.parent, directory=True)
    try:
        meta = context.lstat()
    except FileNotFoundError:
        require(removal == proof, 'source_context_changed')
        owned['context_removed'] = True
        persist(state)
        return
    require(stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.getuid()
            and (meta.st_dev, meta.st_ino) == (owned['context_device'], owned['context_inode']),
            'source_context_changed')
    names = {item.name for item in context.iterdir()}
    path = context / 'SKILL.md'
    if names == {'SKILL.md'}:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb') as stream:
            asset = os.fstat(stream.fileno())
            require(stat.S_ISREG(asset.st_mode) and asset.st_uid == os.getuid()
                    and asset.st_size <= 192 * 1024, 'source_context_changed')
            raw = stream.read(192 * 1024 + 1)
        require(digest(raw) == owned['context_sha256'], 'source_context_changed')
    else:
        require(not names and (removal == proof or ('run_id' not in owned
                and owned.get('context_ready') is False)), 'source_context_changed')
    if removal is None:
        owned['context_removal'] = proof
        persist(state)
    if names:
        path.unlink()
    context.rmdir()
    owned['context_removed'] = True
    persist(state)


def _halt(plan, state, persist, exc):
    reason = exc.code if isinstance(exc, Halt) else 'source_observation_failed'
    state.update(stage='source_cleanup', intent=None, source_failure_reason=reason)
    if hasattr(exc, 'detail'): state['source_failure'] = exc.detail
    persist(state)
    return state


def observe_source(plan, state, persist, *, scope_fn):
    if state['stage'] in {'halted', 'continue_verification'}:
        return state
    require(state['stage'] == 'source_running' and state['intent'] in {None, 'audit_source'} and callable(persist),
            'source_session_invalid')
    if not scope_fn(plan, state['source_run']):
        return state
    state['intent'] = 'audit_source'
    persist(state)
    try:
        audit = audit_source_stream(_source_log(plan), plan, state['execution_package'])
        handoff = _native_audit(plan, state, audit)
        state['source_run'].update(audit=audit, handoff=handoff)
        persist(state)
        clear_context(plan, state, persist)
    except Exception as exc:
        if not isinstance(exc, _FailureHalt):
            logger.exception('observe_source failed')
        return _halt(plan, state, persist, exc)
    state.update(stage='continue_verification', intent=None)
    persist(state)
    return state
