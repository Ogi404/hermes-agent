"""Pinned gh + exact non-force Git publication transport; external doubles."""
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import shlex
from types import SimpleNamespace

import pytest

from plugins.fleet_lifecycle.controller import Halt, digest
from plugins.fleet_lifecycle import runtime as runtime_module


def module():
    assert importlib.util.find_spec('plugins.fleet_lifecycle.publication_github') is not None, 'missing bounded GitHub publication adapter'
    from plugins.fleet_lifecycle import publication_github
    return publication_github


def fixture(tmp_path, monkeypatch):
    binary = tmp_path / 'fixture-gh'
    binary.write_bytes(b'#!/bin/sh\nexit 0\n'); binary.chmod(0o700)
    base, head, diff = 'b'*40, 'f'*40, b'Exact synthetic reviewed diff\n'
    p = {'task_id': 't_fixture', 'base': base, 'workspace': str(tmp_path),
         'branch': 'fixture/source', 'candidate_paths': ['tests/test_example.py']}
    registered = {'stage': 'awaiting_push', 'head': head,
                  'snapshot': {'diff_hash': digest(diff), 'diff': base64.b64encode(diff).decode()}}
    calls, gh_calls = [], []
    remote = {'branch': None, 'pr': None}
    class Git:
        executable = '/fixture/git'
        workspace = tmp_path
        env = {'PATH': '/usr/bin:/bin', 'GIT_CONFIG_GLOBAL': '/dev/null',
               'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0'}
        def guard(self, branch, sha): assert (branch, sha) == (p['branch'], head)
        def clean(self): pass
        def call(self, *args):
            calls.append(args)
            if args[:2] == ('remote', 'get-url'): return b'https://github.com/example/controller.git\n'
            if args[0] == 'rev-list': return (head + ' ' + base + '\n').encode()
            if args[:2] == ('diff', '--name-only'): return b'tests/test_example.py\n'
            if args[:2] == ('diff', '--check'): return b''
            if args[0] == 'diff': return diff
            if args[0] == 'ls-remote':
                text = base + '\trefs/heads/main\n'
                if remote['branch']: text += remote['branch'] + '\trefs/heads/' + p['branch'] + '\n'
                return text.encode()
            if args[0] == 'push':
                assert args == ('push', 'origin', head + ':refs/heads/' + p['branch'])
                remote['branch'] = head; return b''
            raise AssertionError(args)
    recipe = {'schema': 1, 'repository': 'example/controller', 'target_branch': 'main',
              'gh_binary': str(binary), 'gh_sha256': hashlib.sha256(binary.read_bytes()).hexdigest()}
    def run(argv, **kwargs):
        gh_calls.append((argv, kwargs))
        a = argv[1:]
        if a[:2] == ['pr', 'list']: value = [] if remote['pr'] is None else [{'number': 2}]
        elif a[:2] == ['pr', 'create']:
            assert '--draft' in a and a[a.index('--head') + 1] == p['branch']
            remote['pr'] = {'number': 2, 'html_url': 'https://github.com/example/controller/pull/2',
                'state': 'open', 'draft': True, 'body': a[a.index('--body') + 1],
                'head': {'sha': head, 'ref': p['branch']}, 'base': {'sha': base, 'ref': 'main'}}
            return SimpleNamespace(returncode=0, stdout=b'https://github.com/example/controller/pull/2\n', stderr=b'')
        elif a[:2] == ['pr', 'ready']:
            assert a == ['pr','ready','2','--repo',recipe['repository']]
            remote['pr']['draft'] = False
            return SimpleNamespace(returncode=0,stdout=b'',stderr=b'')
        elif a[0] == 'api' and '/files?' in a[1]: value = [{'filename': path} for path in p['candidate_paths']]
        elif a[0] == 'api': value = remote['pr']
        else: raise AssertionError(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps(value).encode(), stderr=b'')
    runtime = SimpleNamespace(git=Git())
    def network_run(argv, **kwargs):
        assert argv[0] == runtime.git.executable
        args = argv[argv.index('-C') + 2:]
        settings = kwargs['env']
        assert settings['GIT_CONFIG_COUNT'] == '3'
        assert settings['GIT_CONFIG_KEY_0'] == 'protocol.https.allow'
        assert settings['GIT_CONFIG_VALUE_0'] == 'always'
        assert settings['GIT_CONFIG_KEY_1'] == 'credential.helper'
        assert settings['GIT_CONFIG_VALUE_1'] == ''
        assert settings['GIT_CONFIG_KEY_2'] == 'credential.https://github.com.helper'
        assert settings['GIT_CONFIG_VALUE_2'] == '!' + shlex.quote(recipe['gh_binary']) + ' auth git-credential'
        assert settings['HOME'] == str(Path.home()) and settings['GH_PROMPT_DISABLED'] == '1'
        assert settings['GIT_CONFIG_GLOBAL'] == '/dev/null'
        assert not any('TOKEN' in key or 'API_KEY' in key for key in settings)
        return SimpleNamespace(returncode=0, stdout=runtime.git.call(*args), stderr=b'')
    monkeypatch.setattr(runtime_module, 'run', network_run)
    monkeypatch.setattr(module(), 'subprocess', SimpleNamespace(run=run))
    return SimpleNamespace(data=p), runtime, recipe, registered, remote, calls, gh_calls


def test_transport_pins_binary_exact_source_normal_push_and_verified_draft(tmp_path, monkeypatch):
    plan, runtime, recipe, registered, _remote, calls, gh_calls = fixture(tmp_path, monkeypatch)
    owner = module().GitHubPublication(plan, runtime, recipe)
    assert owner.inspect_source(registered) == {'target': plan.data['base'], 'branch': None}
    assert owner.find_pr() is None
    owner.push(registered['head'])
    pr = owner.create_pr(registered['head'], 'Exact fixture PR body')
    verified = owner.verify_pr(pr, registered['head'], 'Exact fixture PR body')
    assert verified['url'] == 'https://github.com/example/controller/pull/2' and verified['draft'] is True
    assert verified['files'] == plan.data['candidate_paths']
    assert all('--force' not in args for args in calls)
    for argv, kwargs in gh_calls:
        assert argv[0] == recipe['gh_binary'] and kwargs['timeout'] <= 120
        assert not any('TOKEN' in key or 'API_KEY' in key for key in kwargs['env'])


def test_transport_preserves_uncertain_native_git_push_for_readback_reconciliation(tmp_path, monkeypatch):
    plan, runtime, recipe, registered, _remote, calls, _gh_calls = fixture(tmp_path, monkeypatch)
    owner = module().GitHubPublication(plan, runtime, recipe)
    owner.inspect_source(registered)
    original = runtime.git.call
    def lost_reply(*args):
        value = original(*args)
        if args[0] == 'push': raise Halt('identity_drift')
        return value
    monkeypatch.setattr(runtime.git, 'call', lost_reply)
    with pytest.raises(OSError, match='publication push reply uncertain'):
        owner.push(registered['head'])
    assert owner.inspect_source(registered)['branch'] == registered['head']
    assert sum(args[0] == 'push' for args in calls) == 1


def test_transport_rejects_changed_binary_before_any_gh_call(tmp_path, monkeypatch):
    plan, runtime, recipe, _registered, _remote, calls, gh_calls = fixture(tmp_path, monkeypatch)
    recipe['gh_sha256'] = '0'*64
    with pytest.raises(Halt, match='publication_binary_changed'):
        module().GitHubPublication(plan, runtime, recipe)
    assert gh_calls == [] and calls == []


def test_transport_rejects_wrong_pr_head_without_claiming_verification(tmp_path, monkeypatch):
    plan, runtime, recipe, registered, remote, _calls, _gh_calls = fixture(tmp_path, monkeypatch)
    owner = module().GitHubPublication(plan, runtime, recipe)
    owner.inspect_source(registered)
    pr = owner.create_pr(registered['head'], 'Fixture body')
    remote['pr']['head']['sha'] = '0'*40
    with pytest.raises(Halt, match='publication_pr_changed'):
        owner.verify_pr(pr, registered['head'], 'Fixture body')


@pytest.mark.parametrize('effect',['push','ready'])
def test_publication_transport_preserves_control_signal_after_effect(tmp_path,monkeypatch,effect):
    plan,runtime,recipe,registered,_remote,calls,gh_calls=fixture(tmp_path,monkeypatch)
    owner=module().GitHubPublication(plan,runtime,recipe)
    owner.inspect_source(registered)
    if effect=='push':
        original=runtime.git.call
        def interrupted(*args):
            value=original(*args)
            if args[0]=='push':raise Halt('interrupted_action')
            return value
        monkeypatch.setattr(runtime.git,'call',interrupted)
        with pytest.raises(Halt,match='interrupted_action'):owner.push(registered['head'])
        assert owner.inspect_source(registered)['branch']==registered['head']
    else:
        owner.push(registered['head'])
        pr=owner.create_pr(registered['head'],'Typed READY fixture')
        original=module().subprocess.run
        def interrupted(argv,**kwargs):
            value=original(argv,**kwargs)
            if argv[1:3]==['pr','ready']:raise Halt('interrupted_action')
            return value
        monkeypatch.setattr(module().subprocess,'run',interrupted)
        with pytest.raises(Halt,match='interrupted_action'):
            owner.mark_ready(pr,registered['head'],'Typed READY fixture')
        assert owner.verify_pr(pr,registered['head'],'Typed READY fixture',draft=False)['draft'] is False
        assert sum(argv[1:3]==['pr','ready'] for argv,kw in gh_calls)==1
    assert sum(args[0]=='push' for args in calls)==1
