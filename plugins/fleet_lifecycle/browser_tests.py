#!/usr/bin/env python3
"""Contained project-owned React browser tests; never authenticates to an app."""
from pathlib import Path
import argparse
import base64
import hashlib
import json
import os
import re
import signal
import sys
import uuid

# Executable runner resolves trusted sibling helpers, never product modules.
ROOT = str(Path(__file__).resolve().parents[2])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from plugins.fleet_lifecycle.navigation_preview import PreviewError, capture_browser, regular, require
from plugins.fleet_lifecycle.controller import canonical


def browser_command(docker, workspace, script, loader, config, image, name, proof):
    argv = [docker, 'run', '--rm', '--pull=never', '--network=none', '--read-only',
            '--name=' + name, '--label=fleet.preview=' + proof,
            '--user=' + str(os.getuid()) + ':' + str(os.getgid()), '--cap-drop=ALL',
            '--security-opt=no-new-privileges', '--cpus=1', '--memory=5120m',
            '--memory-swap=5120m', '--pids-limit=256', '--tmpfs', '/tmp:rw,nosuid,nodev,size=512m',
            '-e', 'HOME=/tmp']
    for source, target in [(workspace, '/workspace'), (script, '/browser/capture.mjs'),
                           (loader, '/browser/loader.cjs'), (config, '/browser/spec.json')]:
        argv += ['--mount', 'type=bind,src=' + str(source) + ',dst=' + target + ',readonly']
    return argv + [image, 'node', '/browser/capture.mjs']


def validate_packet(packet, request):
    require(isinstance(packet, dict) and set(packet) == {'tests', 'sources', 'browserErrors', 'screenshotBase64'},
            'browser_packet_invalid')
    require(packet['sources'] == request['sources'] and packet['browserErrors'] == [], 'browser_source_or_runtime_error')
    tests = packet['tests']
    require(isinstance(tests, list) and 1 <= len(tests) <= 256, 'browser_tests_missing')
    pairs = set()
    for row in tests:
        require(isinstance(row, dict) and set(row) == {'file', 'name'}
                and row['file'] in request['test_files'] and isinstance(row['name'], str)
                and re.fullmatch(r'test_[A-Za-z0-9_]{1,100}', row['name']) is not None,
                'browser_test_scope_invalid')
        pair = (row['file'], row['name'])
        require(pair not in pairs, 'browser_duplicate_test')
        pairs.add(pair)
    require({row['file'] for row in tests} == set(request['test_files']), 'browser_tests_missing')
    require(isinstance(packet['screenshotBase64'], str) and len(packet['screenshotBase64']) <= 3 * 1024 * 1024,
            'browser_image_invalid')
    try:
        image = base64.b64decode(packet['screenshotBase64'], validate=True)
    except ValueError:
        raise PreviewError('browser_image_invalid') from None
    require(image.startswith(b'\x89PNG\r\n\x1a\n') and len(image) <= 2 * 1024 * 1024, 'browser_image_invalid')
    return image


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    for name in ('workspace', 'evidence', 'spec', 'docker'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--seconds', type=int, default=240)
    args = parser.parse_args()
    require(os.getuid() != 0 and 1 <= args.seconds <= 240, 'browser_execution_invalid')
    from plugins.fleet_lifecycle.controller import strict_json, Halt
    from plugins.fleet_lifecycle.project_browser import validate_contract
    spec_raw = regular(Path(args.spec), 128 * 1024)
    spec = strict_json(spec_raw)
    require(isinstance(spec, dict) and set(spec) - {'module_stubs'} == {
        'kind', 'runner', 'runner_sha256', 'script', 'script_sha256', 'loader', 'loader_sha256',
        'image', 'build_root', 'source_paths', 'sources', 'test_files'}, 'browser_spec_invalid')
    basic = {key: value for key, value in spec.items() if key not in {'sources', 'test_files'}}
    try:
        validate_contract({'test_files': spec['test_files'],
                           'resources': {'memory_mb': 5120, 'pids': 256, 'scratch_mb': 544}}, basic)
    except Halt:
        raise PreviewError('browser_spec_invalid') from None
    for name in ('runner', 'script', 'loader'):
        require(hashlib.sha256(regular(Path(spec[name]), 1024 * 1024)).hexdigest() == spec[name + '_sha256'],
                'browser_identity_changed')
    require(Path(spec['runner']).resolve() == Path(__file__).resolve(), 'browser_identity_changed')
    workspace, output = Path(args.workspace), Path(args.evidence)
    require(workspace.is_absolute() and workspace.resolve() == workspace and workspace.is_dir(), 'browser_workspace_invalid')
    require(isinstance(spec['sources'], dict) and 1 <= len(spec['sources']) <= 320, 'browser_source_limit')
    from plugins.fleet_lifecycle.controller import relative, sha
    for name, expected in spec['sources'].items():
        relative(name); sha(expected)
        require(hashlib.sha256(regular(workspace / name, 2 * 1024 * 1024)).hexdigest() == expected, 'browser_source_mismatch')
    require(set(spec['test_files']) <= set(spec['sources']), 'browser_tests_missing')
    output.mkdir(mode=0o700)
    require(output.resolve() == output, 'browser_output_invalid')
    proof = hashlib.sha256(spec_raw).hexdigest()
    name = 'fleet-browser-tests-' + uuid.uuid4().hex
    raw = capture_browser(browser_command(args.docker, workspace, Path(spec['script']), Path(spec['loader']),
                                          Path(args.spec), spec['image'], name, proof),
                          args.docker, name, proof, output, seconds=args.seconds)
    packet = strict_json(raw)
    image = validate_packet(packet, spec)
    for name, expected in spec['sources'].items():
        require(hashlib.sha256(regular(workspace / name, 2 * 1024 * 1024)).hexdigest() == expected, 'browser_source_mismatch')
    for asset in ('runner', 'script', 'loader'):
        require(hashlib.sha256(regular(Path(spec[asset]), 1024 * 1024)).hexdigest() == spec[asset + '_sha256'],
                'browser_identity_changed')
    with (output / 'browser.png').open('xb') as stream:
        stream.write(image)
    receipt = {'status': 'BROWSER_TESTS_VERIFIED', 'kind': spec['kind'], 'network': 'none',
               'spec_sha256': hashlib.sha256(canonical(spec)).hexdigest(), 'sources': spec['sources'],
               'tests': packet['tests'], 'screenshot': {'file': 'browser.png', 'bytes': len(image),
               'sha256': hashlib.sha256(image).hexdigest()}, 'owned_browser_container_removed': True}
    with (output / 'receipt.json').open('x') as stream:
        json.dump(receipt, stream, sort_keys=True)
        stream.flush(); os.fsync(stream.fileno())
    print(json.dumps({'status': receipt['status'], 'tests': len(receipt['tests'])}))
    return 0


if __name__ == '__main__':
    def interrupted(_signum, _frame):
        raise PreviewError('browser_interrupted')
    signal.signal(signal.SIGTERM, interrupted)
    from plugins.fleet_lifecycle.controller import Halt
    try:
        raise SystemExit(main())
    except (PreviewError, Halt, OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({'status': 'BROWSER_TESTS_NOT_VERIFIED', 'error_type': type(exc).__name__,
                          'reason': str(exc)[:180]}))
        raise SystemExit(1)
