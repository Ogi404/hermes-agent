"""Reject malformed native verdicts; exercise the actual embedded helper wiring."""
import copy
import io
import json
import os
from types import SimpleNamespace

import pytest

from plugins.fleet_lifecycle import reviewer
from plugins.fleet_lifecycle.controller import Halt, canonical, digest, strict_json
from tests.plugins.test_fleet_review_verdict_schema import (
    BINDING, SOURCE, native_result, prepare, provider,
)


def decode(module, value):
    return module.FleetClaudeCLIClient._validate_result(
        json.dumps(native_result(value)), module._MODEL, set(), False,
    )


@pytest.mark.parametrize('content', [
    json.dumps({**BINDING, 'verdict': 'APPROVE', 'findings': []}),
    json.dumps({**BINDING, 'verdict': 'APPROVE', 'findings': []}) + '\n\nReview notes: no changes.',
    {**BINDING, 'head': 'd' * 40, 'verdict': 'APPROVE', 'findings': []},
    {**BINDING, 'verdict': 'APPROVE', 'findings': ['unresolved defect']},
    {**BINDING, 'verdict': 'CHANGESREQUESTED', 'findings': []},
    {**BINDING, 'verdict': 'APPROVE', 'findings': [], 'notes': 'extra prose'},
    {**BINDING, 'verdict': 'CHANGESREQUESTED', 'findings': [' ']},
])
def test_native_malformed_or_unbound_verdict_is_not_salvaged(content):
    module = provider()
    prepare(module)
    with pytest.raises(Halt):
        decode(module, content)


def test_native_structured_rejection_is_preserved():
    module = provider()
    prepare(module)
    value = {**BINDING, 'verdict': 'CHANGESREQUESTED', 'findings': ['Concrete fixture defect']}
    content, calls, _usage = decode(module, value)
    assert strict_json(content) == value and calls == []


@pytest.mark.parametrize('field,value', [('model', 'wrong'), ('completed', False), ('denials', ['tool'])])
def test_original_native_validator_still_rejects_bad_outer_result(field, value):
    module = provider()
    prepare(module)
    result = native_result({**BINDING, 'verdict': 'APPROVE', 'findings': []})
    result[field] = value
    with pytest.raises(AssertionError):
        module.FleetClaudeCLIClient._validate_result(json.dumps(result), module._MODEL, set(), False)


def test_tools_duplicate_keys_and_reconfiguration_are_rejected():
    module = provider()
    prepare(module)
    result = native_result({**BINDING, 'verdict': 'APPROVE', 'findings': []})
    result['structured_output']['tool_calls'] = [{'function': {'name': 'forbidden'}}]
    with pytest.raises(Halt):
        module.FleetClaudeCLIClient._validate_result(json.dumps(result), module._MODEL, set(), False)
    raw = json.dumps(native_result({**BINDING, 'verdict': 'APPROVE', 'findings': []}))
    raw = raw.replace('"verdict": "APPROVE"', '"verdict": "APPROVE", "verdict": "APPROVE"')
    with pytest.raises(Halt):
        module.FleetClaudeCLIClient._validate_result(raw, module._MODEL, set(), False)
    with pytest.raises(Halt):
        prepare(module)


def test_schema_binding_is_frozen_and_other_loaded_modules_are_unchanged():
    module, other = provider(), provider()
    binding = dict(BINDING)
    reviewer.prepare_native_request(module, [{'role': 'user', 'content': 'fixture'}],
                                    model=module._MODEL, command=module._COMMAND,
                                    timeout=60, binding=binding)
    binding['head'] = 'e' * 40
    content, _calls, _usage = decode(module, {**BINDING, 'verdict': 'APPROVE', 'findings': []})
    assert strict_json(content)['head'] == BINDING['head']
    assert other._SCHEMA['properties']['content'] == {'type': 'string'}
    assert other._SYSTEM == 'Read-only source review; no native tools.'


@pytest.mark.parametrize('phase', [[], None, 'unknown_phase'])
def test_invalid_binding_rejects_before_native_schema_mutation(phase):
    module = provider()
    before = copy.deepcopy(module._SCHEMA)
    with pytest.raises(Halt):
        reviewer.prepare_native_request(module, [{'role': 'user', 'content': 'fixture'}],
                                        model=module._MODEL, command=module._COMMAND,
                                        timeout=60, binding={**BINDING, 'phase': phase})
    assert module._SCHEMA == before


def test_embedded_helper_uses_typed_generation_and_retains_strict_final_verdict(tmp_path, monkeypatch, capsys):
    """Policy/auth/capture transport are doubles; actual helper/request/decoder run."""
    import pwd
    import signal
    import sys

    home = tmp_path / 'reviewer'
    home.mkdir(mode=0o700)
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setattr(pwd, 'getpwuid', lambda _uid: SimpleNamespace(pw_dir=os.environ['HOME']))
    monkeypatch.setattr(signal, 'signal', lambda *_args: None)
    monkeypatch.setattr(reviewer, 'profile_policy', lambda _plan: None)
    monkeypatch.setattr(reviewer, 'install_native_capture', lambda *_args: None)
    extension = '''
from types import SimpleNamespace
_BOUND = BOUND_LITERAL
_USAGE = {"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}
def _initialize(self, **kwargs):
    self._configuration_error = None
    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create_chat_completion))
def _create(self, **request):
    assert _SCHEMA["properties"]["content"]["type"] == "object", "generation is not schema bound"
    assert request["tools"] == []
    value = {**_BOUND,"verdict":"APPROVE","findings":[]}
    native = {"type":"result","model":_MODEL,"completed":True,"denials":[],"usage":_USAGE,
              "structured_output":{"content":value,"tool_calls":[]}}
    content, calls, usage = self._validate_result(_dump(native), _MODEL, set(), False)
    return SimpleNamespace(model=_MODEL, usage=SimpleNamespace(**usage),
        choices=[SimpleNamespace(message=SimpleNamespace(content=content,tool_calls=calls))])
FleetClaudeCLIClient.__init__ = _initialize
FleetClaudeCLIClient._create_chat_completion = _create
FleetClaudeCLIClient.close = lambda self: None
'''.replace('BOUND_LITERAL', repr(BINDING))
    client_path = home / 'client.py'
    client_raw = (SOURCE + extension).encode()
    client_path.write_bytes(client_raw)
    native = {'client': str(client_path), 'client_sha256': digest(client_raw),
              'binary': str(home / 'binary'), 'binary_entry': str(home / 'binary'),
              'launcher': str(home / 'launcher'), 'launcher_entry': str(home / 'launcher'),
              'model': 'claude-sonnet-5'}
    for key in ['binary', 'launcher']:
        path = home / key
        path.write_bytes(b'fixture-not-executable')
        native[key + '_sha256'] = digest(path.read_bytes())
    # The fake facade's command is a private ABI constant; no command is executed.
    client_raw = client_raw.replace(b'/fixture/native', str(home / 'binary').encode())
    client_path.write_bytes(client_raw)
    native['client_sha256'] = digest(client_raw)
    packet = {'plan': {'profiles': {'reviewer': {'home': str(home)}},
                       'workspace': str(tmp_path / 'absent-workspace'),
                       'native': native, 'resources': {'seconds': 60}},
              'envelope': {'review_kind': 'scope', 'binding': BINDING}}
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(canonical(packet))))
    exec(compile(reviewer._HELPER, '<review-helper-fixture>', 'exec'), {})
    result = strict_json(capsys.readouterr().out)
    assert result['verdict'] == {**BINDING, 'verdict': 'APPROVE', 'findings': []}
    assert result['usage']['total_tokens'] == 3
