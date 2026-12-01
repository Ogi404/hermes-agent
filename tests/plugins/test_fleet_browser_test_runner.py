"""Bounded browser runner protocol; no Docker/browser or live paths in fixtures."""
import importlib.util
import json
from pathlib import Path

import pytest


def module():
    assert importlib.util.find_spec('plugins.fleet_lifecycle.browser_tests') is not None, 'browser test runner missing'
    from plugins.fleet_lifecycle import browser_tests
    return browser_tests


def test_browser_container_receives_no_credentials_and_only_pinned_readonly_inputs(tmp_path):
    runner = module()
    config = tmp_path / 'browser-spec.json'
    config.write_text('{}')
    command = runner.browser_command('/fixture/docker', tmp_path / 'workspace',
                                     tmp_path / 'script.mjs', tmp_path / 'loader.cjs',
                                     config, 'sha256:' + 'e' * 64, 'owned-name', 'proof')
    for flag in ['--network=none', '--read-only', '--pull=never', '--cap-drop=ALL',
                 '--security-opt=no-new-privileges', '--memory=5120m', '--pids-limit=256']:
        assert flag in command
    mounts = [command[i + 1] for i, item in enumerate(command) if item == '--mount']
    assert len(mounts) == 4 and all(item.endswith(',readonly') for item in mounts)
    assert '-e' in command and command[command.index('-e') + 1] == 'HOME=/tmp'
    assert not any('.hermes/profiles' in item or 'docker.sock' in item for item in command)


def packet():
    return {'tests': [{'file': 'src/widget.test.tsx', 'name': 'test_keyboard'}],
            'sources': {'src/widget.tsx': 'a' * 64, 'src/widget.test.tsx': 'b' * 64},
            'browserErrors': [], 'screenshotBase64': 'iVBORw0KGgpmaXh0dXJl'}


def test_packet_validator_binds_every_executed_test_and_source():
    runner = module()
    data = packet()
    request = {'test_files': ['src/widget.test.tsx'], 'sources': data['sources']}
    assert runner.validate_packet(data, request) == b'\x89PNG\r\n\x1a\nfixture'


@pytest.mark.parametrize('case', ['no_tests', 'wrong_file', 'duplicate', 'wrong_source', 'browser_error', 'bad_image'])
def test_browser_packet_cannot_claim_success_for_missing_checks_or_drift(case):
    runner = module()
    data = packet()
    request = {'test_files': ['src/widget.test.tsx'], 'sources': dict(data['sources'])}
    edits = {
        'no_tests': lambda: data.update(tests=[]),
        'wrong_file': lambda: data['tests'][0].update(file='unselected.test.tsx'),
        'duplicate': lambda: data.update(tests=data['tests'] * 2),
        'wrong_source': lambda: data['sources'].update({'src/widget.tsx': 'c' * 64}),
        'browser_error': lambda: data.update(browserErrors=['uncaught exception']),
        'bad_image': lambda: data.update(screenshotBase64='bm90LWEtcG5n'),
    }
    edits[case]()
    with pytest.raises(runner.PreviewError): runner.validate_packet(data, request)
