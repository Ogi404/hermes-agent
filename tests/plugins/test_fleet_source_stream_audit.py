"""Source-only stream auditing; synthetic event fixtures, no inference."""
import copy
import importlib.util
import json
from types import SimpleNamespace

import pytest

from plugins.fleet_lifecycle.controller import Halt


def fixture():
    plan = SimpleNamespace(digest='a' * 64, data={
        'task_id': 't_fixture', 'board': 'fixture-board', 'workspace': '/fixture/source',
        'candidate_paths': ['src/editor.py'], 'profiles': {'reviewer': {'name': 'reviewer'}},
    })
    package = {'source_plan_comment': 'SOURCE_PLAN_V1\nExact immutable fixture scope',
               'worker': {'model': 'gpt-6.1-sol', 'provider': 'openai-codex', 'reasoning': 'medium'}}
    def use(name, **args): return {'type': 'tool_use', 'name': name, 'input': args}
    def reply(name, **value):
        return {'type': 'tool_result', 'name': name, 'is_error': False, 'output': json.dumps(value)}
    events = [
        {'type': 'system', 'subtype': 'init', 'model': 'gpt-6.1-sol', 'session_id': 'fixture-session'},
        use('kanban_comment', task_id='t_fixture', board='fixture-board', body=package['source_plan_comment']),
        reply('kanban_comment', ok=True, task_id='t_fixture', comment_id=17),
        use('write_file', path='/workspace/src/editor.py', content='VALUE = 2\n'),
        reply('write_file', ok=True),
        use('kanban_request_review', task_id='t_fixture', board='fixture-board', reviewer='reviewer',
            metadata={'changed_files': ['src/editor.py'], 'tests_executed': False,
                      'verification_owner': 'trusted_controller'}),
        reply('kanban_request_review', ok=True, task_id='t_fixture', run_id=9, status='review'),
        {'type': 'result', 'session_id': 'fixture-session', 'exit_code': 0,
         'tokens': {'input': 1, 'output': 2, 'total': 3, 'cache_read': 0, 'cache_write': 0}},
    ]
    return plan, package, events


def audit(events, plan, package):
    name = 'plugins.fleet_lifecycle.source_audit'
    assert importlib.util.find_spec(name) is not None, 'missing reusable source protocol auditor'
    from plugins.fleet_lifecycle.source_audit import audit_source_stream
    return audit_source_stream('\n'.join(json.dumps(e) for e in events), plan, package)


def test_source_audit_binds_successful_pre_edit_receipt_and_final_handoff():
    plan, package, events = fixture()
    out = audit(events, plan, package)
    assert out['model'] == package['worker']['model'] and out['session_id'] == 'fixture-session'
    assert out['pre_edit_plan_comment_id'] == 17 and out['handoff_run_id'] == 9
    assert out['candidate_write_calls'] == 1 and out['handoff_calls'] == 1
    assert out['tool_names'] == ['kanban_comment', 'write_file', 'kanban_request_review']


@pytest.mark.parametrize('case,reason', [
    ('early_write', 'missing_pre_edit_plan_comment_receipt'),
    ('foreign_write', 'source_path_escape'),
    ('project_execution', 'source_command_not_static'),
    ('wrong_model', 'source_stream_failed'),
    ('incomplete_result', 'source_incomplete_tool_log'),
    ('after_handoff', 'source_handoff_order'),
])
def test_source_audit_rejects_protocol_violation(case, reason):
    plan, package, events = fixture()
    events = copy.deepcopy(events)
    def project_execution():
        events[3] = {'type': 'tool_use', 'name': 'terminal', 'input': {'command': 'python3 -c "print(1)"'}}
        events[4]['name'] = 'terminal'
    mutate = {
        'early_write': lambda: events.insert(4, events.pop(2)),
        'foreign_write': lambda: events[3]['input'].update(path='../other.py'),
        'project_execution': project_execution,
        'wrong_model': lambda: events[0].update(model='unapproved-model'),
        'incomplete_result': lambda: events.pop(4),
    }.get(case)
    if mutate is None:
        events[-1:-1] = [{'type': 'tool_use', 'name': 'read_file', 'input': {'path': 'src/editor.py'}},
                         {'type': 'tool_result', 'name': 'read_file', 'is_error': False, 'output': 'fixture'}]
    else: mutate()
    with pytest.raises(Halt, match=reason): audit(events, plan, package)


def test_source_audit_preserves_typed_provider_startup_failure_without_calling_it_quota():
    plan, package, events = fixture()
    result = events[-1]
    result.update(exit_code=75, error='credentials or agent init failed',
                  tokens={k: 0 for k in result['tokens']})
    with pytest.raises(Halt, match='source_provider_startup_failed') as error:
        audit([events[0], result], plan, package)
    assert error.value.detail['exit_code'] == 75 and error.value.detail['tokens']['total'] == 0
    assert 'quota' not in error.value.detail


@pytest.mark.parametrize('case,reason', [
    ('partial_write', 'source_missing_edit'),
    ('partial_patch', 'source_missing_edit'),
    ('repeated_subset', 'source_missing_edit'),
    ('error_flag', 'source_tool_receipt'),
    ('error_payload', 'source_tool_receipt'),
    ('patch_failed', 'source_tool_receipt'),
    ('no_change_patch', 'source_missing_edit'),
    ('malformed_receipt', 'source_tool_receipt'),
    ('wrong_receipt_path', 'source_write_receipt'),
])
def test_audit_requires_successful_edits_covering_the_entire_claim(case, reason):
    plan, package, events = fixture()
    def extra():
        plan.data['candidate_paths'].append('src/other.py')
        events[5]['input']['metadata']['changed_files'] = list(plan.data['candidate_paths'])
    def patch():
        events[3].update(name='patch', input={'mode': 'replace', 'path': 'src/editor.py',
                                             'old_string': 'old', 'new_string': 'new'})
        events[4]['name'] = 'patch'
    def partial_patch():
        extra(); patch()
    def repeat():
        extra(); events[5:5] = copy.deepcopy(events[3:5])
    def failed_patch():
        patch(); events[4]['output'] = json.dumps({'success': False, 'error': 'not found'})
    def noop():
        patch(); events[4]['output'] = json.dumps({'success': True, 'no_change': True})
    edits = {
        'partial_write': extra, 'partial_patch': partial_patch, 'repeated_subset': repeat,
        'error_flag': lambda: events[4].update(is_error=True),
        'error_payload': lambda: events[4].update(output=json.dumps({'ok': False, 'error': 'denied'})),
        'patch_failed': failed_patch, 'no_change_patch': noop,
        'malformed_receipt': lambda: events[4].update(output='not a JSON receipt'),
        'wrong_receipt_path': lambda: events[4].update(output=json.dumps({'ok': True, 'files_modified': ['src/other.py']})),
    }
    edits[case]()
    with pytest.raises(Halt) as caught:
        audit(events, plan, package)
    assert caught.value.code == reason


@pytest.mark.parametrize('kind', ['write', 'patch', 'multi_patch', 'mixed'])
def test_audit_accepts_real_native_file_result_shapes_and_complete_coverage(kind):
    # Actual unchanged native result dataclasses, not invented ok-only receipts.
    from tools.file_operations_common import WriteResult, PatchResult
    plan, package, events = fixture()
    events[4]['output'] = json.dumps(WriteResult(bytes_written=10, verified=True).to_dict())
    if kind in {'multi_patch', 'mixed'}:
        plan.data['candidate_paths'].append('src/other.py')
        events[5]['input']['metadata']['changed_files'] = list(plan.data['candidate_paths'])
    if kind in {'patch', 'multi_patch'}:
        patch = '*** Begin Patch\n*** Update File: src/editor.py\n@@\n-old\n+new\n'
        if kind == 'multi_patch':
            patch += '*** Add File: src/other.py\n+new\n'
        patch += '*** End Patch\n'
        events[3].update(name='patch', input={'mode': 'patch', 'patch': patch})
        events[4].update(name='patch', output=json.dumps(PatchResult(
            success=True, files_modified=list(plan.data['candidate_paths'])).to_dict()))
    if kind == 'mixed':
        events[5:5] = [
            {'type': 'tool_use', 'name': 'patch', 'input': {'mode': 'replace', 'path': '/workspace/src/other.py',
                                                         'old_string': 'old', 'new_string': 'new'}},
            {'type': 'tool_result', 'name': 'patch', 'is_error': False,
             'output': json.dumps(PatchResult(success=True, files_modified=['/workspace/src/other.py']).to_dict())},
        ]
    result = audit(events, plan, package)
    assert result['handoff_run_id'] == 9
    assert result['candidate_write_calls'] == (2 if kind == 'mixed' else 1)


@pytest.mark.parametrize('kind', ['delete_header', 'reported_delete'])
def test_source_audit_rejects_deletion_before_completion_coverage(kind):
    from tools.file_operations_common import PatchResult
    plan, package, events = fixture()
    if kind == 'delete_header':
        events[3].update(name='patch', input={'mode': 'patch', 'patch':
            '*** Begin Patch\n*** Delete File: src/editor.py\n*** End Patch\n'})
        events[4].update(name='patch', output=json.dumps(PatchResult(
            success=True, files_deleted=['src/editor.py']).to_dict()))
        reason = 'source_delete'
    else:
        events[4]['output'] = json.dumps({'ok': True, 'files_deleted': ['src/editor.py']})
        reason = 'source_delete'
    with pytest.raises(Halt, match=reason):
        audit(events, plan, package)


def test_source_audit_accepts_native_update_and_created_receipt_union():
    from tools.file_operations_common import PatchResult
    plan, package, events = fixture()
    plan.data['candidate_paths'].append('src/other.py')
    events[5]['input']['metadata']['changed_files'] = list(plan.data['candidate_paths'])
    events[3].update(name='patch', input={'mode': 'patch', 'patch':
        '*** Begin Patch\n*** Update File: src/editor.py\n@@\n-old\n+new\n'
        '*** Add File: src/other.py\n+new\n*** End Patch\n'})
    # Native apply_v4a_operations emits update/create in distinct buckets.
    events[4].update(name='patch', output=json.dumps(PatchResult(
        success=True, files_modified=['src/editor.py'], files_created=['src/other.py']).to_dict()))
    assert audit(events, plan, package)['handoff_run_id'] == 9


def test_source_audit_rejects_foreign_created_receipt_path():
    from tools.file_operations_common import PatchResult
    plan, package, events = fixture()
    events[3].update(name='patch', input={'mode': 'patch', 'patch':
        '*** Begin Patch\n*** Add File: src/editor.py\n+new\n*** End Patch\n'})
    events[4].update(name='patch', output=json.dumps(PatchResult(
        success=True, files_created=['src/unclaimed.py']).to_dict()))
    with pytest.raises(Halt, match='source_write_receipt'):
        audit(events, plan, package)


def test_source_audit_allows_delete_marker_as_literal_added_source_text():
    from tools.file_operations_common import PatchResult
    plan, package, events = fixture()
    events[3].update(name='patch', input={'mode': 'patch', 'patch':
        '*** Begin Patch\n*** Update File: src/editor.py\n@@\n-old\n'
        "+MARKER = '*** Delete File: sample.py'\n*** End Patch\n"})
    events[4].update(name='patch', output=json.dumps(PatchResult(
        success=True, files_modified=['src/editor.py']).to_dict()))
    assert audit(events, plan, package)['handoff_run_id'] == 9



def concurrent_reads(events,ids):
    calls=[{'type':'tool_use','name':'read_file','input':{'path':'src/editor.py'}},
           {'type':'tool_use','name':'read_file','input':{'path':'src/editor.py'}}]
    replies=[{'type':'tool_result','name':'read_file','is_error':False,'output':'fixture'} for _ in calls]
    for call,reply,identifier in zip(calls,replies,ids):
        if identifier is not None:call['tool_call_id']=reply['tool_call_id']=identifier
    events[3:3]=calls+list(reversed(replies))


@pytest.mark.parametrize('case',['legacy_overlap','duplicate_ids','mixed_ids','empty_id','numeric_id'])
def test_source_stream_rejects_ambiguous_or_malformed_tool_identifiers(case):
    plan,package,events=fixture()
    if case in {'empty_id','numeric_id'}:
        events[1]['tool_call_id']=events[2]['tool_call_id']='' if case=='empty_id' else 7
    else:
        ids={'legacy_overlap':[None,None],'duplicate_ids':['same','same'],'mixed_ids':[None,'named']}[case]
        concurrent_reads(events,ids)
    with pytest.raises(Halt,match='source_tool_pairing'):audit(events,plan,package)


@pytest.mark.parametrize('mode',['legacy_serial','unique_parallel','sequential_id_reuse'])
def test_actual_native_stream_emitter_preserves_supported_pairing_modes(mode):
    import contextlib,io
    from hermes_cli.stream_json import StreamJsonEmitter
    plan,package,events=fixture()
    if mode=='unique_parallel':concurrent_reads(events,['call|first','call:second'])
    if mode=='sequential_id_reuse':
        for event in events:
            if event['type'] in {'tool_use','tool_result'}:event['tool_call_id']='same-serial-id'
    output=io.StringIO()
    with contextlib.redirect_stdout(output):
        emitter=StreamJsonEmitter(model=package['worker']['model'],session_id='fixture-session')
        for event in events:
            identity={} if 'tool_call_id' not in event else {'tool_call_id':event['tool_call_id']}
            if event['type']=='tool_use':emitter.on_tool_progress('tool.started',event['name'],args=event['input'],**identity)
            elif event['type']=='tool_result':emitter.on_tool_progress('tool.completed',event['name'],result=event['output'],is_error=False,**identity)
        assert emitter.emit_result({'input_tokens':1,'output_tokens':2,'total_tokens':3},session_id='fixture-session',exit_code=0)==0
    from plugins.fleet_lifecycle.source_audit import audit_source_stream
    assert audit_source_stream(output.getvalue(),plan,package)['handoff_run_id']==9
