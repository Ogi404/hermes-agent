"""Real disposable Git objects/worktrees; no remote, roles or model calls."""
import base64
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from plugins.fleet_lifecycle.controller import Halt, canonical, digest
from plugins.fleet_lifecycle.runtime import Git


def setup(tmp_path):
    binary = shutil.which('git'); assert binary
    repo = tmp_path / 'source'
    home = tmp_path / 'director'; home.mkdir(mode=0o700)
    env = {'PATH': '/usr/bin:/bin', 'HOME': str(home), 'LANG': 'C.UTF-8',
           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
           'GIT_AUTHOR_NAME': 'Fixture', 'GIT_AUTHOR_EMAIL': 'fixture@example.invalid',
           'GIT_COMMITTER_NAME': 'Fixture', 'GIT_COMMITTER_EMAIL': 'fixture@example.invalid'}
    subprocess.run([binary, '-c', 'core.hooksPath=/dev/null', 'init', '-b', 'fixture/source', str(repo)],
                   env=env, check=True, capture_output=True)
    git = Git(binary, str(repo), env)
    path = repo / 'scope.py'; path.write_text('VALUE = 1\n'); path.chmod(0o644)
    git.call('add', '--', 'scope.py'); git.call('commit', '--no-gpg-sign', '-m', 'Fixture base')
    base = git.call('rev-parse', 'HEAD').decode().strip()
    path.write_text('VALUE = 2\n')
    git.call('add', '--', 'scope.py'); git.call('commit', '--no-gpg-sign', '-m', 'Fixture reviewed head')
    head = git.call('rev-parse', 'HEAD').decode().strip()
    diff = git.call('diff', '--no-ext-diff', '--no-textconv', '--binary', '--full-index', base, head)
    manifest = [{'path': 'scope.py', 'sha256': digest(path.read_bytes()),
                 'bytes': base64.b64encode(path.read_bytes()).decode()}]
    plan = SimpleNamespace(digest='c'*64, data={'workspace': str(repo), 'base': base,
        'branch': 'fixture/source', 'candidate_paths': ['scope.py'], 'task_id': 't_fixture', 'state_root': str(home),
        'profiles': {'director': {'home': str(home)}},
        'commit': {'name': 'Fixture', 'email': 'fixture@example.invalid'}})
    runtime = SimpleNamespace(git=git, git_binary=binary, env=env)
    registered = {'head': head, 'snapshot': {'diff': base64.b64encode(diff).decode(),
        'diff_hash': digest(diff), 'manifest': manifest, 'manifest_hash': digest(canonical(manifest))}}
    return plan, runtime, registered


def module():
    assert importlib.util.find_spec('plugins.fleet_lifecycle.merge_git') is not None, 'missing exact local Git merge adapter'
    from plugins.fleet_lifecycle import merge_git
    return merge_git


def test_actual_no_ff_merge_preserves_reviewed_tree_diff_parents_and_source_worktree(tmp_path):
    plan, runtime, registered = setup(tmp_path)
    source_head = runtime.git.call('rev-parse', 'HEAD')
    source_status = runtime.git.call('status', '--porcelain=v1')
    owner = module().GitMergeStager(plan, runtime, registered)
    assert owner.inspect() is None
    owner.create()
    assert owner.inspect()['state'] == 'workspace'
    owner.stage()
    artifact = owner.inspect()
    assert artifact['state'] == 'merged' and artifact['parents'] == [plan.data['base'], registered['head']]
    assert artifact['sha'] not in artifact['parents']
    assert artifact['diff_hash'] == registered['snapshot']['diff_hash']
    assert artifact['manifest_hash'] == registered['snapshot']['manifest_hash']
    assert runtime.git.call('rev-parse', 'HEAD') == source_head
    assert runtime.git.call('status', '--porcelain=v1') == source_status == b''
    assert runtime.git.call('remote').strip() == b'', 'no remote publication is possible in this fixture'


def test_merge_adapter_rejects_source_head_movement_before_creating_a_worktree(tmp_path):
    plan, runtime, registered = setup(tmp_path)
    owner = module().GitMergeStager(plan, runtime, registered)
    p = Path(plan.data['workspace']) / 'scope.py'; p.write_text('VALUE = 3\n')
    runtime.git.call('add', '--', 'scope.py')
    runtime.git.call('commit', '--no-gpg-sign', '-m', 'Fixture unreviewed drift')
    with pytest.raises(Halt): owner.create()
    assert not owner.workspace.exists()


def test_merge_adapter_rejects_preexisting_symlink_in_its_owned_namespace(tmp_path):
    plan, runtime, registered = setup(tmp_path)
    owner = module().GitMergeStager(plan, runtime, registered)
    owner.workspace.parent.mkdir(mode=0o700)
    owner.workspace.symlink_to(Path(plan.data['workspace']), target_is_directory=True)
    with pytest.raises(Halt): owner.inspect()
    assert runtime.git.call('rev-parse', 'HEAD').decode().strip() == registered['head']
