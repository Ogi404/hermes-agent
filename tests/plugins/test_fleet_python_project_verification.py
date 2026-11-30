"""Generic offline Python-project checks, not the Hermes-specific test runner.

External Docker is a recording fake; source archive/snapshot/Git are real and
throwaway. These fixtures are not project acceptance or production tests.
"""
import base64
import copy
import importlib.util
import io
import json
from pathlib import Path
import tarfile
from types import SimpleNamespace

import pytest

from plugins.fleet_lifecycle import runtime as runtime_module
from plugins.fleet_lifecycle.controller import Halt, Plan, canonical, digest, verification_lane
from tests.plugins.test_fleet_lifecycle_controller import plan_data


def python_plan(tmp_path):
    p = plan_data(tmp_path)
    paths = ['example.py', 'tests/test_example.py']
    p.update(schema=2, mutation=None, candidate_paths=paths, test_files=['tests/test_example.py'],
             changes=[{'path': name, 'base_sha256': None} for name in paths])
    p['verification'] = {'lane': 'python_project', 'image': 'sha256:' + 'e' * 64,
                         'python': '/usr/local/bin/python', 'manifest_files': ['pyproject.toml']}
    return p


def adapter():
    name = 'plugins.fleet_lifecycle.project_python'
    assert importlib.util.find_spec(name) is not None, 'no contained Python-project verification adapter'
    from plugins.fleet_lifecycle.project_python import PythonProjectVerifier
    return PythonProjectVerifier


def test_python_project_contract_uses_image_dependencies_without_hermes_runner(tmp_path):
    p = python_plan(tmp_path)
    before = copy.deepcopy(p)
    Plan.validate(p)
    assert verification_lane(p) == 'python_project'
    assert p == before


@pytest.mark.parametrize('case', ['floating_image', 'relative_python', 'shell_override', 'empty_manifests', 'extra_network'])
def test_python_project_rejects_unpinned_or_task_command_execution(tmp_path, case):
    p = python_plan(tmp_path)
    v = p['verification']
    key, value = {
        'floating_image': ('image', 'python:latest'),
        'relative_python': ('python', 'python'),
        'shell_override': ('command', 'arbitrary shell'),
        'empty_manifests': ('manifest_files', []),
    }.get(case, ('network', 'bridge'))
    v[key] = value
    with pytest.raises(Halt): Plan.validate(p)


def test_real_runtime_verification_dispatch_calls_python_project_adapter(tmp_path, monkeypatch):
    _cls = adapter()
    from plugins.fleet_lifecycle import project_python
    rt = runtime_module.Runtime.__new__(runtime_module.Runtime)
    rt.p = python_plan(tmp_path)
    calls = []
    class RecordingAdapter:
        def __init__(self, runtime):
            assert runtime is rt
        def verify(self, state):
            calls.append(state)
            return [{'lane': 'python_project', 'returncode': 0}]
    monkeypatch.setattr(project_python, 'PythonProjectVerifier', RecordingAdapter)
    state = {'snapshot': {'manifest': [], 'manifest_hash': 'a' * 64}, 'owned': []}
    assert rt.action('verify', state, None) == [{'lane': 'python_project', 'returncode': 0}]
    assert calls == [state]


def test_python_project_preserves_disposable_project_root_for_namespace_imports(tmp_path):
    import subprocess
    import sys
    from plugins.fleet_lifecycle import project_python
    factory = getattr(project_python, 'pytest_argv', None)
    assert callable(factory), 'isolated Pytest invocation has no explicit project-root import contract'
    (tmp_path / 'tests').mkdir()
    (tmp_path / 'tests/fakes.py').write_text('MARKER = 73\n')
    (tmp_path / 'pytest.py').write_text("raise RuntimeError('candidate must not shadow trusted Pytest')\n")
    (tmp_path / 'tests/test_probe.py').write_text(
        'from pathlib import Path\nimport pytest\nfrom tests.fakes import MARKER\n'
        'def test_namespace_import():\n    assert MARKER == 73\n'
        '    assert not Path(pytest.__file__).resolve().is_relative_to(Path.cwd())\n')
    env = {'PATH': '/usr/bin:/bin'}
    old = subprocess.run([sys.executable, '-I', '-c', 'import tests.fakes'],
                         cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15)
    assert old.returncode != 0 and 'tests' in old.stderr
    argv = factory(sys.executable, ['tests/test_probe.py'])
    result = subprocess.run([*argv, '--basetemp=' + str(tmp_path / 'pytest-temp'),
                             '--junitxml=' + str(tmp_path / 'child-results.xml')],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '1 passed' in result.stdout
    import xml.etree.ElementTree as ET
    cases = list(ET.parse(tmp_path / 'child-results.xml').iter('testcase'))
    assert len(cases) == 1 and cases[0].get('name') == 'test_namespace_import'
    assert '-I' in argv and argv[-1] == 'tests/test_probe.py'


def test_python_project_allows_only_declared_immutable_image_cache_paths(tmp_path):
    p = python_plan(tmp_path)
    p['verification']['cache_env'] = {'TIKTOKEN_CACHE_DIR': '/opt/fleet-cache/tiktoken'}
    before = copy.deepcopy(p)
    Plan.validate(p)
    assert p == before


@pytest.mark.parametrize('cache_env', [
    {'OPENAI_API_KEY': '/opt/fleet-cache/not-a-credential'},
    {'PYTHONPATH': '/opt/fleet-cache/modules'},
    {'TIKTOKEN_CACHE_DIR': '/home/walle/.hermes'},
    {'TIKTOKEN_CACHE_DIR': '/tmp/cache'},
    {'TIKTOKEN_CACHE_DIR': '../cache'},
    None,
])
def test_python_project_rejects_credential_import_and_host_cache_overrides(tmp_path, cache_env):
    p = python_plan(tmp_path)
    p['verification']['cache_env'] = cache_env
    with pytest.raises(Halt):
        Plan.validate(p)


def repository_runtime(tmp_path, cache_env=None):
    from hermes_platform.resolver import locate_command
    repo = tmp_path / 'repo'
    repo.mkdir()
    env = {'PATH': '/usr/bin:/bin', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
           'GIT_CONFIG_COUNT': '0', 'GIT_AUTHOR_NAME': 'Fixture', 'GIT_AUTHOR_EMAIL': 'fixture@example.invalid',
           'GIT_COMMITTER_NAME': 'Fixture', 'GIT_COMMITTER_EMAIL': 'fixture@example.invalid'}
    git = runtime_module.Git(locate_command('git').command[0], repo, env)
    git.call('init', '-b', 'fixture')
    (repo / 'tests').mkdir()
    originals = {'example.py': b'VALUE = 1\n', 'tests/test_example.py': b'from example import VALUE\ndef test_value(): assert VALUE == 1\n',
                 'pyproject.toml': b'[tool.pytest.ini_options]\npythonpath = ["."]\n'}
    for name, raw in originals.items():
        (repo / name).write_bytes(raw)
        (repo / name).chmod(0o644)
    git.call('add', '--', *sorted(originals))
    git.call('commit', '-m', 'Disposable project base')
    p = python_plan(tmp_path)
    if cache_env is not None:
        p['verification']['cache_env'] = cache_env
    p.update(workspace=str(repo), branch='fixture', base=git.call('rev-parse', 'HEAD').decode().strip())
    p['changes'] = [{'path': name, 'base_sha256': digest(originals[name])} for name in p['candidate_paths']]
    (repo / 'example.py').write_bytes(b'VALUE = 2\n')
    (repo / 'tests/test_example.py').write_bytes(b'from example import VALUE\ndef test_value(): assert VALUE == 2\n')
    Path(p['state_root']).mkdir(mode=0o700, parents=True)
    rt = runtime_module.Runtime.__new__(runtime_module.Runtime)
    rt.p, rt.git, rt.env, rt.docker = p, git, env, '/fixture/docker'
    rt.plan = SimpleNamespace(data=p, digest=digest(canonical(p)))
    rt.persist = lambda: None
    state = {'snapshot': git.capture(p), 'owned': []}
    return rt, state


def packet(junit, code=0):
    values = {'junit': junit, 'stdout': b'fixture pytest output\n', 'stderr': b''}
    return runtime_module.Result(code, json.dumps({k: base64.b64encode(v).decode() for k, v in values.items()}).encode(), b'')


def recording_docker(monkeypatch, rt, result):
    calls = []
    original_run = runtime_module.run
    def fake_run(argv, **kwargs):
        if argv[0] == rt.git.executable:
            assert argv[argv.index('-C') + 1] == str(rt.git.workspace)
            return original_run(argv, **kwargs)
        assert argv[0] == rt.docker, 'only the disposable Git repository and recording Docker are permitted'
        calls.append((argv, kwargs))
        if argv[1:3] == ['image', 'inspect']:
            return runtime_module.Result(0, (rt.p['verification']['image'] + '\n').encode(), b'')
        if argv[1] == 'run':
            return result
        if argv[1] == 'inspect':
            return runtime_module.Result(1, b'', b'fixture: absent')
        if argv[1:3] == ['container', 'ls']:
            return runtime_module.Result(0, b'', b'')
        raise AssertionError('unexpected external operation: ' + repr(argv))
    monkeypatch.setattr(runtime_module, 'run', fake_run)
    return calls


def test_python_project_adapter_streams_exact_source_into_owned_offline_container(tmp_path, monkeypatch):
    cls = adapter()
    cache_env = {'TIKTOKEN_CACHE_DIR': '/opt/fleet-cache/tiktoken'}
    rt, state = repository_runtime(tmp_path, cache_env=cache_env)
    before = copy.deepcopy(state['snapshot'])
    calls = recording_docker(monkeypatch, rt, packet(b'<testsuite><testcase classname="tests.test_example" name="test_value"/></testsuite>'))
    receipts = cls(rt).verify(state)
    assert len(receipts) == 1
    receipt = receipts[0]
    assert receipt['lane'] == 'python_project' and receipt['collected'] == 1 and receipt['returncode'] == 0
    assert receipt['manifest_hash'] == before['manifest_hash']
    assert receipt['test_files'] == rt.p['test_files']
    assert receipt['cache_env'] == cache_env
    invocations = [(argv, kwargs) for argv, kwargs in calls if argv[1] == 'run']
    assert len(invocations) == 1
    argv, kwargs = invocations[0]
    for flag in ['--network=none', '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges', '--pull=never']:
        assert flag in argv
    assert '--mount' not in argv and not any('type=bind' in arg for arg in argv)
    assert argv[argv.index('--entrypoint') + 1] == '/usr/bin/env'
    assert rt.p['verification']['image'] in argv
    assert '-i' in argv and '/usr/local/bin/python' in argv and '-I' in argv
    with tarfile.open(fileobj=io.BytesIO(kwargs['stdin'])) as bundle:
        config = json.load(bundle.extractfile('config.json'))
        base = bundle.extractfile('base.tar').read()
    assert config['test_files'] == rt.p['test_files']
    from plugins.fleet_lifecycle.project_python import pytest_argv
    assert config['test_argv'] == pytest_argv(rt.p['verification']['python'], rt.p['test_files'])
    assert config['cache_env'] == cache_env
    assert config['manifest'] == before['manifest']
    runtime_module.validate_archive(rt.git, rt.p['base'], base)
    assert state['owned'] == [] and rt.git.capture(rt.p) == before
    assert json.loads((Path(rt.p['state_root']) / ('action-' + receipt['action']) / 'receipt.json').read_text()) == receipt


@pytest.mark.parametrize('case', ['empty', 'skipped', 'failed', 'nonzero'])
def test_python_project_check_failure_cleans_owned_resource_without_success_receipt(tmp_path, monkeypatch, case):
    cls = adapter()
    rt, state = repository_runtime(tmp_path)
    xml = b'<testsuite><testcase name="test_value"/></testsuite>'
    code = 0
    if case == 'empty': xml = b'<testsuite/>'
    elif case == 'skipped': xml = b'<testsuite><testcase name="test_value"><skipped/></testcase></testsuite>'
    elif case == 'failed': xml = b'<testsuite><testcase name="test_value"><failure type="AssertionError"/></testcase></testsuite>'
    else: code = 1
    before = copy.deepcopy(state['snapshot'])
    recording_docker(monkeypatch, rt, packet(xml, code))
    with pytest.raises(Halt): cls(rt).verify(state)
    assert state['owned'] == [] and rt.git.capture(rt.p) == before
    assert not list(Path(rt.p['state_root']).glob('action-*/receipt.json'))
