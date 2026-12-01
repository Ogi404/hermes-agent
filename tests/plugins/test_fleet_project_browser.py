"""Real plan and ProjectExecVerifier callers; only child processes/browser are doubles."""
import copy
import json
from pathlib import Path

import pytest

from plugins.fleet_lifecycle import runtime as mod
from plugins.fleet_lifecycle.controller import Halt, Plan, canonical, digest
from tests.plugins.test_fleet_project_verification import project_plan, _runtime, WRAPPER_PASS_OUTPUT


def browser(data, tmp_path):
    assets = {}
    for name in ('runner', 'script', 'loader'):
        path = tmp_path / ('trusted-' + name)
        path.write_text('trusted fixture ' + name)
        assets[name] = str(path)
        assets[name + '_sha256'] = digest(path.read_bytes())
    spec = dict(kind='react_browser_tests', image='sha256:' + 'e' * 64,
                build_root=str(tmp_path / 'builds'), source_paths=['src/modules/risk.ts'], **assets)
    data['verification']['browser_tests'] = spec
    data['verification']['commands'] = ['npm run build']
    data['test_files'] = ['src/__tests__/risk.test.ts']
    data['resources'].update(memory_mb=5120, pids=256, scratch_mb=544)
    return spec


def test_browser_recipe_accepts_actual_project_test_scope_without_home_page(tmp_path):
    data = project_plan(tmp_path)
    browser(data, tmp_path)
    before = copy.deepcopy(data)
    Plan.validate(data)
    assert data == before
    assert 'src/app/page.tsx' not in data['candidate_paths']


@pytest.mark.parametrize('case', ['bad_kind', 'extra_command', 'missing_asset_pin', 'empty_source',
                                 'duplicate_source', 'outside_source', 'python_test', 'empty_tests',
                                 'low_memory', 'both_previews', 'null_browser', 'null_sources'])
def test_browser_recipe_rejects_unbounded_or_ambiguous_contract(tmp_path, case):
    data = project_plan(tmp_path)
    spec = browser(data, tmp_path)
    edits = {
        'bad_kind': lambda: spec.update(kind='shell'),
        'extra_command': lambda: spec.update(command='arbitrary'),
        'missing_asset_pin': lambda: spec.pop('loader_sha256'),
        'empty_source': lambda: spec.update(source_paths=[]),
        'duplicate_source': lambda: spec.update(source_paths=spec['source_paths'] * 2),
        'outside_source': lambda: spec.update(source_paths=['../secret']),
        'python_test': lambda: data.update(test_files=['tests/test_guard.py']),
        'empty_tests': lambda: data.update(test_files=[]),
        'low_memory': lambda: data['resources'].update(memory_mb=256),
        'null_browser': lambda: data['verification'].update(browser_tests=None),
        'null_sources': lambda: spec.update(source_paths=None),
        'both_previews': lambda: data['verification'].update(preview={}),
    }
    edits[case]()
    with pytest.raises(Halt): Plan.validate(data)


@pytest.mark.parametrize('case', ['valid', 'no_tests', 'wrong_source', 'bad_image', 'source_drift', 'runner_drift'])
def test_actual_project_verifier_preserves_build_then_consumes_browser_suite(tmp_path, monkeypatch, case):
    rt, data, calls = _runtime(tmp_path, monkeypatch)
    spec = browser(data, tmp_path)
    Plan.validate(data)
    seen = []
    # New adapter is left real. Only process boundary emits a disposable receipt.
    candidate = Path(data['workspace'])
    (candidate / 'src/modules').mkdir(parents=True)
    (candidate / 'src/__tests__').mkdir(parents=True)
    files = {'src/modules/risk.ts': b'export const value=1;',
             'src/__tests__/risk.test.ts': b'export function test_value() {}',
             'package.json': b'{}', 'package-lock.json': b'{}'}
    build = Path(spec['build_root']) / ('a' * 12)
    workspace = build / 'workspace'
    for name, raw in files.items():
        (candidate / name).parent.mkdir(parents=True, exist_ok=True)
        (candidate / name).write_bytes(raw)
        (workspace / name).parent.mkdir(parents=True, exist_ok=True)
        (workspace / name).write_bytes(raw)
    def fake_run(argv, **kwargs):
        seen.append(argv)
        if argv[0] == rt.docker:
            image = argv[-1]
            return mod.Result(0, (image + '\n').encode(), b'')
        if argv[0] == data['verification']['runner']:
            assert '--keep-run-dir' in argv
            return mod.Result(0, WRAPPER_PASS_OUTPUT + ('FLEET EXEC RUN: ' + 'a' * 12 + '\nRUN DIR PRESERVED: ' + str(build) + '\n').encode(), b'')
        output = Path(argv[argv.index('--evidence') + 1]); output.mkdir()
        request = json.loads(Path(argv[argv.index('--spec') + 1]).read_text())
        shot = b'\x89PNG\r\n\x1a\nfixture'
        (output / 'browser.png').write_bytes(shot)
        result = {'status': 'BROWSER_TESTS_VERIFIED', 'kind': spec['kind'], 'network': 'none',
                  'spec_sha256': digest(canonical(request)), 'sources': request['sources'],
                  'tests': [{'file': data['test_files'][0], 'name': 'test_value'}],
                  'screenshot': {'file': 'browser.png', 'sha256': digest(shot), 'bytes': len(shot)},
                  'owned_browser_container_removed': True}
        edits = {
            'valid': lambda: None,
            'no_tests': lambda: result.update(tests=[]),
            'wrong_source': lambda: result.update(sources={}),
            'bad_image': lambda: (output / 'browser.png').write_bytes(b'not-a-png'),
            'source_drift': lambda: (workspace / 'src/modules/risk.ts').write_bytes(b'drift'),
            'runner_drift': lambda: Path(spec['runner']).write_bytes(b'drift'),
        }
        edits[case]()
        (output / 'receipt.json').write_bytes(canonical(result))
        return mod.Result(0, b'{}', b'')
    monkeypatch.setattr(mod, 'run', fake_run)
    if case != 'valid':
        with pytest.raises(Halt):
            mod.ProjectExecVerifier(rt).verify({'snapshot': rt.git.snapshot, 'owned': []})
        assert not list(Path(data['state_root']).glob('action-*/receipt.json'))
        return
    receipts = mod.ProjectExecVerifier(rt).verify({'snapshot': rt.git.snapshot, 'owned': []})
    assert receipts[0]['browser_tests']['tests'] == [{'file': data['test_files'][0], 'name': 'test_value'}]
    assert rt.git.capture_calls == 2
    assert len(seen) == 4


def test_legacy_project_recipe_still_valid_without_browser_block(tmp_path):
    data = project_plan(tmp_path)
    before = canonical(data)
    Plan.validate(data)
    assert canonical(data) == before
