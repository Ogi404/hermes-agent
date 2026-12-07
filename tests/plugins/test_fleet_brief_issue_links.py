"""Issue-link readback behavior through the constrained capture consumer; no services."""
import copy
import json
from pathlib import Path

import pytest

from plugins.fleet_lifecycle import brief
from plugins.fleet_lifecycle.brief_description import verify_description
from plugins.fleet_lifecycle.controller import Halt
from tests.plugins.test_fleet_held_brief import inputs as inputs


def linked_inputs(data):
    policy, message, calls, read_message, linear, created = data
    message['text'] = 'Scoped test task.\nKeep APP-7 unchanged.\nNo deployment.'
    reference = {'id': 'APP-7', 'uuid': '44444444-4444-4444-8444-444444444444',
                 'url': 'https://linear.app/fixture/issue/APP-7/previous-task'}
    element = ('<issue id="' + reference['uuid'] + '" label="APP-7" href="'
               + reference['url'] + '" />')

    def call(name, args):
        if name == 'get_issue' and args['id'] == 'APP-7':
            calls.append((name, copy.deepcopy(args)))
            return copy.deepcopy(reference)
        result = linear(name, args)
        if name == 'save_issue':
            created['description'] = result['description'].replace('APP-7', element)
            result = copy.deepcopy(created)
        return result

    return policy, message, calls, read_message, call, created, reference


def test_verified_link_readback_preserves_source_and_creates_one_held_issue(inputs):
    policy, message, calls, read_message, call, created, _reference = linked_inputs(inputs)
    original = message['text']
    result = brief.capture_brief(policy, 'fixture-app', message['ts'], read_message, call)
    assert result['stage'] == 'source_captured_held'
    assert result['execution_authorized'] is False
    assert [(name, args.get('id')) for name, args in calls] == [
        ('save_issue', None), ('get_issue', 'ENS-100'), ('get_issue', 'APP-7')]
    directory = next(Path(policy['state_root']).iterdir())
    intent_raw = (directory / 'intent.json').read_bytes()
    intent = json.loads(intent_raw)
    assert intent['payload']['description'].startswith(original + '\n\n<!-- fleet-brief-source:')
    assert message['text'] == original
    assert '<issue ' in created['description']
    assert brief.capture_brief(policy, 'fixture-app', message['ts'], read_message, call) == result
    assert (directory / 'intent.json').read_bytes() == intent_raw
    assert [name for name, _ in calls].count('save_issue') == 1


def description_case(text='Scoped test task.\nKeep APP-7 unchanged.'):
    reference = {'id': 'APP-7', 'uuid': '44444444-4444-4444-8444-444444444444',
                 'url': 'https://linear.app/fixture/issue/APP-7/previous-task'}
    element = ('<issue id="' + reference['uuid'] + '" label="APP-7" href="'
               + reference['url'] + '" />')
    expected = text + '\n\n<!-- fleet-brief-source:' + 'a' * 64 + ' -->'
    actual = expected.replace('APP-7', element)
    calls = []

    def read(name, args):
        calls.append((name, copy.deepcopy(args)))
        return copy.deepcopy(reference)

    return expected, actual, reference, calls, read


@pytest.mark.parametrize('case', ['text', 'space', 'newline', 'marker', 'suffix', 'attribute',
                                 'label', 'uuid_syntax', 'http', 'unclosed'])
def test_other_description_changes_reject_before_reference_reads(case):
    expected, actual, reference, calls, read = description_case()
    replacements = {
        'text': ('unchanged', 'changed'),
        'space': ('Keep ', 'Keep  '),
        'newline': ('\nKeep', '\n\nKeep'),
        'marker': ('a' * 64, 'b' * 64),
        'suffix': (' -->', ' -->\nextra'),
        'attribute': (' />', ' extra="scope" />'),
        'label': ('label="APP-7"', 'label="APP-8"'),
        'uuid_syntax': (reference['uuid'], 'not-a-uuid'),
        'http': ('https://', 'http://'),
        'unclosed': (' />', '>'),
    }
    actual = actual.replace(*replacements[case])
    with pytest.raises(Halt, match='brief_readback_invalid'):
        verify_description(actual, expected, read)
    assert calls == []


@pytest.mark.parametrize('field,value', [('id', 'APP-8'),
                                       ('uuid', '55555555-5555-4555-8555-555555555555'),
                                       ('url', 'https://linear.app/other/issue/APP-7/other-task')])
def test_rendered_reference_must_match_independently_read_identity(field, value):
    expected, actual, reference, calls, read = description_case()
    reference[field] = value
    with pytest.raises(Halt, match='brief_readback_invalid'):
        verify_description(actual, expected, read)
    assert calls == [('get_issue', {'id': 'APP-7', 'fields': ['id', 'uuid', 'url']})]


def test_reference_read_failure_rejects_without_private_error_disclosure():
    expected, actual, _reference, _calls, _read = description_case()

    def fail(name, args):
        raise RuntimeError('private-provider-details')

    with pytest.raises(Halt, match='brief_readback_invalid') as error:
        verify_description(actual, expected, fail)
    assert 'private-provider-details' not in str(error.value)


@pytest.mark.parametrize('value', [None, [], {}, {'id': 'APP-7'}])
def test_malformed_reference_response_rejects(value):
    expected, actual, _reference, _calls, _read = description_case()
    with pytest.raises(Halt, match='brief_readback_invalid'):
        verify_description(actual, expected, lambda name, args: value)


@pytest.mark.parametrize('literal', ['xAPP-7', 'APP-77', 'APP-7_tail', 'APP-7APP-7'])
def test_issue_labels_cannot_replace_partial_identifiers(literal):
    expected, actual, _reference, calls, read = description_case('Scoped task.\nKeep ' + literal)
    with pytest.raises(Halt, match='brief_readback_invalid'):
        verify_description(actual, expected, read)
    assert calls == []


def test_duplicate_reference_is_read_once_and_conflicting_identity_is_rejected():
    expected, actual, reference, calls, read = description_case('Scoped task.\nKeep APP-7 and APP-7.')
    verify_description(actual, expected, read)
    assert len(calls) == 1
    conflict = actual.replace(reference['uuid'], '55555555-5555-4555-8555-555555555555', 1)
    calls.clear()
    with pytest.raises(Halt, match='brief_readback_invalid'):
        verify_description(conflict, expected, read)
    assert calls == []


def test_unique_reference_budget_rejects_before_any_remote_read():
    labels = ['APP-' + str(n) for n in range(1, 34)]
    expected = 'Keep ' + ' '.join(labels)
    actual = 'Keep ' + ' '.join(
        '<issue id="44444444-4444-4444-8444-444444444444" label="' + label
        + '" href="https://linear.app/fixture/issue/' + label + '" />' for label in labels)
    calls = []
    with pytest.raises(Halt, match='brief_readback_invalid'):
        verify_description(actual, expected, lambda name, args: calls.append(args))
    assert calls == []


def test_plain_exact_and_literal_markup_descriptions_need_no_reference_reads():
    expected, actual, _reference, calls, read = description_case()
    verify_description(expected, expected, read)
    verify_description(actual, actual, read)
    assert calls == []
    with pytest.raises(Halt, match='brief_readback_invalid'):
        verify_description(actual, expected, None)


def test_link_rendering_and_existing_footer_lf_tolerance_compose_without_source_edits():
    expected, actual, _reference, calls, read = description_case('Scoped task.\nKeep APP-7.\n')
    body, sep, marker = actual.rpartition('\n\n<!-- fleet-brief-source:')
    actual = body.rstrip('\n') + sep + marker
    original_expected = expected
    verify_description(actual, expected, read)
    assert expected == original_expected and len(calls) == 1


def test_read_only_reconciliation_preserves_failed_intent_and_never_recreates_issue(inputs):
    policy, message, calls, read_message, call, created, _reference = linked_inputs(inputs)

    def interrupted(name, args):
        if name == 'get_issue' and args['id'] == 'ENS-100':
            raise Halt('brief_readback_invalid')
        return call(name, args)

    with pytest.raises(Halt, match='brief_readback_invalid'):
        brief.capture_brief(policy, 'fixture-app', message['ts'], read_message, interrupted)
    directory = next(Path(policy['state_root']).iterdir())
    before = (directory / 'intent.json').read_bytes()
    remote_before = copy.deepcopy(created)
    start = len(calls)

    def readonly(name, args):
        assert name == 'get_issue'
        return call(name, args)

    result = brief.reconcile_brief(policy, 'fixture-app', message['ts'], 'ENS-100', read_message, readonly)
    assert result['stage'] == 'source_reconciled_held' and result['source_write_calls'] == 0
    assert (directory / 'intent.json').read_bytes() == before
    assert created == remote_before
    assert [name for name, _ in calls[start:]] == ['get_issue', 'get_issue']
    assert [name for name, _ in calls].count('save_issue') == 1
