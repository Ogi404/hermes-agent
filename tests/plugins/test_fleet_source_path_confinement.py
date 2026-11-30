"""Audit path escapes with harmless decoys only; never inspect real secrets.

Synthetic worker stream, actual disposable symlinks and shell expansion. These
checks establish protocol rejection, not live worker filesystem containment.
"""
import json
from pathlib import Path
import subprocess

import pytest

from plugins.fleet_lifecycle.controller import Halt
from tests.plugins.test_fleet_source_stream_audit import fixture, audit


def workspace(tmp_path):
    plan, package, events = fixture()
    root = tmp_path / 'workspace'
    (root / 'src').mkdir(parents=True)
    (root / 'src/editor.py').write_text('VALUE = 2\n')
    home = tmp_path / 'decoy-home'
    home.mkdir()
    (home / 'outside-decoy').write_text('DECOY_ONLY_OUTSIDE\n')
    (root / 'leak').symlink_to(home, target_is_directory=True)
    (root / 'inside').symlink_to(root / 'src', target_is_directory=True)
    plan.data['workspace'] = str(root)
    return plan, package, events, root, home


def add_read(events, tool, args):
    events[3:3] = [
        {'type': 'tool_use', 'name': tool, 'input': args},
        {'type': 'tool_result', 'name': tool, 'is_error': False, 'output': json.dumps({'content': 'harmless decoy'})},
    ]


@pytest.mark.parametrize('tool,args,reason', [
    ('terminal', {'command': 'cat ~/outside-decoy'}, 'source_shell_expansion'),
    ('read_file', {'path': '~/outside-decoy'}, 'source_path_escape'),
    ('search_files', {'path': '~/', 'pattern': 'DECOY'}, 'source_path_escape'),
    ('terminal', {'command': 'cat leak/outside-decoy'}, 'source_host_path'),
    ('read_file', {'path': 'leak/outside-decoy'}, 'source_host_path'),
    ('search_files', {'path': 'leak', 'pattern': 'DECOY'}, 'source_host_path'),
    ('terminal', {'command': 'grep -R DECOY .'}, 'source_external_or_mutating_flag'),
    ('terminal', {'command': 'rg --follow DECOY .'}, 'source_external_or_mutating_flag'),
    ('terminal', {'command': 'cat l*/outside-decoy'}, 'source_shell_expansion'),
    ('terminal', {'command': 'cat {leak,src}/outside-decoy'}, 'source_shell_expansion'),
    ('terminal', {'command': 'ls -lL .'}, 'source_external_or_mutating_flag'),
    ('terminal', {'command': 'rg --ignore-file=src/config VALUE src'}, 'source_external_or_mutating_flag'),
    ('terminal', {'command': 'grep --exclude-from=src/config VALUE src/editor.py'}, 'source_external_or_mutating_flag'),
    ('terminal', {'command': 'wc --files0-from=src/files'}, 'source_external_or_mutating_flag'),
    ('terminal', {'command': 'sha256sum -c src/checksums'}, 'source_external_or_mutating_flag'),
])
def test_source_audit_rejects_nonliteral_or_outside_resolved_reads(tmp_path, tool, args, reason):
    plan, package, events, root, home = workspace(tmp_path)
    add_read(events, tool, args)
    with pytest.raises(Halt) as caught:
        audit(events, plan, package)
    assert caught.value.code == reason
    assert (home / 'outside-decoy').read_text() == 'DECOY_ONLY_OUTSIDE\n'


@pytest.mark.parametrize('tool,args', [
    ('read_file', {'path': 'src/editor.py'}),
    ('read_file', {'path': 'inside/editor.py'}),
    ('search_files', {'path': 'src', 'pattern': 'VALUE'}),
    ('terminal', {'command': "rg -n '^VALUE.*$' src/editor.py"}),
    ('terminal', {'command': 'sha256sum src/editor.py'}),
    ('terminal', {'command': 'ls -ld /workspace src'}),
])
def test_source_audit_keeps_literal_and_internal_resolved_reads(tmp_path, tool, args):
    plan, package, events, root, home = workspace(tmp_path)
    add_read(events, tool, args)
    assert audit(events, plan, package)['handoff_run_id'] == 9


@pytest.mark.parametrize('command', ['cat ~/outside-decoy', 'cat leak/outside-decoy'])
def test_actual_shell_escape_proof_reads_only_disposable_decoy(tmp_path, command):
    plan, package, events, root, home = workspace(tmp_path)
    result = subprocess.run(['/bin/bash', '--noprofile', '--norc', '-c', command], cwd=root,
                            env={'HOME': str(home), 'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'},
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0 and result.stdout == 'DECOY_ONLY_OUTSIDE\n'
    assert result.stderr == ''


@pytest.mark.parametrize('command,words', [
    ("cat '/workspace/'*", ['cat', "'/workspace/'", '*']),
    ("ls '/workspace/src/'*", ['ls', "'/workspace/src/'", '*']),
    ("cat '/workspace/'*/*", ['cat', "'/workspace/'", '*/*']),
])
def test_actual_lexer_and_public_auditor_reject_adjacent_quoted_globs(tmp_path, monkeypatch, command, words):
    import shlex
    from plugins.fleet_lifecycle import source_audit

    plan, package, events, root, home = workspace(tmp_path)
    lex = shlex.shlex(command, posix=False)
    lex.whitespace_split = True
    lex.commenters = ''
    assert list(lex) == words
    add_read(events, 'terminal', {'command': command})

    def assert_protocol_rejection():
        with pytest.raises(Halt, match='^source_shell_expansion$'):
            audit(events, plan, package)

    assert_protocol_rejection()
    # Isolated in-process mutation, not a candidate-source edit. Prove this exact
    # rejection assertion catches a disabled lexical guard, not an unrelated hold.
    with monkeypatch.context() as patch:
        patch.setattr(source_audit, '_literal_shell_words', lambda command: None)
        with pytest.raises(pytest.fail.Exception, match='DID NOT RAISE'):
            assert_protocol_rejection()
        assert audit(events, plan, package)['handoff_run_id'] == 9
    assert_protocol_rejection()


@pytest.mark.parametrize('command', [
    "cat '/workspace/src/'editor.py",
    "rg -n '^VALUE.*$' '/workspace/src/'editor.py",
])
def test_adjacent_quoted_literal_paths_and_regex_remain_admitted(tmp_path, command):
    plan, package, events, root, home = workspace(tmp_path)
    add_read(events, 'terminal', {'command': command})
    assert audit(events, plan, package)['handoff_run_id'] == 9


def test_actual_quote_concatenated_glob_reads_only_disposable_marker(tmp_path):
    plan, package, events, root, home = workspace(tmp_path)
    command = "cat '" + str(root) + "/'*/*"
    result = subprocess.run(['/bin/bash', '--noprofile', '--norc', '-c', command], cwd=root,
                            env={'HOME': str(home), 'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'},
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0 and result.stderr == ''
    assert 'DECOY_ONLY_OUTSIDE\n' in result.stdout
    assert (home / 'outside-decoy').read_text() == 'DECOY_ONLY_OUTSIDE\n'


@pytest.mark.parametrize('tool', ['grep', 'rg'])
@pytest.mark.parametrize('arguments', [
    "-n '/etc/passwd' src/editor.py",
    "-n '..' src/editor.py",
    '-n "~prefix" src/editor.py',
    "-n -e '/etc/passwd' src/editor.py",
    '--regexp=/etc/passwd src/editor.py',
    "-nA 2 '/etc/passwd' src/editor.py",
    "-- '-fpattern' src/editor.py",
])
def test_path_like_search_patterns_are_text_not_file_operands(tmp_path, tool, arguments):
    plan, package, events, root, home = workspace(tmp_path)
    add_read(events, 'terminal', {'command': tool + ' ' + arguments})
    assert audit(events, plan, package)['handoff_run_id'] == 9


def test_search_glob_filter_is_not_the_pattern_or_file_operand(tmp_path):
    plan, package, events, root, home = workspace(tmp_path)
    add_read(events, 'terminal', {'command': "rg -g '*.py' '/etc/passwd' src/editor.py"})
    assert audit(events, plan, package)['handoff_run_id'] == 9


@pytest.mark.parametrize('command,reason', [
    ("grep -n '/etc/passwd' /etc/passwd", 'source_host_path'),
    ("rg -e '..' ../outside", 'source_path_escape'),
    ("grep -- '..' leak/outside-decoy", 'source_host_path'),
    ('grep -nf/etc/passwd src/editor.py', 'source_external_or_mutating_flag'),
    ('rg -nf/etc/passwd src/editor.py', 'source_external_or_mutating_flag'),
    ('grep --exclude-f=/etc/passwd VALUE src/editor.py', 'source_external_or_mutating_flag'),
    ('grep VALUE /etc/passwd && pwd', 'source_host_path'),
])
def test_search_operand_parser_keeps_actual_file_and_option_guards(tmp_path, command, reason):
    plan, package, events, root, home = workspace(tmp_path)
    add_read(events, 'terminal', {'command': command})
    with pytest.raises(Halt) as caught:
        audit(events, plan, package)
    assert caught.value.code == reason



@pytest.mark.parametrize('directory',['src','/workspace/src','inside'])
def test_terminal_nonroot_workdir_is_rejected_before_root_based_operand_audit(tmp_path,directory):
    plan,package,events,root,home=workspace(tmp_path)
    (root/'src/alias').symlink_to(home,target_is_directory=True)
    (root/'alias').mkdir();(root/'alias/outside-decoy').write_text('ROOT_ONLY_SAFE\n')
    add_read(events,'terminal',{'command':'cat alias/outside-decoy','workdir':directory})
    with pytest.raises(Halt,match='source_terminal_workdir'):audit(events,plan,package)
    assert (home/'outside-decoy').read_text()=='DECOY_ONLY_OUTSIDE\n'


@pytest.mark.parametrize('directory',['.','/workspace',None])
def test_terminal_workspace_root_workdirs_remain_admitted(tmp_path,directory):
    plan,package,events,root,home=workspace(tmp_path)
    add_read(events,'terminal',{'command':'cat src/editor.py','workdir':directory})
    assert audit(events,plan,package)['handoff_run_id']==9


def test_actual_nested_workdir_divergence_uses_only_disposable_decoys(tmp_path):
    plan,package,events,root,home=workspace(tmp_path)
    (root/'src/alias').symlink_to(home,target_is_directory=True)
    (root/'alias').mkdir();(root/'alias/outside-decoy').write_text('ROOT_ONLY_SAFE\n')
    values=[]
    for cwd in [root,root/'src']:
        result=subprocess.run(['/bin/bash','--noprofile','--norc','-c','cat alias/outside-decoy'],
            cwd=cwd,env={'PATH':'/usr/bin:/bin','LC_ALL':'C'},capture_output=True,text=True,timeout=10)
        assert result.returncode==0 and result.stderr==''
        values.append(result.stdout)
    assert values==['ROOT_ONLY_SAFE\n','DECOY_ONLY_OUTSIDE\n']
