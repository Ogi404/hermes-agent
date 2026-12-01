"""Admission must keep trusted verifier assets outside the candidate workspace.

Real admission and read-only capability callers with disposable native fixtures.
No worker, model, browser or live application is invoked by these tests.
"""
import copy
from pathlib import Path

import pytest

from plugins.fleet_lifecycle.controller import Halt, Plan, canonical, digest
from tests.plugins.test_fleet_project_browser import browser
from tests.plugins.test_fleet_project_verification import _runtime
from tests.plugins.test_fleet_project_visual_handoff import preview
from tests.plugins.test_fleet_task_intake import source as source
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home


ASSETS = [('project', 'runner')]
ASSETS += [('browser', key) for key in ('runner', 'script', 'loader', 'build_root')]
ASSETS += [('preview', key) for key in ('runner', 'script', 'build_root', 'baseline')]


def recipe(tmp_path, monkeypatch, lane):
    rt, data, _ = _runtime(tmp_path, monkeypatch)
    spec = data['verification']
    if lane == 'browser':
        spec = browser(data, tmp_path)
    elif lane == 'preview':
        spec = preview(rt, data, tmp_path)
    Plan.validate(data)  # Each rejection starts with an actually valid plan.
    return data, spec


def relocate(spec, name, target):
    if name == 'build_root':
        target.mkdir(parents=True, exist_ok=True)
    else:
        raw = Path(spec[name]).read_bytes()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        assert digest(target.read_bytes()) == spec[name + '_sha256']
    spec[name] = str(target)


@pytest.mark.parametrize('lane,name', ASSETS)
@pytest.mark.parametrize('location', ['descendant', 'workspace_itself'])
def test_candidate_owned_verifier_asset_is_rejected_at_plan_admission(tmp_path, monkeypatch, lane, name, location):
    data, spec = recipe(tmp_path, monkeypatch, lane)
    workspace = Path(data['workspace'])
    if location == 'descendant':
        # Preserve actual approved bytes/hash: hash drift cannot explain rejection.
        relocate(spec, name, workspace / 'verifier-assets' / name)
    else:
        spec[name] = str(workspace)
    before = copy.deepcopy(data)
    with pytest.raises(Halt) as caught:
        Plan.validate(data)
    assert caught.value.code == 'invalid_plan'
    assert data == before


@pytest.mark.parametrize('lane,name', ASSETS)
def test_external_sibling_with_workspace_name_prefix_remains_accepted(tmp_path, monkeypatch, lane, name):
    data, spec = recipe(tmp_path, monkeypatch, lane)
    target = Path(data['workspace'] + '-deployment-assets') / name
    relocate(spec, name, target)
    before = canonical(data)
    Plan.validate(data)
    assert canonical(data) == before


@pytest.mark.parametrize('lane', ['project', 'browser', 'preview'])
def test_readonly_capability_syntax_does_not_require_task_workspace(source, tmp_path, monkeypatch, lane):
    from plugins.fleet_lifecycle.capabilities import capability_report
    policy, _, _, _ = source
    data, _ = recipe(tmp_path, monkeypatch, lane)
    policy['installation']['resources'] = copy.deepcopy(data['resources'])
    project = policy['projects'][0]
    project['verification_profiles'] = {'syntax_only': copy.deepcopy(data['verification'])}
    before = canonical(policy)
    result = capability_report(policy, project['slug'], board='default')
    assert result['profiles'] == [{'id': 'syntax_only', 'lane': 'fleet_project_exec', 'requires_tests': True}]
    assert result['execution_authorized'] is False
    assert canonical(policy) == before


@pytest.mark.parametrize('value', ['missing', None, 'relative/workspace'])
def test_real_admission_cannot_bypass_asset_guard_by_omitting_workspace(tmp_path, monkeypatch, value):
    data, _ = recipe(tmp_path, monkeypatch, 'browser')
    if value == 'missing':
        del data['workspace']
    else:
        data['workspace'] = value
    before = copy.deepcopy(data)
    with pytest.raises(Halt) as caught:
        Plan.validate(data)
    assert caught.value.code == 'invalid_plan'
    assert data == before
