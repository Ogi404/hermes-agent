"""Bound an owned native source-worker invocation; no dispatch or authority.

These command builders do not authenticate a claim or launch a process. The
native execution owner must establish the admitted plan, real claim, frozen
package and separate execution authority before using them for dispatch.
"""
from __future__ import annotations

import math
from pathlib import Path
import re

from plugins.fleet_lifecycle.controller import Halt, require
from plugins.fleet_lifecycle.flow_execution import validate_recipe

CODE = 'source_launch_invalid'


def _owned(task, plan, package):
    p = plan.data
    require(getattr(task, 'id', None) == p['task_id']
            and getattr(task, 'assignee', None) == p['profiles']['builder']['name']
            and type(getattr(task, 'current_run_id', None)) is int and task.current_run_id > 0
            and isinstance(getattr(task, 'claim_lock', None), str) and bool(task.claim_lock), CODE)
    validate_recipe(package['recipe'])
    require(package['worker'] == {'model': 'gpt-6.1-sol', 'provider': 'openai-codex',
                                  'reasoning': 'medium'}, CODE)
    require(isinstance(package['context_skill_name'], str)
            and re.fullmatch(r'fleet-implementation-[0-9a-f]{16}', package['context_skill_name']), CODE)
    return p


def bounded_worker_argv(argv, native_prefix, task, plan, package):
    """Replace the verified native runtime prefix and pin the source-only call."""
    try:
        p = _owned(task, plan, package)
        require(isinstance(argv, list) and isinstance(native_prefix, list) and native_prefix
                and all(isinstance(x, str) and x and '\x00' not in x for x in argv + native_prefix), CODE)
        require(argv[:len(native_prefix)] == native_prefix, CODE)
        rest = argv[len(native_prefix):]
        require(rest[:4] == ['-p', p['profiles']['builder']['name'], '--cli', '--accept-hooks'], CODE)
        require(rest[-3:] == ['chat', '-q', 'work kanban task ' + task.id], CODE)
        optional = rest[4:-3]
        require(len(optional) % 2 == 0, CODE)
        for flag, value in zip(optional[::2], optional[1::2]):
            require(flag in {'--skills', '--toolsets'}, CODE)
            if flag == '--skills':
                require(value in {'fleet-build', package['context_skill_name']}, CODE)
            else:
                # Native profile selection owns this option, not task data.
                require(len(value) <= 256 and re.fullmatch(r'[a-zA-Z0-9_,.-]+', value), CODE)
        entry = p['native']['launcher_entry']
        require(isinstance(entry, str) and Path(entry).is_absolute()
                and str(Path(entry)) == entry and '..' not in Path(entry).parts, CODE)
        # Rebuild rather than append to potentially conflicting CLI options.
        result = [entry, '-p', p['profiles']['builder']['name'], '--cli', '--accept-hooks',
                  '--skills', 'fleet-build', '--skills', package['context_skill_name']]
        for flag, value in zip(optional[::2], optional[1::2]):
            if flag == '--toolsets': result.extend([flag, value])
        result.extend(['-m', package['worker']['model'], '--provider', package['worker']['provider'],
                       '--reasoning', package['worker']['reasoning'], 'chat', '-q',
                       'work kanban task ' + task.id, '--max-turns', str(package['recipe']['turns']),
                       '--run-budget', str(package['recipe']['seconds']), '--oneshot', '--format', 'stream-json'])
        return result
    except (Halt, KeyError, TypeError, ValueError) as exc:
        raise Halt(CODE) from exc


def bounded_scope_argv(original, command, task, plan, package):
    """Require a genuine managed scope; add finite plan-owned resource bounds."""
    try:
        p = _owned(task, plan, package)
        require(isinstance(original, list) and isinstance(command, list) and command
                and all(isinstance(x, str) and x and '\x00' not in x for x in original + command), CODE)
        require(original and Path(original[0]).name == 'systemd-run', CODE)
        boundary = original.index('--')
        options = original[1:boundary]
        require('--user' in options and '--scope' in options
                and options.count('--unit') == 1 and original[boundary + 1:] == command, CODE)
        require(options[options.index('--unit') + 1]
                == 'hermes-worker-kanban-' + task.id + '-run-' + str(task.current_run_id), CODE)
        resources = p['resources']
        memory, pids, cpus = (resources[k] for k in ['memory_mb', 'pids', 'cpus'])
        require(type(memory) is int and memory > 0 and type(pids) is int and pids > 0
                and type(cpus) in {int, float} and math.isfinite(cpus) and cpus > 0, CODE)
        quota = max(1, int(cpus * 100))
        properties = ['RuntimeMaxSec=' + str(package['recipe']['seconds']),
                      'MemoryMax=' + str(memory) + 'M', 'TasksMax=' + str(pids),
                      'CPUQuota=' + str(quota) + '%']
        extra = [part for value in properties for part in ['--property', value]]
        return original[:boundary] + extra + original[boundary:]
    except (Halt, KeyError, TypeError, ValueError, IndexError) as exc:
        raise Halt(CODE) from exc


# The native factory's callback hooks are process-global. They are changed only
# within this synchronous, non-overlapping callback and restored in finally.
import threading
from types import SimpleNamespace

_NATIVE_LAUNCH_LOCK = threading.Lock()


class NativeSourceLauncher:
    """One native-owned spawn callback, not an admission/execution grant.

    Only the higher-level authorized source supervisor may pass this callback
    to native dispatch. Replays across process restarts remain the supervisor's
    durable-intent/consumed-authority responsibility.
    """
    def __init__(self, plan, package):
        self.plan, self.package = plan, package
        self.attempted = False
        self.pid = self.run_id = self.scope = None

    def spawn(self, task, workspace, *, board):
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_dispatch as dispatch
        from hermes_cli.profiles import resolve_profile_env
        from plugins.fleet_lifecycle.controller import Native
        require(not self.attempted, 'source_launch_already_attempted')
        p = _owned(task, self.plan, self.package)
        require(board == p['board'] and workspace == p['workspace']
                and Path(workspace).is_absolute() and Path(workspace).is_dir()
                and not Path(workspace).is_symlink(), CODE)
        require(str(resolve_profile_env(p['profiles']['builder']['name']))
                == p['profiles']['builder']['home'], CODE)
        with Native(self.plan).connect() as conn:
            actual = kb.get_task(conn, p['task_id'])
            require(actual is not None and actual.status == 'running'
                    and actual.current_run_id == task.current_run_id
                    and actual.claim_lock == task.claim_lock and actual.assignee == task.assignee
                    and actual.workspace_path == workspace, CODE)
        require(_NATIVE_LAUNCH_LOCK.acquire(blocking=False), 'source_launch_busy')
        original_argv = dispatch._worker_argv
        original_scope = dispatch._restart_safe_worker_argv
        original_process = dispatch.subprocess
        prefix = None
        scoped_command = None
        self.attempted = True
        self.run_id = task.current_run_id
        self.scope = 'hermes-worker-kanban-' + task.id + '-run-' + str(task.current_run_id) + '.scope'
        def worker_argv(owned, profile, home):
            require(owned is task and profile == p['profiles']['builder']['name']
                    and str(home) == p['profiles']['builder']['home'], CODE)
            return bounded_worker_argv(original_argv(owned, profile, home), prefix,
                                       owned, self.plan, self.package)
        def worker_scope(owned, command):
            nonlocal scoped_command
            require(owned is task, CODE)
            scoped_command = bounded_scope_argv(original_scope(owned, command), command,
                                                 owned, self.plan, self.package)
            return scoped_command
        def spawn_process(command, **kwargs):
            require(scoped_command is not None and command == scoped_command
                    and self.pid is None and kwargs.get('cwd') == workspace, CODE)
            env = kwargs['env']
            expected = {'HERMES_HOME': p['profiles']['builder']['home'],
                        'HERMES_PROFILE': p['profiles']['builder']['name'],
                        'HERMES_KANBAN_TASK': task.id, 'HERMES_KANBAN_WORKSPACE': workspace,
                        'HERMES_KANBAN_BOARD': board, 'HERMES_KANBAN_DB': p['database'],
                        'HERMES_KANBAN_RUN_ID': str(task.current_run_id),
                        'HERMES_KANBAN_CLAIM_LOCK': task.claim_lock, 'TERMINAL_CWD': workspace}
            require(all(env.get(k) == v for k, v in expected.items()), CODE)
            require(not any(env.get(k) for k in ['ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN',
                                                'OPENAI_API_KEY', 'OPENROUTER_API_KEY']), CODE)
            process = original_process.Popen(command, **kwargs)
            # Retain ownership immediately, even if the native factory's later
            # bookkeeping fails and the supervisor needs to stop this child.
            self.pid = process.pid
            return process
        try:
            prefix = dispatch._resolve_hermes_argv()
            dispatch._worker_argv = worker_argv
            dispatch._restart_safe_worker_argv = worker_scope
            dispatch.subprocess = SimpleNamespace(
                Popen=spawn_process, DEVNULL=original_process.DEVNULL, STDOUT=original_process.STDOUT,
                CREATE_NO_WINDOW=getattr(original_process, 'CREATE_NO_WINDOW', 0))
            pid = dispatch._default_spawn(task, workspace, board=board)
            require(type(pid) is int and pid > 0 and pid == self.pid, CODE)
            return pid
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise Halt(CODE) from exc
        finally:
            dispatch._worker_argv = original_argv
            dispatch._restart_safe_worker_argv = original_scope
            dispatch.subprocess = original_process
            _NATIVE_LAUNCH_LOCK.release()
