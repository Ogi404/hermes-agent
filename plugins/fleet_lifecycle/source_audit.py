"""Audit a source-only native stream without executing any worker content."""
import json
from pathlib import Path, PurePosixPath
import re
import shlex

from plugins.fleet_lifecycle.controller import Halt, digest, require


class SourceAuditFailure(Halt):
    def __init__(self, code, detail):
        super().__init__(code)
        self.detail = detail


def _resolved_source_path(path, plan):
    require(isinstance(plan.data.get('workspace'), str), 'source_host_path')
    workspace = Path(plan.data['workspace'])
    try:
        root = workspace.resolve(strict=False)
        target = (workspace / str(path)).resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise Halt('source_host_path') from exc
    require(workspace.is_absolute() and workspace == root and target.is_relative_to(root),
            'source_host_path')


def source_path(raw, plan):
    require(isinstance(raw, str) and raw and '\x00' not in raw and '\n' not in raw,
            'bad_source_path')
    require(not raw.startswith('~'), 'source_path_escape')
    path = PurePosixPath(raw)
    require('..' not in path.parts, 'source_path_escape')
    if path.is_absolute():
        roots = [PurePosixPath('/workspace'), PurePosixPath(plan.data['workspace'])]
        matches = [root for root in roots if path == root or root in path.parents]
        require(bool(matches), 'source_host_path')
        path = path.relative_to(max(matches, key=lambda root: len(root.parts)))
    _resolved_source_path(path, plan)
    return str(path)


_SEARCH_SHORT = {'grep': 'nHilLqsvwxoEFPcr', 'rg': 'nHilqsvwxoFPSUuac'}
_SEARCH_SWITCHES = {
    'grep': 'line-number ignore-case invert-match word-regexp line-regexp files-with-matches files-without-match count quiet no-messages with-filename no-filename fixed-strings extended-regexp perl-regexp recursive'.split(),
    'rg': 'line-number ignore-case invert-match word-regexp line-regexp files-with-matches files-without-match count quiet no-messages with-filename no-filename fixed-strings smart-case multiline hidden no-ignore no-ignore-vcs no-ignore-parent no-config no-follow heading no-heading only-matching files'.split(),
}
_SEARCH_SHORT_VALUES = {'grep': {'e': 'pattern', 'A': 'number', 'B': 'number', 'C': 'number', 'm': 'number'},
                        'rg': {'e': 'pattern', 'g': 'filter', 't': 'filter', 'T': 'filter',
                               'A': 'number', 'B': 'number', 'C': 'number', 'm': 'number'}}
_SEARCH_LONG_VALUES = {
    command: {'regexp': 'pattern', 'after-context': 'number', 'before-context': 'number',
              'context': 'number', 'max-count': 'number', 'color': 'filter'}
    for command in ('grep', 'rg')
}
_SEARCH_LONG_VALUES['rg'].update(glob='filter', iglob='filter', type='filter', **{'type-not': 'filter'})


def search_flag_contract():
    return json.dumps({'short_switches': _SEARCH_SHORT, 'long_switches': _SEARCH_SWITCHES,
                       'short_value_options': _SEARCH_SHORT_VALUES, 'long_value_options': _SEARCH_LONG_VALUES,
                       'rules': 'Options may be grouped; value option consumes the remainder or next argument. -- ends options. -e/--regexp supplies pattern text; otherwise first positional is pattern. rg --files has only file operands. Unknown options, external pattern/config files and link-following flags are forbidden.'}, sort_keys=True)


def _search_value(kind, value, argv, index):
    if value is None:
        require(index < len(argv), 'source_external_or_mutating_flag')
        value, index = argv[index], index + 1
    require(kind != 'number' or re.fullmatch(r'[0-9]{1,9}', value) is not None,
            'source_external_or_mutating_flag')
    return index, kind == 'pattern', False


def _search_option(arg, argv, index):
    command = argv[0]
    if arg.startswith('--'):
        name, separator, value = arg[2:].partition('=')
        if name in _SEARCH_SWITCHES[command]:
            require(not separator, 'source_external_or_mutating_flag')
            return index, False, name == 'files'
        kind = _SEARCH_LONG_VALUES[command].get(name)
        require(kind is not None, 'source_external_or_mutating_flag')
        return _search_value(kind, value if separator else None, argv, index)
    for position, char in enumerate(arg[1:], 2):
        if char in _SEARCH_SHORT_VALUES[command]:
            return _search_value(_SEARCH_SHORT_VALUES[command][char], arg[position:] or None, argv, index)
        require(char in _SEARCH_SHORT[command], 'source_external_or_mutating_flag')
    return index, False, False


def _search_operands(argv):
    positional = []
    explicit_pattern = list_files = False
    index = 1
    while index < len(argv):
        arg, index = argv[index], index + 1
        if arg == '--':
            positional.extend(argv[index:])
            break
        if arg == '-' or not arg.startswith('-'):
            positional.append(arg)
            continue
        index, pattern, listing = _search_option(arg, argv, index)
        explicit_pattern |= pattern
        list_files |= listing
    require(list_files or explicit_pattern or bool(positional), 'source_search_pattern')
    return positional if list_files or explicit_pattern else positional[1:]


def _static_read_flags(argv):
    blocked = ('--pre', '--hostname-bin', '--include-zero', '--file=', '-f', '--files0-from',
               '--ignore-file', '--exclude-from', '--include-from', '--config',
               '--follow', '--dereference', '--check')
    require(all(not arg.startswith(blocked)
                and arg not in {'-i', '--in-place', '-f', '--file'} for arg in argv[1:]),
            'source_external_or_mutating_flag')
    follow = {'rg': 'L', 'grep': 'R', 'ls': 'HL', 'sha256sum': 'c'}.get(argv[0], '')
    require(not any(arg.startswith('-') and not arg.startswith('--')
                    and any(flag in arg[1:] for flag in follow) for arg in argv[1:]),
            'source_external_or_mutating_flag')


def _literal_shell_words(command):
    lex = shlex.shlex(command, posix=False)
    lex.whitespace_split = True
    lex.commenters = ''
    try:
        words = list(lex)
    except ValueError as exc:
        raise Halt('source_shell_shape') from exc
    for word in words:
        if word.startswith("'"):
            continue
        forbidden = '$`' if word.startswith('"') else '~*?[]{}$`'
        require(not any(char in word for char in forbidden), 'source_shell_expansion')


def _audit_command(argv, plan):
    require(argv[0] in {'pwd', 'ls', 'cat', 'head', 'tail', 'sed', 'rg', 'grep', 'wc', 'cd', 'sha256sum'},
            'source_command_not_static')
    if argv[0] == 'cd':
        require(len(argv) == 2 and source_path(argv[1], plan) == '.', 'source_cd')
        return
    if argv[0] in {'grep', 'rg'}:
        for operand in _search_operands(argv):
            source_path(operand, plan)
        return
    _static_read_flags(argv)
    if argv[0] == 'sed':
        require(len(argv) >= 4 and argv[1] == '-n'
                and re.fullmatch(r'\d+(?:,\d+)?p', argv[2]) is not None, 'source_sed_program')
        for operand in argv[3:]:
            require(not operand.startswith('-'), 'source_sed_extra_script')
            source_path(operand, plan)
        return
    for arg in argv[1:]:
        if not arg.startswith('-'):
            source_path(arg, plan)


def audit_terminal(args, plan):
    require(not args.get('background') and not args.get('pty'), 'source_background')
    require(source_path(args.get('workdir') or '/workspace', plan) == '.', 'source_terminal_workdir')
    command = args.get('command')
    require(isinstance(command, str) and len(command) < 131072, 'source_terminal_shape')
    require(not re.search(r'\$(?:[A-Za-z_({?])|`', command), 'source_shell_expansion')
    _literal_shell_words(command)
    lex = shlex.shlex(command, posix=True, punctuation_chars=';&|<>()')
    lex.whitespace_split = True
    lex.commenters = ''
    try:
        tokens = list(lex)
    except ValueError as exc:
        raise Halt('source_shell_shape') from exc
    part = []
    for token in tokens:
        if token in {'&&', ';', '|'}:
            require(bool(part), 'source_shell_shape')
            _audit_command(part, plan)
            part = []
        else:
            require(token not in {'&', '||', '>', '>>', '<', '(', ')'}, 'source_shell_operator')
            part.append(token)
    require(bool(part), 'source_shell_shape')
    _audit_command(part, plan)


def _patch_paths(text):
    from tools.patch_parser import OperationType, parse_v4a_patch
    require(isinstance(text, str), 'source_patch_paths')
    require(not re.search(r'^\*\*\* Move to:', text, re.M), 'source_move')
    operations, error = parse_v4a_patch(text)
    require(error is None and bool(operations), 'source_patch_paths')
    require(all(op.operation is not OperationType.DELETE for op in operations), 'source_delete')
    require(all(op.operation in {OperationType.ADD, OperationType.UPDATE} for op in operations), 'source_move')
    return [op.file_path for op in operations]


def _edit_paths(receipt, targets, plan):
    require(not receipt.get('files_deleted'), 'source_delete')
    reported = set()
    present = False
    for key in ('files_modified', 'files_created'):
        if key in receipt:
            present = True
            require(isinstance(receipt[key], list), 'source_write_receipt')
            reported.update(source_path(path, plan) for path in receipt[key])
    if present:
        require(reported == targets, 'source_write_receipt')


def _tool_receipt(event):
    try:
        value = json.loads(event.get('output', '{}'))
    except (ValueError, TypeError, RecursionError) as exc:
        raise Halt('source_tool_receipt') from exc
    require(isinstance(value, dict) and not event.get('is_error', False),
            'source_tool_receipt')
    return value


def _receipt(event):
    value = _tool_receipt(event)
    require(value.get("ok") is True, "source_tool_receipt")
    return value


def _edit_receipt(event):
    value = _tool_receipt(event)
    written = (event.get("name") == "write_file" and type(value.get("bytes_written")) is int
               and value["bytes_written"] >= 0)
    require((value.get("ok") is True or value.get("success") is True or written)
            and all(value.get(key, True) is True for key in ("ok", "success", "verified"))
            and not value.get("error") and type(value.get("no_change", False)) is bool,
            "source_tool_receipt")
    return value


def _events(text):
    require(isinstance(text, str) and len(text.encode()) <= 4 * 1024 * 1024, 'source_log_limit')
    events = []
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        except RecursionError as exc:
            raise Halt('source_stream_failed') from exc
        if isinstance(event, dict) and 'type' in event:
            events.append(event)
    return events


def _framing(events, package):
    initial = [e for e in events if e['type'] == 'system' and e.get('subtype') == 'init']
    results = [e for e in events if e['type'] == 'result']
    require(len(initial) == len(results) == 1 and initial[0].get('model') == package['worker']['model']
            and isinstance(initial[0].get('session_id'), str) and initial[0]['session_id']
            and initial[0]['session_id'] == results[0].get('session_id')
            and events[0] is initial[0] and events[-1] is results[0], 'source_stream_failed')
    return initial[0], results[0]


def _provider_startup(result, calls, ends):
    tokens = result.get('tokens')
    if type(result.get('exit_code')) is int and result['exit_code'] == 75 and not calls and not ends:
        require(result.get('error') == 'credentials or agent init failed' and isinstance(tokens, dict)
                and set(tokens) == {'input', 'output', 'total', 'cache_read', 'cache_write'}
                and all(type(v) is int and v == 0 for v in tokens.values()), 'source_stream_failed')
        raise SourceAuditFailure('source_provider_startup_failed',
                                 {'exit_code': 75, 'error': result['error'], 'tokens': tokens})
    require(type(result.get('exit_code')) is int and result['exit_code'] == 0, 'source_stream_failed')


def _call_identifier(event):
    identifier = event.get('tool_call_id')
    require(identifier is None or isinstance(identifier, str) and bool(identifier.strip()), 'source_tool_pairing')
    return identifier


class _Audit:
    def __init__(self, plan, package):
        self.plan, self.package = plan, package
        self.pending, self.plan_call = [], None
        self.comment_id = self.handoff_run = None
        self.writes = self.handoffs = 0
        self.edit_targets, self.completed = {}, set()

    def write(self, name, args):
        require(self.comment_id is not None, 'missing_pre_edit_plan_comment_receipt')
        paths = [args.get('path')]
        if name == 'patch' and args.get('mode') == 'patch':
            paths = _patch_paths(args.get('patch', ''))
        require(all(source_path(path, self.plan) in self.plan.data['candidate_paths'] for path in paths),
                'source_foreign_write')
        self.writes += 1
        return {source_path(path, self.plan) for path in paths}

    def handoff(self, args):
        require(args.get('reviewer') == self.plan.data['profiles']['reviewer']['name'],
                'source_handoff_order')
        metadata = args.get('metadata')
        require(isinstance(metadata, dict) and metadata.get('tests_executed') is False
                and metadata.get('verification_owner') == 'trusted_controller'
                and isinstance(metadata.get('changed_files'), list)
                and sorted(source_path(x, self.plan) for x in metadata['changed_files'])
                == sorted(self.plan.data['candidate_paths']), 'source_handoff_metadata')
        require(self.completed == set(self.plan.data["candidate_paths"]), "source_missing_edit")
        self.handoffs += 1

    def lifecycle(self, event):
        name, args, p = event['name'], event['input'], self.plan.data
        require(args.get('task_id', p['task_id']) == p['task_id']
                and args.get('board', p['board']) == p['board'], 'source_foreign_lifecycle')
        if name == 'kanban_comment' and str(args.get('body', '')).startswith('SOURCE_PLAN_V1'):
            require(args['body'] == self.package['source_plan_comment']
                    and self.plan_call is None and self.comment_id is None, 'source_plan_binding')
            self.plan_call = event
        if name == 'kanban_request_review':
            self.handoff(args)

    def use(self, event):
        require(self.handoffs == 0, 'source_handoff_order')
        name, args = event.get('name'), event.get('input')
        require(isinstance(name, str) and isinstance(args, dict), 'source_missing_tool_input')
        if name in {'read_file', 'search_files'}:
            source_path(args.get('path') or '.', self.plan)
        elif name in {'write_file', 'patch'}:
            self.edit_targets[id(event)] = self.write(name, args)
        elif name == 'terminal':
            audit_terminal(args, self.plan)
        elif name in {'kanban_show', 'kanban_comment', 'kanban_heartbeat', 'kanban_request_review'}:
            self.lifecycle(event)
        elif name != 'todo_list':
            raise Halt('source_unapproved_tool')
        identifier = _call_identifier(event)
        if identifier is None:
            require(not self.pending, 'source_tool_pairing')
        else:
            require(all(call.get('tool_call_id') is not None and call['tool_call_id'] != identifier
                        for call in self.pending), 'source_tool_pairing')
        self.pending.append(event)

    def reply(self, event):
        identifier = _call_identifier(event)
        matches = [call for call in self.pending if call.get('name') == event.get('name')
                   and call.get('tool_call_id') == identifier]
        require(len(matches) == 1 and (identifier is not None or len(self.pending) == 1), 'source_tool_pairing')
        call = matches[0]
        self.pending.remove(call)
        if call is self.plan_call:
            receipt = _receipt(event)
            require(receipt.get('task_id') == self.plan.data['task_id']
                    and type(receipt.get('comment_id')) is int and receipt['comment_id'] > 0,
                    'source_plan_receipt')
            self.comment_id = receipt['comment_id']
        elif call["name"] in {"write_file", "patch"}:
            receipt = _edit_receipt(event)
            targets = self.edit_targets.pop(id(call))
            _edit_paths(receipt, targets, self.plan)
            if not receipt.get("no_change", False):
                self.completed.update(targets)
        elif call['name'] == 'kanban_request_review':
            receipt = _receipt(event)
            require(receipt.get('task_id') == self.plan.data['task_id'] and receipt.get('status') == 'review'
                    and type(receipt.get('run_id')) is int and receipt['run_id'] > 0,
                    'source_handoff_receipt')
            self.handoff_run = receipt['run_id']


def audit_source_stream(text, plan, package):
    events = _events(text)
    initial, result = _framing(events, package)
    calls = [e for e in events if e['type'] == 'tool_use']
    ends = [e for e in events if e['type'] == 'tool_result']
    _provider_startup(result, calls, ends)
    require(bool(calls) and len(calls) == len(ends), 'source_incomplete_tool_log')
    audit = _Audit(plan, package)
    for event in events:
        if event['type'] == 'tool_use': audit.use(event)
        elif event['type'] == 'tool_result': audit.reply(event)
    require(not audit.pending, 'source_incomplete_tool_log')
    require(audit.handoffs == 1 and audit.handoff_run is not None, 'source_missing_handoff')
    require(audit.writes > 0, 'source_missing_edit')
    return {'model': initial['model'], 'session_id': result['session_id'],
            'tool_names': [event['name'] for event in calls], 'candidate_write_calls': audit.writes,
            'handoff_calls': audit.handoffs, 'handoff_run_id': audit.handoff_run,
            'pre_edit_plan_comment_id': audit.comment_id, 'tokens': result.get('tokens'),
            'stream_sha256': digest(text.encode())}
