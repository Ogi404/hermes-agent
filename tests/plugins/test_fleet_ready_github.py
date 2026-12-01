"""Exercise the actual pinned gh adapter; subprocess/Git are recording doubles."""
import subprocess
from types import SimpleNamespace

import pytest

from plugins.fleet_lifecycle.controller import Halt
from tests.plugins.test_fleet_publication_github import fixture, module


@pytest.mark.parametrize('lose_reply', [False, True])
def test_ready_transport_marks_exact_verified_pr_without_merge_and_reads_back(tmp_path, monkeypatch, lose_reply):
    plan, runtime, recipe, registered, remote, calls, gh_calls = fixture(tmp_path, monkeypatch)
    owner = module().GitHubPublication(plan, runtime, recipe)
    owner.inspect_source(registered)
    owner.push(registered['head'])
    pr = owner.create_pr(registered['head'], 'Exact READY fixture body')
    original = module().subprocess.run
    def run(argv, **kwargs):
        if argv[1:3] != ['pr', 'ready']: return original(argv, **kwargs)
        gh_calls.append((argv, kwargs))
        assert argv == [recipe['gh_binary'], 'pr', 'ready', '2', '--repo', recipe['repository']]
        remote['pr']['draft'] = False
        if lose_reply: raise subprocess.TimeoutExpired(argv, 120)
        return SimpleNamespace(returncode=0, stdout=b'', stderr=b'Fixture READY reply')
    monkeypatch.setattr(module(), 'subprocess', SimpleNamespace(run=run))
    if lose_reply:
        with pytest.raises(OSError): owner.mark_ready(pr, registered['head'], 'Exact READY fixture body')
    else:
        owner.mark_ready(pr, registered['head'], 'Exact READY fixture body')
    actual = owner.verify_pr(pr, registered['head'], 'Exact READY fixture body', draft=False)
    assert actual['draft'] is False and actual['head'] == registered['head']
    assert sum(argv[1:3] == ['pr', 'ready'] for argv, kwargs in gh_calls) == 1
    assert all('merge' not in argv and '--force' not in argv for argv, kwargs in gh_calls)
    with pytest.raises(Halt, match='publication_pr_changed'):
        owner.verify_pr(pr, registered['head'], 'Exact READY fixture body')
