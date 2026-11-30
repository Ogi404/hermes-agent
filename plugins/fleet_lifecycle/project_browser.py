"""Deployment-pinned browser tests over source-bound disposable build output."""
from pathlib import Path
import os
import re
import sys

from plugins.fleet_lifecycle.controller import (
    Halt, canonical, deployment_asset, digest, fields, read_regular, relative, require,
    safe_path, sha, strict_json, token,
)


def validate_contract(plan, spec):
    require(isinstance(spec, dict), 'invalid_plan')
    fields({key: value for key, value in spec.items() if key != 'module_stubs'},
           'kind runner runner_sha256 script script_sha256 loader loader_sha256 image build_root source_paths')
    require(spec['kind'] == 'react_browser_tests', 'invalid_plan')
    for name in ('runner', 'script', 'loader', 'build_root'):
        deployment_asset(plan, spec[name])
    for name in ('runner', 'script', 'loader'):
        sha(spec[name + '_sha256'])
    token(spec['image'], r'sha256:[0-9a-f]{64}', 71)
    paths = spec['source_paths']
    require(isinstance(paths, list) and 1 <= len(paths) <= 256
            and paths == sorted(set(paths)), 'invalid_plan')
    for name in paths:
        relative(name)
        require(name.startswith(('src/', 'tests/')), 'invalid_plan')
    stubs = spec.get('module_stubs', {})
    require(isinstance(stubs, dict) and len(stubs) <= 16, 'invalid_plan')
    for name, target in stubs.items():
        token(name, r'(?:@[A-Za-z0-9_-]+/|@/)?[A-Za-z0-9_][A-Za-z0-9_./-]*', 160)
        require('..' not in name.split('/') and target in paths, 'invalid_plan')
    tests = plan.get('test_files')
    require(isinstance(tests, list) and 1 <= len(tests) <= 24, 'verification_tests_required')
    for name in tests:
        relative(name)
        require(re.fullmatch(r'[A-Za-z0-9_./-]+[.](?:test|spec)[.][jt]sx?', name) is not None,
                'invalid_plan')
    resource = plan.get('resources', {})
    require(resource.get('memory_mb', 0) >= 5120 and resource.get('pids', 0) >= 256
            and resource.get('scratch_mb', 0) >= 544, 'invalid_plan')


def preflight(runtime, spec):
    for name in ('runner', 'script', 'loader'):
        raw = read_regular(Path(spec[name]), 1024 * 1024, owner_uid=os.getuid(), forbidden_mode=0o002)
        require(digest(raw) == spec[name + '_sha256'], 'browser_identity_changed')


def source_map(runtime, spec, workspace):
    paths = sorted(set(spec['source_paths'] + runtime.p['candidate_paths']
                       + runtime.p['test_files'] + runtime.p['verification']['manifest_files']))
    require(len(paths) <= 320, 'browser_source_limit')
    result = {}
    total = 0
    for name in paths:
        relative(name)
        current = read_regular(Path(runtime.p['workspace']) / name, 2 * 1024 * 1024)
        built = read_regular(workspace / name, 2 * 1024 * 1024)
        require(current == built, 'browser_source_mismatch')
        total += len(current)
        require(total <= 16 * 1024 * 1024, 'browser_source_limit')
        result[name] = digest(current)
    return result


def validate_receipt(receipt, request, output):
    require(isinstance(receipt, dict) and set(receipt) == {
        'status', 'kind', 'network', 'spec_sha256', 'sources', 'tests', 'screenshot',
        'owned_browser_container_removed'}, 'browser_receipt_invalid')
    require(receipt['status'] == 'BROWSER_TESTS_VERIFIED' and receipt['network'] == 'none'
            and receipt['kind'] == request['kind'] and receipt['spec_sha256'] == digest(canonical(request))
            and receipt['sources'] == request['sources']
            and receipt['owned_browser_container_removed'] is True, 'browser_receipt_invalid')
    tests = receipt['tests']
    require(isinstance(tests, list) and 1 <= len(tests) <= 256, 'browser_tests_missing')
    observed = set()
    for row in tests:
        fields(row, 'file name')
        require(row['file'] in request['test_files'], 'browser_test_scope_invalid')
        token(row['name'], r'test_[A-Za-z0-9_]{1,100}', 105)
        pair = (row['file'], row['name'])
        require(pair not in observed, 'browser_duplicate_test')
        observed.add(pair)
    require({row['file'] for row in tests} == set(request['test_files']), 'browser_tests_missing')
    shot = receipt['screenshot']
    fields(shot, 'file sha256 bytes')
    require(shot['file'] == 'browser.png' and type(shot['bytes']) is int, 'browser_image_invalid')
    raw = read_regular(output / 'browser.png', 2 * 1024 * 1024)
    require(raw.startswith(b'\x89PNG\r\n\x1a\n') and len(raw) == shot['bytes']
            and digest(raw) == shot['sha256'], 'browser_image_invalid')


def consume(runtime, spec, evidence, build_stdout, run, *, seconds):
    try:
        return _consume(runtime, spec, evidence, build_stdout, run, seconds=seconds)
    except OSError:
        raise Halt('browser_artifact_unavailable') from None


def _consume(runtime, spec, evidence, build_stdout, run, *, seconds):
    matches = re.findall(rb'^FLEET EXEC RUN: ([0-9a-f]{12})$', build_stdout, re.MULTILINE)
    preserved = re.findall(rb'^RUN DIR PRESERVED: (.+)$', build_stdout, re.MULTILINE)
    require(len(matches) == len(preserved) == 1, 'browser_build_identity_invalid')
    run_dir = Path(spec['build_root']) / matches[0].decode('ascii')
    require(preserved[0] == str(run_dir).encode(), 'browser_build_identity_invalid')
    workspace = safe_path(run_dir / 'workspace', directory=True)
    require(workspace.stat().st_uid == os.getuid(), 'browser_build_identity_invalid')
    before = source_map(runtime, spec, workspace)
    request = {**spec, 'sources': before, 'test_files': runtime.p['test_files']}
    spec_path = evidence / 'browser-spec.json'
    spec_path.write_bytes(canonical(request))
    output = evidence / 'browser-tests'
    require(seconds > 40, 'browser_time_budget_exhausted')
    preflight(runtime, spec)
    result = run([sys.executable, '-I', spec['runner'], '--workspace', str(workspace),
                  '--evidence', str(output), '--spec', str(spec_path), '--docker', runtime.docker,
                  '--seconds', str(min(240, seconds - 40))],
                 cwd='/', env=runtime.env, seconds=seconds)
    (evidence / 'browser-stdout.log').write_bytes(result.stdout)
    (evidence / 'browser-stderr.log').write_bytes(result.stderr)
    require(result.returncode == 0, 'browser_tests_failed')
    receipt = strict_json(read_regular(output / 'receipt.json', 1024 * 1024))
    validate_receipt(receipt, request, output)
    require(source_map(runtime, spec, workspace) == before, 'browser_source_mismatch')
    preflight(runtime, spec)
    return {**receipt, 'evidence_directory': str(output), 'receipt_sha256': digest(canonical(receipt))}
