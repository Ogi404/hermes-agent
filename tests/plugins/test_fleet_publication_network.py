"""Real local Git with an external-only GitHub network boundary.

Regression: publisher reused source-only Git (protocol.allow=never, no auth).
No network, credentials or provider calls are performed by these tests.
"""
import base64
import hashlib
import os
from pathlib import Path
import shlex
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from plugins.fleet_lifecycle import publication_github, runtime as runtime_module
from plugins.fleet_lifecycle.controller import Halt, digest


def publication_fixture(tmp_path, monkeypatch):
    workspace = tmp_path / 'repo'
    workspace.mkdir()
    home = tmp_path / 'fixture-home'
    home.mkdir()
    monkeypatch.setattr(Path, 'home', lambda: home)
    monkeypatch.setenv('HERMES_HOME', str(home / 'hermes'))
    monkeypatch.setenv('GH_TOKEN', 'fixture-ambient-token-must-not-be-forwarded')
    executable = shutil.which('git')
    assert executable

    def local(*args):
        return subprocess.check_output([executable, '-C', str(workspace), *args])

    local('init', '-q', '-b', 'fixture/source')
    local('config', 'user.name', 'Fixture')
    local('config', 'user.email', 'fixture@example.invalid')
    (workspace / 'README').write_text('Base fixture\n')
    local('add', 'README')
    local('-c', 'commit.gpgsign=false', 'commit', '-q', '-m', 'Base')
    base = local('rev-parse', 'HEAD').decode().strip()
    path = workspace / 'tests/test_example.py'
    path.parent.mkdir()
    path.write_text('def test_example():\n    assert True\n')
    local('add', 'tests/test_example.py')
    local('-c', 'commit.gpgsign=false', 'commit', '-q', '-m', 'Candidate')
    head = local('rev-parse', 'HEAD').decode().strip()
    local('remote', 'add', 'origin', 'https://github.com/example/controller.git')
    diff = local('diff', '--no-ext-diff', '--no-textconv', '--binary', '--full-index', base, head)
    binary = tmp_path / 'pinned gh'
    binary.write_bytes(b'#!/bin/sh\nexit 0\n')
    binary.chmod(0o700)
    recipe = {'schema': 1, 'repository': 'example/controller', 'target_branch': 'main',
              'gh_binary': str(binary), 'gh_sha256': hashlib.sha256(binary.read_bytes()).hexdigest()}
    data = {'task_id': 't_fixture', 'base': base, 'workspace': str(workspace),
            'branch': 'fixture/source', 'candidate_paths': ['tests/test_example.py']}
    registered = {'stage': 'awaiting_push', 'head': head,
                  'snapshot': {'diff_hash': digest(diff), 'diff': base64.b64encode(diff).decode()}}
    env = {'PATH': os.environ['PATH'], 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8',
           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
           'GIT_CONFIG_COUNT': '0', 'GIT_TERMINAL_PROMPT': '0',
           'GIT_OPTIONAL_LOCKS': '0', 'GIT_NO_REPLACE_OBJECTS': '1',
           'GIT_ATTR_NOSYSTEM': '1', 'GIT_NO_LAZY_FETCH': '1'}
    git = runtime_module.Git(executable, workspace, env)
    runtime = SimpleNamespace(git=git)
    original_run = runtime_module.run
    calls, remote = [], {'head': None}
    helper = '!' + shlex.quote(str(binary)) + ' auth git-credential'

    def network_boundary(command, **kwargs):
        index = command.index('-C')
        args = command[index + 2:]
        if not args or args[0] not in {'ls-remote', 'push'}:
            return original_run(command, **kwargs)
        assert 'protocol.allow=never' in command
        settings = kwargs['env']
        calls.append({'args': args, 'settings': dict(settings)})
        if settings.get('GIT_CONFIG_KEY_0') != 'protocol.https.allow':
            # The source-only adapter: HTTPS stays blocked and unauthenticated.
            assert settings.get('GIT_CONFIG_COUNT') == '0'
            assert 'HOME' not in settings
            return subprocess.CompletedProcess(command, 128, b'', b"fatal: transport 'https' not allowed\n")
        assert settings['GIT_CONFIG_VALUE_0'] == 'always' and settings['GIT_CONFIG_COUNT'] == '3'
        assert settings['GIT_CONFIG_KEY_1'] == 'credential.helper' and settings['GIT_CONFIG_VALUE_1'] == ''
        assert settings['GIT_CONFIG_KEY_2'] == 'credential.https://github.com.helper'
        assert settings['GIT_CONFIG_VALUE_2'] == helper
        assert settings['HOME'] == str(home) and settings['GH_PROMPT_DISABLED'] == '1'
        assert settings['GIT_CONFIG_GLOBAL'] == '/dev/null' and settings['GIT_CONFIG_NOSYSTEM'] == '1'
        assert not any('TOKEN' in key or 'API_KEY' in key for key in settings)
        if args[0] == 'push':
            assert args == ['push', 'origin', head + ':refs/heads/fixture/source']
            remote['head'] = head
            return subprocess.CompletedProcess(command, 0, b'', b'')
        assert args == ['ls-remote', 'origin', 'refs/heads/main', 'refs/heads/fixture/source']
        refs = base + '\trefs/heads/main\n'
        if remote['head']:
            refs += head + '\trefs/heads/fixture/source\n'
        return subprocess.CompletedProcess(command, 0, refs.encode(), b'')

    monkeypatch.setattr(runtime_module, 'run', network_boundary)
    owner = publication_github.GitHubPublication(SimpleNamespace(data=data), runtime, recipe)
    return owner, runtime, registered, calls, remote, dict(env), binary


@pytest.mark.platforms('posix')
@pytest.mark.parametrize('operation', ['inspect', 'push'])
def test_default_publisher_has_authenticated_https_without_opening_source_git(tmp_path, monkeypatch, operation):
    owner, runtime, registered, calls, remote, original_env, _ = publication_fixture(tmp_path, monkeypatch)
    source_git = runtime.git
    if operation == 'inspect':
        assert owner.inspect_source(registered) == {'target': owner.plan.data['base'], 'branch': None}
        assert remote['head'] is None
    else:
        owner.registered = registered
        owner.push(registered['head'])
        assert remote['head'] == registered['head']
    assert len(calls) == 1
    assert runtime.git is source_git and runtime.git.env == original_env
    with pytest.raises(Halt, match='identity_drift'):
        runtime.git.call('ls-remote', 'origin', 'refs/heads/main', 'refs/heads/fixture/source')
    assert calls[-1]['settings'].get('GIT_CONFIG_KEY_0') is None
    assert 'HOME' not in calls[-1]['settings']


@pytest.mark.platforms('posix')
def test_publisher_rechecks_pinned_credential_helper_before_remote_push(tmp_path, monkeypatch):
    owner, runtime, registered, calls, remote, original_env, binary = publication_fixture(tmp_path, monkeypatch)
    owner.inspect_source(registered)
    before = len(calls)
    binary.write_bytes(b'#!/bin/sh\nexit 1\n')
    with pytest.raises(Halt, match='publication_binary_changed'):
        owner.push(registered['head'])
    assert len(calls) == before and remote['head'] is None
    assert runtime.git.env == original_env
