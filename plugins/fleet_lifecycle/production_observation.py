"""Exact hosted-source predicates; no writes, rollout creation or live acceptance."""
import re

from .controller import require


def _bindings(recipe, snapshot):
    require(isinstance(recipe, dict) and isinstance(snapshot, dict), 'production_observation_shape')
    config = recipe.get('production')
    require(isinstance(config, dict), 'production_capability_missing')
    keys = {'project', 'project_number', 'region', 'backend', 'repository_resource', 'root_directory', 'live_url'}
    require(keys <= config.keys() and all(isinstance(config[key], str) and config[key] for key in keys),
            'production_capability_shape')
    require(re.fullmatch(r'[0-9]+', config['project_number']) is not None, 'production_project_number')
    for name in ['project', 'backend', 'repository', 'traffic']:
        require(isinstance(snapshot.get(name), dict), 'production_observation_shape')
    project, backend, repository, traffic = (snapshot[name] for name in ['project', 'backend', 'repository', 'traffic'])
    root = f"projects/{config['project']}/locations/{config['region']}/backends/{config['backend']}"
    require(project.get('projectId') == config['project'] and project.get('projectNumber') == config['project_number'],
            'production_project_changed')
    require(backend.get('name') == root and traffic.get('name') == root+'/traffic', 'production_backend_changed')
    require(backend.get('repository') == config['repository_resource'] and repository.get('name') == config['repository_resource'],
            'production_repository_resource_changed')
    require(isinstance(recipe.get('repository'), str) and repository.get('cloneUri') == 'https://github.com/'+recipe['repository']+'.git',
            'production_repository_changed')
    require(backend.get('rootDirectory') == config['root_directory'], 'production_root_changed')
    policy = traffic.get('rolloutPolicy')
    require(isinstance(policy, dict) and policy.get('codebaseBranch') == recipe.get('target_branch')
            and isinstance(recipe.get('target_branch'), str), 'production_branch_policy_changed')
    uri = backend.get('uri')
    require(isinstance(uri, str) and config['live_url'].startswith('https://'), 'production_live_url_changed')
    actual = uri if uri.startswith('https://') else 'https://'+uri
    require(actual.rstrip('/') == config['live_url'].rstrip('/'), 'production_live_url_changed')
    require(snapshot.get('unreachable') == [], 'production_observation_unreachable')
    return config, root


def _resource(config, value, kind):
    require(isinstance(value, str), 'production_resource_shape')
    match = re.fullmatch(r'projects/([^/]+)/locations/([^/]+)/backends/([^/]+)/'+kind+r'/([A-Za-z0-9][A-Za-z0-9._-]*)', value)
    require(match is not None, 'production_resource_shape')
    project, region, backend, identifier = match.groups()
    require(project in {config['project'], config['project_number']} and region == config['region']
            and backend == config['backend'], 'production_resource_changed')
    return f"projects/{config['project']}/locations/{region}/backends/{backend}/{kind}/{identifier}"


def _serving(config, snapshot, expected_sha):
    require(isinstance(expected_sha, str) and re.fullmatch(r'[0-9a-f]{40}', expected_sha) is not None,
            'production_source_sha')
    backend, traffic = snapshot['backend'], snapshot['traffic']
    if backend.get('reconciling') is not False or traffic.get('reconciling') is not False:
        return None
    current = traffic.get('current')
    splits = current.get('splits') if isinstance(current, dict) else None
    if not isinstance(splits, list) or len(splits) != 1 or not isinstance(splits[0], dict):
        return None
    if type(splits[0].get('percent')) not in {int, float} or splits[0]['percent'] != 100:
        return None
    split = _resource(config, splits[0].get('build'), 'builds')
    serving = snapshot.get('serving')
    if not isinstance(serving, dict):
        return None
    name = _resource(config, serving.get('name'), 'builds')
    if name != split or serving.get('state') != 'READY' or serving.get('sourceHash') != expected_sha:
        return None
    return name


def baseline(recipe, snapshot, expected_sha):
    """Bind the pre-publication backend without granting publication authority."""
    config, root = _bindings(recipe, snapshot)
    serving = _serving(config, snapshot, expected_sha)
    require(serving is not None, 'production_baseline_not_exact_stable_source')
    return {'backend': root, 'source_sha': expected_sha, 'serving_build': serving,
            'live_url': config['live_url'], 'authority': 'none'}


def rollout(recipe, snapshot, expected_sha):
    """Certify hosting only; leave product/visual acceptance explicitly pending."""
    config, root = _bindings(recipe, snapshot)
    pending = {'status': 'observing', 'backend': root, 'source_sha': expected_sha, 'live_acceptance': 'pending'}
    serving = _serving(config, snapshot, expected_sha)
    if serving is None:
        return pending
    builds, rollouts = snapshot.get('builds'), snapshot.get('rollouts')
    require(isinstance(builds, list) and isinstance(rollouts, list), 'production_observation_shape')
    selected = []
    for build in builds:
        require(isinstance(build, dict), 'production_build_shape')
        if _resource(config, build.get('name'), 'builds') == serving:
            selected.append(build)
    require(len(selected) <= 1, 'production_build_ambiguous')
    if not selected or selected[0].get('state') != 'READY' or selected[0].get('sourceHash') != expected_sha:
        return pending
    successful = []
    for entry in rollouts:
        require(isinstance(entry, dict), 'production_rollout_shape')
        name = _resource(config, entry.get('name'), 'rollouts')
        if _resource(config, entry.get('build'), 'builds') == serving and entry.get('state') == 'SUCCEEDED':
            successful.append(name)
    if not successful:
        return pending
    return {'status': 'hosted_verified', 'backend': root, 'source_sha': expected_sha,
            'serving_build': serving, 'rollout_receipts': sorted(set(successful)),
            'live_url': config['live_url'], 'live_acceptance': 'pending'}
