"""Pinned SDK transport boundary; actual Node GET compatibility qualified separately."""
import hashlib
import importlib.util
import json
from types import SimpleNamespace

import pytest

from plugins.fleet_lifecycle.controller import Halt
from tests.plugins.test_fleet_production_observation import snapshot


def module():
    assert importlib.util.find_spec('plugins.fleet_lifecycle.production_firebase') is not None, 'missing pinned GET-only hosting observer'
    from plugins.fleet_lifecycle import production_firebase
    return production_firebase


def fixture(tmp_path):
    recipe, value = snapshot()
    node = tmp_path/'node';node.write_bytes(b'fixture-node');node.chmod(0o755)
    sdk = tmp_path/'sdk';sdk.mkdir()
    names = ['package.json','lib/requireAuth.js','lib/gcp/apphosting.js','lib/gcp/devConnect.js','lib/apiv2.js','lib/api.js']
    hashes = {}
    for name in names:
        p=sdk/name;p.parent.mkdir(exist_ok=True,parents=True)
        data=json.dumps({'version':'15.30.1'}).encode() if name=='package.json' else b'fixture-owned-sdk'
        p.write_bytes(data);p.chmod(0o600);hashes[name]=hashlib.sha256(data).hexdigest()
    recipe['production'].update(schema=1,mode='firebase_branch_auto',node_binary=str(node),
        node_sha256=hashlib.sha256(node.read_bytes()).hexdigest(),sdk_root=str(sdk),sdk_version='15.30.1',sdk_files=hashes)
    return recipe,value,node,sdk


def test_observer_executes_only_pinned_node_with_explicit_json_and_minimal_environment(tmp_path,monkeypatch):
    recipe,value,node,sdk=fixture(tmp_path)
    calls=[];observer=module()
    monkeypatch.setenv('NODE_OPTIONS','unsafe-inherited-option')
    monkeypatch.setenv('FIREBASE_DEVELOPERCONNECT_LOCATION_OVERRIDE','other-region')
    def run(argv,**kwargs):
        calls.append((argv,kwargs))
        return SimpleNamespace(returncode=0,stdout=json.dumps(value).encode(),stderr=b'')
    monkeypatch.setattr(observer.subprocess,'run',run)
    plan=SimpleNamespace(data={'workspace':str(tmp_path)})
    assert observer.FirebaseObservation(plan,None,recipe).observe()==value
    argv,options=calls[0]
    assert argv[0]==str(node) and argv[1]=='-e'
    assert json.loads(options['input'])['sdk_root']==str(sdk)
    assert 'NODE_OPTIONS' not in options['env'] and 'FIREBASE_DEVELOPERCONNECT_LOCATION_OVERRIDE' not in options['env']
    assert options['timeout']==120 and len(calls)==1


@pytest.mark.parametrize('case',['node_bytes','sdk_bytes','symlink'])
def test_observer_rejects_changed_toolchain_before_any_process(tmp_path,monkeypatch,case):
    recipe,value,node,sdk=fixture(tmp_path)
    observer=module();calls=[]
    actions={
        'node_bytes':lambda:node.write_bytes(b'changed'),
        'sdk_bytes':lambda:(sdk/'lib/gcp/apphosting.js').write_bytes(b'changed'),
        'symlink':lambda:recipe['production'].update(node_binary=str(tmp_path/'linked-node')),
    }
    if case=='symlink':(tmp_path/'linked-node').symlink_to(node)
    actions[case]()
    monkeypatch.setattr(observer.subprocess,'run',lambda *args,**kwargs:calls.append(args))
    with pytest.raises((Halt,OSError)):
        observer.FirebaseObservation(SimpleNamespace(data={'workspace':str(tmp_path)}),None,recipe).observe()
    assert calls==[]


def test_installed_private_group_writable_sdk_layout_is_accepted_without_chmod(tmp_path,monkeypatch):
    recipe,value,node,sdk=fixture(tmp_path)
    for directory in [sdk,sdk/'lib',sdk/'lib/gcp']:
        directory.chmod(0o775)
    observer=module()
    monkeypatch.setattr(observer.subprocess,'run',lambda *args,**kwargs:SimpleNamespace(
        returncode=0,stdout=json.dumps(value).encode(),stderr=b''))
    assert observer.FirebaseObservation(SimpleNamespace(data={'workspace':str(tmp_path)}),None,recipe).observe()==value
    assert (sdk.stat().st_mode & 0o777)==0o775


def test_world_writable_sdk_remains_rejected_before_process(tmp_path,monkeypatch):
    recipe,value,node,sdk=fixture(tmp_path)
    sdk.chmod(0o777);observer=module();calls=[]
    monkeypatch.setattr(observer.subprocess,'run',lambda *args,**kwargs:calls.append(args))
    with pytest.raises(Halt,match='production_sdk_changed'):
        observer.FirebaseObservation(SimpleNamespace(data={'workspace':str(tmp_path)}),None,recipe).observe()
    assert calls==[]
