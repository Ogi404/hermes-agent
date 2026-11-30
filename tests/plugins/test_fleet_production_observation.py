"""Production predicates use the observed SDK shape; entirely synthetic fixtures."""
import copy
import importlib.util

import pytest

from plugins.fleet_lifecycle.controller import Halt


def module():
    assert importlib.util.find_spec('plugins.fleet_lifecycle.production_observation') is not None, 'missing exact hosted artifact predicates'
    from plugins.fleet_lifecycle import production_observation
    return production_observation


def snapshot():
    root = 'projects/fixture-app/locations/europe-west4/backends/fixture'
    number = 'projects/123456789/locations/europe-west4/backends/fixture'
    repo = 'projects/fixture-app/locations/europe-west4/connections/fixture/gitRepositoryLinks/source'
    recipe = {'repository': 'example/controller', 'target_branch': 'main', 'production': {
        'project': 'fixture-app', 'project_number': '123456789', 'region': 'europe-west4',
        'backend': 'fixture', 'repository_resource': repo, 'root_directory': '/',
        'live_url': 'https://fixture.example.invalid'}}
    build = {'name': root+'/builds/fixture-build', 'state': 'READY', 'sourceHash': 'b'*40}
    value = {'project': {'projectId': 'fixture-app', 'projectNumber': '123456789'},
        'backend': {'name': root, 'uri': 'fixture.example.invalid', 'repository': repo,
                    'rootDirectory': '/', 'reconciling': False},
        'repository': {'name': repo, 'cloneUri': 'https://github.com/example/controller.git'},
        'traffic': {'name': root+'/traffic', 'reconciling': False,
            'rolloutPolicy': {'codebaseBranch': 'main'},
            'current': {'splits': [{'build': number+'/builds/fixture-build', 'percent': 100}]}},
        'serving': build, 'builds': [copy.deepcopy(build)],
        'rollouts': [{'name': root+'/rollouts/fixture-rollout', 'build': root+'/builds/fixture-build', 'state': 'SUCCEEDED'}],
        'unreachable': []}
    return recipe, value


def test_baseline_binds_actual_repo_policy_root_project_alias_and_ready_serving_source():
    recipe, value = snapshot()
    result = module().baseline(recipe, value, 'b'*40)
    assert result['source_sha'] == 'b'*40 and result['serving_build'].endswith('/builds/fixture-build')
    assert result['backend'] == value['backend']['name']


@pytest.mark.parametrize('case', ['repo', 'branch', 'root', 'project_alias', 'source', 'reconciling', 'unreachable'])
def test_baseline_rejects_drift_in_a_required_binding(case):
    recipe, value = snapshot()
    mutations = {
        'repo': lambda: value['repository'].update(cloneUri='https://github.com/other/repo.git'),
        'branch': lambda: value['traffic']['rolloutPolicy'].update(codebaseBranch='other'),
        'root': lambda: value['backend'].update(rootDirectory='/other'),
        'project_alias': lambda: value['traffic']['current']['splits'][0].update(build='projects/999/locations/europe-west4/backends/fixture/builds/fixture-build'),
        'source': lambda: value['serving'].update(sourceHash='0'*40),
        'reconciling': lambda: value['traffic'].update(reconciling=True),
        'unreachable': lambda: value.update(unreachable=['europe-west4']),
    }
    mutations[case]()
    with pytest.raises(Halt, match='production_'): module().baseline(recipe, value, 'b'*40)


def test_rollout_requires_exact_artifact_ready_succeeded_and_stable_single_split():
    recipe, value = snapshot()
    target = 'e'*40
    value['serving']['sourceHash'] = target
    value['builds'][0]['sourceHash'] = target
    value['builds'].append({'name': value['backend']['name']+'/builds/newer-unrelated',
                            'state': 'READY', 'sourceHash': 'a'*40})
    out = module().rollout(recipe, value, target)
    assert out['status'] == 'hosted_verified' and out['source_sha'] == target
    assert out['live_acceptance'] == 'pending', 'hosting is not visual feature acceptance'


@pytest.mark.parametrize('case', ['wrong_source', 'building', 'queued', 'split_traffic'])
def test_rollout_does_not_publish_completion_from_partial_or_unrelated_progress(case):
    recipe, value = snapshot()
    target = 'e'*40
    value['serving']['sourceHash'] = target
    value['builds'][0]['sourceHash'] = target
    mutations = {
        'wrong_source': lambda: value['serving'].update(sourceHash='a'*40),
        'building': lambda: value['builds'][0].update(state='BUILDING'),
        'queued': lambda: value['rollouts'][0].update(state='QUEUED'),
        'split_traffic': lambda: value['traffic']['current']['splits'].append({'build': value['backend']['name']+'/builds/old', 'percent': 1}),
    }
    mutations[case]()
    assert module().rollout(recipe, value, target)['status'] != 'hosted_verified'
