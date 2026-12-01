"""Exact staged-object target publication; all remote effects here are doubles."""
import copy
import importlib.util

import pytest

from plugins.fleet_lifecycle.controller import Halt
from tests.plugins.test_fleet_publication_github import fixture


def module():
    assert importlib.util.find_spec('plugins.fleet_lifecycle.production_github') is not None, 'missing exact staged-merge GitHub publisher'
    from plugins.fleet_lifecycle import production_github
    return production_github


def setup(tmp_path,monkeypatch):
    current=module()
    plan,runtime,recipe,registered,remote,calls,gh_calls=fixture(tmp_path,monkeypatch)
    remote.update(branch=registered['head'],target=plan.data['base'])
    artifact={'state':'merged','sha':'e'*40,'head':registered['head'],'base':plan.data['base'],
        'parents':[plan.data['base'],registered['head']],'tree':'a'*40,
        'diff_hash':registered['snapshot']['diff_hash']}
    class Stager:
        def __init__(self,*args): pass
        def inspect(self): return copy.deepcopy(artifact)
    monkeypatch.setattr(current,'GitMergeStager',Stager)
    original=runtime.git.call
    def call(*args):
        if args[0]=='ls-remote':
            calls.append(args)
            return (remote['target']+'\trefs/heads/main\n'+registered['head']+'\trefs/heads/'+plan.data['branch']+'\n').encode()
        if args[0]=='push' and args[-1].endswith(':refs/heads/main'):
            calls.append(args);remote['target']=args[-1].split(':')[0]
            if remote.get('lose_push_reply'): raise Halt(remote.get('push_failure_code','fixture uncertain native reply'))
            return b''
        return original(*args)
    monkeypatch.setattr(runtime.git,'call',call)
    owner=current.GitHubProduction(plan,runtime,recipe)
    owner.inspect_source(registered)
    pr=owner.create_pr(registered['head'],'Exact production fixture body')
    remote['pr'].update(draft=False)
    return owner,plan,registered,remote,artifact,pr,calls


def test_production_transport_publishes_only_the_rechecked_local_merge_by_normal_push(tmp_path,monkeypatch):
    owner,plan,registered,remote,artifact,pr,calls=setup(tmp_path,monkeypatch)
    owner.publish_merge(artifact)
    assert remote['target']==artifact['sha']
    assert [args for args in calls if args[0]=='push']==[('push','origin',artifact['sha']+':refs/heads/main')]
    assert all('--force' not in args and '--force-with-lease' not in args for args in calls)


@pytest.mark.parametrize('code',['fixture uncertain native reply','interrupted_action'])
def test_production_transport_preserves_uncertain_push_for_consumer_readback(tmp_path,monkeypatch,code):
    owner,plan,registered,remote,artifact,pr,calls=setup(tmp_path,monkeypatch)
    remote['lose_push_reply']=True;remote['push_failure_code']=code
    error,reason=(Halt,'interrupted_action') if code=='interrupted_action' else (OSError,'uncertain')
    with pytest.raises(error,match=reason):owner.publish_merge(artifact)
    assert owner.inspect_source(registered)['target']==artifact['sha']
    assert sum(args[0]=='push' for args in calls)==1


def test_merged_verification_requires_canonical_closed_pr_exact_source_and_merge_object(tmp_path,monkeypatch):
    owner,plan,registered,remote,artifact,pr,calls=setup(tmp_path,monkeypatch)
    owner.publish_merge(artifact)
    remote['pr'].update(state='closed',merged=True,merge_commit_sha=artifact['sha'])
    out=owner.verify_merged(pr,registered['head'],'Exact production fixture body',artifact)
    assert out['merge_sha']==artifact['sha'] and out['merged'] is True
    remote['pr']['merge_commit_sha']='0'*40
    with pytest.raises(Halt,match='production_pr_changed'):
        owner.verify_merged(pr,registered['head'],'Exact production fixture body',artifact)


def test_published_target_with_unchanged_open_pr_waits_for_canonical_merge_index(tmp_path,monkeypatch):
    owner,plan,registered,remote,artifact,pr,calls=setup(tmp_path,monkeypatch)
    owner.publish_merge(artifact)
    remote['pr']['merged']=False
    with pytest.raises(OSError,match='pending'):
        owner.verify_merged(pr,registered['head'],'Exact production fixture body',artifact)
    assert sum(args[0]=='push' for args in calls)==1
    remote['pr'].update(state='closed',merged=True,merge_commit_sha=artifact['sha'])
    assert owner.verify_merged(pr,registered['head'],'Exact production fixture body',artifact)['merged'] is True


def test_production_transport_rejects_changed_staged_artifact_without_target_push(tmp_path,monkeypatch):
    owner,plan,registered,remote,artifact,pr,calls=setup(tmp_path,monkeypatch)
    changed=copy.deepcopy(artifact);changed['sha']='0'*40
    with pytest.raises(Halt,match='production_merge_artifact_changed'):owner.publish_merge(changed)
    assert not any(args[0]=='push' for args in calls)
