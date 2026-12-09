"""Typed review verdict reaches the native generation boundary; no inference."""
import json
from types import ModuleType

from plugins.fleet_lifecycle import reviewer
from plugins.fleet_lifecycle.controller import canonical, strict_json


BINDING = {'phase': 'execution_scope_review', 'base': 'a' * 40,
           'head': 'a' * 40, 'diff_hash': 'b' * 64, 'manifest_hash': 'c' * 64}
SOURCE = '''
import json
_MODEL = "claude-sonnet-5"
_COMMAND = "/fixture/native"
_BASE_URL = "cli://fleet-claude-code"
_MAX_REQUEST = 1024 * 1024
_MAX_SECONDS = 900.0
_SYSTEM = "Read-only source review; no native tools."
_SCHEMA = {"type":"object","properties":{"content":{"type":"string"},"tool_calls":{"type":"array"}},"required":["content","tool_calls"],"additionalProperties":False}
def _parse(text):
    from plugins.fleet_lifecycle.controller import strict_json
    return strict_json(text)
def _dump(value): return json.dumps(value, separators=(",",":"))
class FleetClaudeCLIClient:
    @staticmethod
    def _tool_policy(tools, choice):
        assert tools == [] and choice is None
        return set(), False, "No tools; tool_calls must be empty."
    @staticmethod
    def _prompt(messages, section):
        return _dump({"messages":messages,"tool_policy":section}).encode()
    @staticmethod
    def _validate_result(text, model, allowed, required):
        result = _parse(text)
        assert result["type"] == "result" and result["model"] == model
        assert result["completed"] is True and result["denials"] == []
        structured = result["structured_output"]
        assert set(structured) == {"content","tool_calls"}
        assert isinstance(structured["content"], str) and structured["tool_calls"] == []
        return structured["content"], [], result["usage"]
    def _create_chat_completion(self):
        # Recording generation boundary; NOT a live CLI/model.
        return _SCHEMA, _SYSTEM
'''


def provider():
    module = ModuleType('fixture_native_verdict')
    exec(SOURCE, module.__dict__)
    return module


def prepare(module):
    return reviewer.prepare_native_request(
        module, [{'role': 'system', 'content': 'Return the bound verdict.'}],
        model=module._MODEL, command=module._COMMAND, timeout=60, binding=BINDING,
    )


def native_result(verdict):
    return {'type': 'result', 'model': 'claude-sonnet-5', 'completed': True,
            'denials': [], 'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
            'structured_output': {'content': verdict, 'tool_calls': []}}


def test_review_request_generates_a_bound_object_not_unconstrained_content_text():
    module = provider()
    prepare(module)
    schema, system = module.FleetClaudeCLIClient()._create_chat_completion()
    verdict_schema = schema['properties']['content']
    assert verdict_schema['type'] == 'object', 'native schema still permits prose after JSON'
    assert verdict_schema['additionalProperties'] is False
    assert set(verdict_schema['required']) == {*BINDING, 'verdict', 'findings'}
    for key, value in BINDING.items():
        assert verdict_schema['properties'][key] == {'const': value}
    content, calls, usage = module.FleetClaudeCLIClient._validate_result(
        json.dumps(native_result({**BINDING, 'verdict': 'APPROVE', 'findings': []})),
        module._MODEL, set(), False,
    )
    assert strict_json(content) == {**BINDING, 'verdict': 'APPROVE', 'findings': []}
    assert calls == [] and usage['total_tokens'] == 3
    assert 'Read-only' in system
