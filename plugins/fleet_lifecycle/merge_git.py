"""Mechanical exact-object no-ff staging; owns no approval or push authority."""
import base64
import os
from pathlib import Path
import stat

from plugins.fleet_lifecycle.controller import canonical, digest, require, sha
from plugins.fleet_lifecycle.runtime import Git


class GitMergeStager:
    def __init__(self, plan, runtime, registered):
        self.plan, self.runtime, self.registered = plan, runtime, registered
        sha(plan.digest); sha(plan.data['base'], 40); sha(registered['head'], 40)
        self.private = Path(plan.data['state_root'])
        self.root = self.private / 'fleet-merges'
        self.workspace = self.root / plan.digest
        self.common = Path(runtime.git.call('rev-parse', '--path-format=absolute', '--git-common-dir').decode().strip())

    @staticmethod
    def _directory(path, *, private=False):
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and not path.is_symlink() and info.st_uid == os.getuid()
                and not stat.S_IMODE(info.st_mode) & (0o077 if private else 0o022), 'merge_namespace_changed')

    def _directories(self):
        self._directory(self.private, private=True)
        if self.root.exists() or self.root.is_symlink(): self._directory(self.root, private=True)
        if self.workspace.exists() or self.workspace.is_symlink(): self._directory(self.workspace)

    def _source(self):
        p, source, head = self.plan.data, self.runtime.git, self.registered['head']
        source.guard(p['branch'], head); source.clean()
        require(source.call('rev-list', '--parents', '-n', '1', head).decode().strip() == head + ' ' + p['base'],
                'merge_source_changed')
        diff = source.call('diff', '--no-ext-diff', '--no-textconv', '--binary', '--full-index', p['base'], head)
        require(digest(diff) == self.registered['snapshot']['diff_hash']
                and diff == base64.b64decode(self.registered['snapshot']['diff'], validate=True), 'merge_source_changed')
        require(Path(source.call('rev-parse', '--path-format=absolute', '--git-common-dir').decode().strip()) == self.common,
                'merge_namespace_changed')

    def _git(self, *, env=None):
        self._directories()
        require(self.workspace.is_dir() and self.workspace.resolve() == self.workspace, 'merge_namespace_changed')
        git = Git(self.runtime.git_binary, str(self.workspace), self.runtime.env if env is None else env)
        require(Path(git.call('rev-parse', '--path-format=absolute', '--git-common-dir').decode().strip()) == self.common
                and git.call('branch', '--show-current').decode().strip() == '', 'merge_namespace_changed')
        git.clean()
        return git

    def inspect(self):
        self._directories(); self._source()
        if not self.workspace.exists(): return None
        git = self._git()
        head = git.call('rev-parse', 'HEAD').decode().strip(); sha(head, 40)
        if head == self.plan.data['base']:
            return {'state': 'workspace', 'head': head, 'workspace': str(self.workspace)}
        return self._artifact(git, head)

    def create(self):
        self._directories(); self._source()
        require(not self.workspace.exists() and not self.workspace.is_symlink(), 'merge_namespace_changed')
        self.root.mkdir(mode=0o700, exist_ok=True); self._directories()
        self.runtime.git.call('-c', 'core.hooksPath=/dev/null', 'worktree', 'add', '--detach',
                              str(self.workspace), self.plan.data['base'])
        require(self.inspect()['state'] == 'workspace', 'merge_workspace_changed')

    def stage(self):
        observed = self.inspect()
        require(observed is not None and observed['state'] == 'workspace', 'merge_workspace_changed')
        identity = self.plan.data['commit']
        env = {**self.runtime.env, 'GIT_AUTHOR_NAME': identity['name'], 'GIT_AUTHOR_EMAIL': identity['email'],
               'GIT_COMMITTER_NAME': identity['name'], 'GIT_COMMITTER_EMAIL': identity['email']}
        git = self._git(env=env)
        git.call('-c', 'core.hooksPath=/dev/null', 'merge', '--no-ff', '--no-gpg-sign',
                 '-m', 'Merge reviewed source: ' + self.plan.data['task_id'], self.registered['head'])
        require(self.inspect()['state'] == 'merged', 'merge_artifact_changed')

    def _artifact(self, git, merged):
        p, expected = self.plan.data, self.registered
        parents = git.call('show', '-s', '--format=%P', merged).decode().strip().split()
        tree = git.call('show', '-s', '--format=%T', merged).decode().strip(); sha(tree, 40)
        require(parents == [p['base'], expected['head']]
                and tree == git.call('show', '-s', '--format=%T', expected['head']).decode().strip(),
                'merge_artifact_changed')
        require(git.call('diff', '--name-only', p['base'], merged).decode().splitlines() == p['candidate_paths'],
                'merge_artifact_changed')
        diff = git.call('diff', '--no-ext-diff', '--no-textconv', '--binary', '--full-index', p['base'], merged)
        require(diff == base64.b64decode(expected['snapshot']['diff'], validate=True)
                and digest(diff) == expected['snapshot']['diff_hash'], 'merge_artifact_changed')
        git.call('diff', '--check', p['base'], merged)
        manifest = expected['snapshot']['manifest']
        require(digest(canonical(manifest)) == expected['snapshot']['manifest_hash'], 'merge_artifact_changed')
        for item in manifest:
            mode = git.call('ls-tree', merged, '--', item['path']).decode()
            require(mode.startswith('100644 blob ')
                    and digest(git.call('show', merged + ':' + item['path'])) == item['sha256'],
                    'merge_artifact_changed')
        self._source()
        return {'state': 'merged', 'sha': merged, 'head': expected['head'], 'base': p['base'],
                'parents': parents, 'tree': tree, 'diff_hash': digest(diff),
                'manifest_hash': expected['snapshot']['manifest_hash'], 'workspace': str(self.workspace)}
