"""Explicit, reviewed local module-double data, not ambient runtime mocking."""
import copy
import pytest
from plugins.fleet_lifecycle.controller import Halt, Plan
from tests.plugins.test_fleet_project_verification import project_plan
from tests.plugins.test_fleet_project_browser import browser
from tests.plugins.test_fleet_task_intake import source as source
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home


def test_browser_capability_report_checks_recipe_without_claiming_runtime_readiness(source, tmp_path):
    from plugins.fleet_lifecycle.capabilities import capability_report
    policy, row, proposal, gate = source
    data = project_plan(tmp_path)
    browser(data, tmp_path)
    policy['installation']['resources'] = copy.deepcopy(data['resources'])
    project = policy['projects'][0]
    project['verification_profiles'] = {'browser_checks': copy.deepcopy(data['verification'])}
    result = capability_report(policy, project['slug'], board='default')
    assert result['profiles'] == [{'id': 'browser_checks', 'lane': 'fleet_project_exec', 'requires_tests': True}]
    assert result['execution_authorized'] is False


def test_browser_allows_only_explicit_source_bound_module_doubles(tmp_path):
    data = project_plan(tmp_path)
    spec = browser(data, tmp_path)
    spec['source_paths'] = sorted(spec['source_paths'] + ['src/__tests__/database-fixture.ts'])
    spec['module_stubs'] = {'firebase/firestore': 'src/__tests__/database-fixture.ts'}
    before = copy.deepcopy(data)
    Plan.validate(data)
    assert data == before


@pytest.mark.parametrize('case', ['unbound', 'relative_module', 'absolute_module', 'non_object'])
def test_browser_rejects_unbound_or_host_module_substitution(tmp_path, case):
    data = project_plan(tmp_path)
    spec = browser(data, tmp_path)
    spec['module_stubs'] = {'firebase/firestore': 'src/unknown.ts'}
    if case == 'relative_module': spec['module_stubs'] = {'../host': 'src/modules/risk.ts'}
    elif case == 'absolute_module': spec['module_stubs'] = {'/host': 'src/modules/risk.ts'}
    elif case == 'non_object': spec['module_stubs'] = []
    with pytest.raises(Halt): Plan.validate(data)
