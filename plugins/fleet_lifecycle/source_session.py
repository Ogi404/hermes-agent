"""Owned native source-session start; supervision/verification are separate.

This is not a gate requester or a deployed execution command. A supervised
owner must recheck runtime/source identity and provide durable state persistence.
"""
import os
from pathlib import Path
import re
import stat
import time

from plugins.fleet_lifecycle.controller import Native, digest, require, safe_path, strict_json
from plugins.fleet_lifecycle.source_authority import KIND, execution_proof, reserve_source_execution
from plugins.fleet_lifecycle.source_worker import NativeSourceLauncher
from plugins.fleet_lifecycle.source_observation import observe_source, scope_finished


class SourceSession:
    def __init__(self, plan, state):
        self.plan, self.state = plan, state
        self.attempted = False
        self.launcher = NativeSourceLauncher(plan, state['execution_package'])

    def observe(self, persist):
        return observe_source(self.plan, self.state, persist, scope_fn=scope_finished)

    def start(self, gate_task_id, request_event_id, persist):
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc
        from hermes_cli import kanban_db_dispatch as dispatch
        require(not self.attempted, 'source_session_already_attempted')
        self.attempted = True
        p, state = self.plan.data, self.state
        package = state['execution_package']
        proof = execution_proof(self.plan, state)
        require(callable(persist) and state['stage'] in {'prepare_execution_gate', 'awaiting_execution'}
                and state['intent'] is None and 'source_run' not in state, 'source_session_invalid')
        parent = safe_path(Path(p['profiles']['builder']['home']), directory=True, private=True) / 'skills'
        if parent.exists() or parent.is_symlink():
            safe_path(parent, directory=True, private=True)
        native = Native(self.plan)
        # Use the owning native lock, never unlink/recreate it or relax safe_path
        # to accommodate its deployment-owned metadata.
        with kbc._dispatch_tick_lock(Path(p['database'])) as held:
            require(held, 'source_dispatch_busy')
            with native.connect() as conn:
                require(conn.execute("SELECT 1 FROM tasks WHERE status='running' AND assignee=? LIMIT 1",
                                     (p['profiles']['builder']['name'],)).fetchone() is None, 'source_builder_busy')
            def local_effects():
                state['intent'] = 'start_source'
                persist(state)
                with native.connect() as conn:
                    rows = conn.execute('SELECT id,payload FROM task_events WHERE task_id=? AND kind=?',
                                        (p['task_id'], KIND)).fetchall()
                    require(len(rows) == 1 and strict_json(rows[0]['payload']) == {
                        'request_event_id': request_event_id, 'gate_task_id': gate_task_id,
                        'plan_hash': self.plan.digest, 'package_hash': state['execution_package_hash'],
                        'proof': proof}, 'source_execution_consumption_readback_failed')
                    consumption = rows[0]['id']
                require(isinstance(package['context_skill_name'], str)
                        and re.fullmatch(r'fleet-implementation-[0-9a-f]{16}', package['context_skill_name'])
                        and digest(package['context'].encode()) == package['context_sha256'],
                        'source_context_changed')
                root = safe_path(Path(p['profiles']['builder']['home']), directory=True, private=True)
                skills = root / 'skills'
                if not skills.exists(): skills.mkdir(mode=0o700)
                safe_path(skills, directory=True, private=True)
                context = skills / package['context_skill_name']
                require(not context.exists() and not context.is_symlink(), 'source_context_preexists')
                context.mkdir(mode=0o700)
                meta = context.lstat()
                require(stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.getuid(), 'source_context_changed')
                state['source_run'] = {'gate_task_id': gate_task_id, 'request_event_id': request_event_id,
                                   'consumption_event': consumption, 'context_directory': str(context),
                                   'context_device': meta.st_dev, 'context_inode': meta.st_ino,
                                   'context_sha256': package['context_sha256'], 'started_at': time.time(), 'context_ready': False}
                persist(state)
                path = context / 'SKILL.md'
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(package['context'].encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                state['source_run']['context_ready'] = True
                persist(state)
                with native.connect(True) as conn:
                    require(kb.unblock_task(conn, p['task_id']), 'source_unblock_failed')
                    row = conn.execute('SELECT * FROM tasks WHERE id=?', (p['task_id'],)).fetchone()
                    result = dispatch.DispatchResult()
                    def spawn(task, workspace, *, board):
                        task.max_runtime_seconds = package['recipe']['seconds']
                        state['source_run'].update(run_id=task.current_run_id, claim_lock=task.claim_lock,
                                                   scope='hermes-worker-kanban-' + task.id + '-run-' + str(task.current_run_id) + '.scope')
                        persist(state)
                        try:
                            return self.launcher.spawn(task, workspace, board=board)
                        finally:
                            if self.launcher.pid is not None:
                                state['source_run'].update(pid=self.launcher.pid,
                                    worker_started_at=dispatch._process_fingerprint(self.launcher.pid)
                                    or dispatch.UNVERIFIED_WORKER_FINGERPRINT)
                                persist(state)
                    ok = dispatch._dispatch_lane_task(
                        conn, row, p['profiles']['builder']['name'], result, lane='ready',
                        dry_run=False, ttl_seconds=900, board=p['board'], failure_limit=1,
                        spawn_fn=spawn, per_profile_cap=1, per_profile_running={})
                    require(ok and len(result.spawned) == 1 and self.launcher.pid is not None,
                            'source_not_spawned')
                    current = kb.get_task(conn, p['task_id'])
                    require(current is not None and current.current_run_id == self.launcher.run_id
                            and current.worker_pid == self.launcher.pid, 'source_start_readback_failed')
                    state['source_run'].update(run_id=current.current_run_id, pid=current.worker_pid,
                                           claim_lock=current.claim_lock, worker_started_at=conn.execute(
                                               'SELECT worker_started_at FROM task_runs WHERE id=? AND task_id=?',
                                               (current.current_run_id, p['task_id'])).fetchone()[0],
                                           scope=self.launcher.scope)
                state.update(stage='source_running', intent=None)
                persist(state)
            reserve_source_execution(self.plan, state, gate_task_id, request_event_id, local_effects)
        return state
