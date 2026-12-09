"""Pinned gh metadata and exact normal Git publication; never merge/deploy."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess

from plugins.fleet_lifecycle.controller import Halt, digest, require


class GitHubPublication:
    def __init__(self, plan, runtime, recipe):
        from plugins.fleet_lifecycle.publication import validate_recipe
        validate_recipe(recipe)
        self.plan, self.runtime, self.recipe = plan, runtime, recipe
        self.registered = None
        self._binary()

    def _binary(self):
        path = Path(self.recipe['gh_binary'])
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            before = os.fstat(stream.fileno())
            require(stat.S_ISREG(before.st_mode) and before.st_uid in {0, os.getuid()}
                    and not stat.S_IMODE(before.st_mode) & 0o022 and before.st_mode & 0o111
                    and before.st_size <= 128 * 1024 * 1024, 'publication_binary_changed')
            checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
            after = os.fstat(stream.fileno())
        require(checksum == self.recipe['gh_sha256'] and before.st_size == after.st_size
                and before.st_mtime_ns == after.st_mtime_ns, 'publication_binary_changed')

    def _run(self, args, *, as_json=True):
        self._binary()
        env = {'HOME': str(Path.home()), 'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8',
               'GH_PROMPT_DISABLED': '1', 'GIT_TERMINAL_PROMPT': '0'}
        process = subprocess.run([self.recipe['gh_binary'], *args], env=env,
                                 cwd=self.plan.data['workspace'], capture_output=True, timeout=120)
        if process.returncode != 0:
            # Caller must reconcile remote state before any repeated effect.
            raise OSError('publication transport failed')
        require(len(process.stdout) <= 512 * 1024 and len(process.stderr) <= 64 * 1024,
                'publication_output_limit')
        try:
            text = process.stdout.decode('utf-8')
            return json.loads(text) if as_json else text.strip()
        except (UnicodeError, ValueError) as exc:
            raise Halt('publication_response_invalid') from exc

    def _remote_git(self, *args):
        from plugins.fleet_lifecycle.runtime import Git
        # Source Git deliberately cannot use a network or credentials. Only the
        # publisher adapter gets HTTPS plus the already-authenticated, pinned gh
        # helper, as command-scoped config; the source adapter keeps its own env.
        source = self.runtime.git
        helper = '!' + shlex.quote(self.recipe['gh_binary']) + ' auth git-credential'
        env = {**source.env, 'HOME': str(Path.home()), 'GH_PROMPT_DISABLED': '1',
               'GIT_CONFIG_COUNT': '3',
               'GIT_CONFIG_KEY_0': 'protocol.https.allow', 'GIT_CONFIG_VALUE_0': 'always',
               'GIT_CONFIG_KEY_1': 'credential.helper', 'GIT_CONFIG_VALUE_1': '',
               'GIT_CONFIG_KEY_2': 'credential.https://github.com.helper', 'GIT_CONFIG_VALUE_2': helper}
        return Git(source.executable, source.workspace, env).call(*args)

    def _refs(self):
        p, r = self.plan.data, self.recipe
        self._binary()
        raw = self._remote_git('ls-remote', 'origin', 'refs/heads/' + r['target_branch'],
                               'refs/heads/' + p['branch']).decode()
        rows = {}
        for line in raw.splitlines():
            match = re.fullmatch(r'([0-9a-f]{40})\t(refs/heads/.+)', line)
            require(match is not None and match[2] not in rows, 'publication_refs_invalid')
            rows[match[2]] = match[1]
        require(set(rows) <= {'refs/heads/' + r['target_branch'], 'refs/heads/' + p['branch']},
                'publication_refs_invalid')
        return {'target': rows.get('refs/heads/' + r['target_branch']),
                'branch': rows.get('refs/heads/' + p['branch'])}

    def inspect_source(self, registered):
        p, git, head = self.plan.data, self.runtime.git, registered['head']
        git.guard(p['branch'], head)
        git.clean()
        expected = 'https://github.com/' + self.recipe['repository'] + '.git'
        require(git.call('remote', 'get-url', 'origin').decode().strip() == expected
                and git.call('remote', 'get-url', '--push', 'origin').decode().strip() == expected,
                'publication_remote_changed')
        require(git.call('rev-list', '--parents', '-n', '1', head).decode().strip() == head + ' ' + p['base'],
                'publication_source_changed')
        require(git.call('diff', '--name-only', p['base'], head).decode().splitlines() == p['candidate_paths'],
                'publication_source_changed')
        diff = git.call('diff', '--no-ext-diff', '--no-textconv', '--binary', '--full-index', p['base'], head)
        require(digest(diff) == registered['snapshot']['diff_hash']
                and diff == base64.b64decode(registered['snapshot']['diff'], validate=True),
                'publication_source_changed')
        git.call('diff', '--check', p['base'], head)
        self.registered = registered
        return self._refs()

    def push(self, head):
        require(self.registered is not None and self.registered['head'] == head, 'publication_source_changed')
        self.runtime.git.guard(self.plan.data['branch'], head)
        self.runtime.git.clean()
        self._binary()
        try:
            self._remote_git('push', 'origin', head + ':refs/heads/' + self.plan.data['branch'])
        except Exception as exc:
            if isinstance(exc, Halt) and exc.code == 'interrupted_action':
                raise
            raise OSError('publication push reply uncertain') from exc

    def _pr(self, number):
        require(type(number) is int and number > 0, 'publication_response_invalid')
        repo = self.recipe['repository']
        value = self._run(['api', 'repos/' + repo + '/pulls/' + str(number)])
        files = self._run(['api', 'repos/' + repo + '/pulls/' + str(number) + '/files?per_page=100'])
        require(isinstance(value, dict) and isinstance(files, list) and len(files) <= 100,
                'publication_response_invalid')
        require(value.get('number') == number and isinstance(value.get('head'), dict)
                and isinstance(value.get('base'), dict), 'publication_response_invalid')
        return {'url': value.get('html_url'), 'head': value['head'].get('sha'),
                'head_branch': value['head'].get('ref'), 'base': value['base'].get('sha'),
                'target_branch': value['base'].get('ref'), 'draft': value.get('draft'),
                'state': value.get('state'), 'body': value.get('body'),
                'files': [item.get('filename') for item in files]}

    def find_pr(self):
        rows = self._run(['pr', 'list', '--repo', self.recipe['repository'], '--head', self.plan.data['branch'],
                          '--state', 'all', '--json', 'number'])
        require(isinstance(rows, list) and len(rows) <= 1, 'publication_pr_ambiguous')
        return self._pr(rows[0]['number']) if rows else None

    def create_pr(self, head, body):
        url = self._run(['pr', 'create', '--repo', self.recipe['repository'], '--draft',
                         '--base', self.recipe['target_branch'], '--head', self.plan.data['branch'],
                         '--title', 'Reviewed source change: ' + self.plan.data['task_id'], '--body', body], as_json=False)
        prefix = 'https://github.com/' + self.recipe['repository'] + '/pull/'
        require(isinstance(url, str) and url.startswith(prefix)
                and re.fullmatch(r'[1-9][0-9]*', url[len(prefix):]), 'publication_response_invalid')
        return self._pr(int(url[len(prefix):]))

    def verify_pr(self, pr, head, body, *, draft=True):
        prefix = 'https://github.com/' + self.recipe['repository'] + '/pull/'
        require(isinstance(pr, dict) and isinstance(pr.get('url'), str) and pr['url'].startswith(prefix)
                and re.fullmatch(r'[1-9][0-9]*', pr['url'][len(prefix):]), 'publication_pr_changed')
        observed = self._pr(int(pr['url'][len(prefix):]))
        p = self.plan.data
        require(observed['url'] == pr['url'] and observed['head'] == head
                and observed['head_branch'] == p['branch'] and observed['base'] == p['base']
                and observed['target_branch'] == self.recipe['target_branch']
                and type(draft) is bool and observed['draft'] is draft and observed['state'] == 'open'
                and observed['body'] == body and observed['files'] == p['candidate_paths'], 'publication_pr_changed')
        require(self._refs() == {'target': p['base'], 'branch': head}, 'publication_remote_changed')
        return observed


    def mark_ready(self, pr, head, body):
        self.verify_pr(pr, head, body)
        require(self.registered is not None and self.registered['head'] == head, 'ready_source_changed')
        require(self.inspect_source(self.registered) == {'target': self.plan.data['base'], 'branch': head},
                'ready_remote_changed')
        number = pr['url'].rsplit('/', 1)[1]
        try:
            self._run(['pr', 'ready', number, '--repo', self.recipe['repository']], as_json=False)
        except Exception as exc:
            if isinstance(exc, Halt) and exc.code == 'interrupted_action':
                raise
            raise OSError('READY reply uncertain; read remote state') from exc
