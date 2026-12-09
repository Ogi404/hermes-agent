"""Schema-bound verdict generation for one isolated, hash-verified native facade."""
from __future__ import annotations

import copy
import re

from plugins.fleet_lifecycle.controller import canonical, fields, require


_PHASES = frozenset({'held_scope_review', 'admission_scope_review', 'execution_scope_review',
                     'precommit_review', 'exact_review'})


def verdict_schema(binding):
    """Bind the actual verdict object, not a free-form JSON-in-text promise."""
    fields(binding, 'phase base head diff_hash manifest_hash')
    require(isinstance(binding['phase'], str) and binding['phase'] in _PHASES, 'review_failed')
    for key, width in [('base', 40), ('head', 40), ('diff_hash', 64), ('manifest_hash', 64)]:
        require(isinstance(binding[key], str)
                and re.fullmatch('[0-9a-f]{' + str(width) + '}', binding[key]) is not None,
                'review_failed')
    properties = {key: {'const': value} for key, value in binding.items()}
    properties.update(verdict={'enum': ['APPROVE', 'CHANGESREQUESTED']},
                      findings={'type': 'array', 'maxItems': 20,
                                'items': {'type': 'string', 'minLength': 1, 'maxLength': 1000}})
    return {'type': 'object', 'properties': properties, 'required': list(properties),
            'additionalProperties': False}


def install_verdict_schema(module, binding):
    """Adapt typed output without editing a profile plugin or relaxing its checks.

    The caller owns a freshly exec-loaded module from verified client bytes. Its
    private ABI is already hash-pinned by prepare_native_request. Keep the native
    result validator and strict verdict validator authoritative; only serialize a
    fully bound object into the facade's existing content-string return type.
    Raw native output is retained upstream, before this adapter sees it.
    """
    schema = verdict_schema(binding)
    binding = copy.deepcopy(binding)
    client = module.FleetClaudeCLIClient
    original = client._validate_result
    require(client._create_chat_completion.__globals__ is module.__dict__
            and original.__globals__ is module.__dict__, 'review_failed')
    current = module._SCHEMA
    require(isinstance(current, dict) and isinstance(current.get('properties'), dict)
            and current['properties'].get('content') == {'type': 'string'}
            and isinstance(module._SYSTEM, str), 'review_failed')

    def typed_result(text, model, allowed, required):
        from plugins.fleet_lifecycle.reviewer import validate_verdict

        require(allowed == set() and required is False, 'review_failed')
        result = module._parse(text)
        require(isinstance(result, dict), 'review_failed')
        structured = result.get('structured_output')
        fields(structured, 'content tool_calls')
        require(isinstance(structured['content'], dict)
                and isinstance(structured['tool_calls'], list)
                and not structured['tool_calls'], 'review_failed')
        verdict = validate_verdict(structured['content'], binding)
        result['structured_output'] = {'content': canonical(verdict).decode(), 'tool_calls': []}
        # Native exit/model/turn/usage/auth/tool validation remains unchanged.
        return original(module._dump(result), model, allowed, required)

    module._SCHEMA = {'type': 'object', 'properties': {
        'content': schema, 'tool_calls': {'type': 'array', 'maxItems': 0}},
        'required': ['content', 'tool_calls'], 'additionalProperties': False}
    module._SYSTEM += (' For this controller review, content MUST be the schema-bound verdict OBJECT, '
                       'not a string containing JSON. tool_calls MUST be empty. '
                       'Return no review notes, commentary, Markdown or additional fields.')
    client._validate_result = staticmethod(typed_result)
