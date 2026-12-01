"""Public native handoff -> Controller -> publication -> READY continuation.

Worker/process/scope, verification, independent-review output and remote Git/
gh effects are explicit doubles. Local Git capture/commit, native schemas,
gates, ledgers, dispatch handlers and gh parsing/validation remain real.
This proves integration only, not real model work, application checks or delivery.
"""
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli.kanban_human_gate import decide_gate
from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Ledger, Native
from plugins.fleet_lifecycle.runtime import Runtime, Git
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import base_held as base_held, declared_execution
from tests.plugins.test_fleet_source_session import held as source_held
from tests.plugins.test_fleet_source_session_supervision import running as running, finish_native


@pytest.fixture
def held(base_held):
    raw = source_held.__wrapped__(base_held)
    binary = Path(raw[0]['installation']['profiles']['director']['home']) / 'fixture-gh'
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_bytes(b'#!/bin/sh\nexit 0\n'); binary.chmod(0o700)
    raw[0]['projects'][0]['release'] = {'schema': 1, 'repository': 'example/controller',
        'target_branch': 'main', 'gh_binary': str(binary),
        'gh_sha256': hashlib.sha256(binary.read_bytes()).hexdigest()}
    return raw


def remote_boundary(plan, monkeypatch):
    world = {'branch': None, 'pr': None, 'effects': []}
    original = Git.call
    def git_call(self, *args, **kwargs):
        if args[:2] == ('remote', 'get-url'): return b'https://github.com/example/controller.git\n'
        if args[0] == 'ls-remote':
            value = plan.data['base'] + '\trefs/heads/main\n'
            if world['branch']: value += world['branch'] + '\trefs/heads/' + plan.data['branch'] + '\n'
            return value.encode()
        if args[0] == 'push':
            head = original(self, 'rev-parse', 'HEAD').decode().strip()
            assert args == ('push', 'origin', head + ':refs/heads/' + plan.data['branch'])
            world['branch'] = head; world['effects'].append('push'); return b''
        assert args[0] not in {'fetch', 'pull', 'clone'}, 'unexpected network Git operation'
        return original(self, *args, **kwargs)
    monkeypatch.setattr(Git, 'call', git_call)
    def gh(argv, **kwargs):
        args = argv[1:]
        if args[:2] == ['pr', 'list']: value = [] if world['pr'] is None else [{'number': 2}]
        elif args[:2] == ['pr', 'create']:
            assert '--draft' in args
            world['effects'].append('create_draft')
            world['pr'] = {'number': 2, 'html_url': 'https://github.com/example/controller/pull/2',
                'state': 'open', 'draft': True, 'body': args[args.index('--body') + 1],
                'head': {'sha': world['branch'], 'ref': plan.data['branch']},
                'base': {'sha': plan.data['base'], 'ref': 'main'}}
            return SimpleNamespace(returncode=0, stdout=b'https://github.com/example/controller/pull/2\n', stderr=b'')
        elif args[:2] == ['pr', 'ready']:
            assert args == ['pr', 'ready', '2', '--repo', 'example/controller']
            world['effects'].append('ready'); world['pr']['draft'] = False
            return SimpleNamespace(returncode=0, stdout=b'', stderr=b'')
        elif args[0] == 'api' and '/files?' in args[1]: value = [{'filename': x} for x in plan.data['candidate_paths']]
        elif args[0] == 'api': value = copy.deepcopy(world['pr'])
        else: raise AssertionError(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps(value).encode(), stderr=b'')
    from plugins.fleet_lifecycle import publication_github
    monkeypatch.setattr(publication_github, 'subprocess', SimpleNamespace(run=gh))
    return world


def complete_ready(running, prepared, monkeypatch, driver='direct', publication_restart=None, ready_restart=None, controller_restart=None):
    plan, state, saved = running
    policy, runtime = prepared[0], prepared[3]
    world = remote_boundary(plan, monkeypatch)
    for name in plan.data['candidate_paths']:
        p = Path(plan.data['workspace']) / name
        p.parent.mkdir(parents=True, exist_ok=True); p.write_text('VALUE = 2\n')
    finish_native(plan, state)
    root = Path(policy['installation']['profiles']['director']['home']) / 'fleet-flows'
    with Ledger(root) as ledger: ledger.save(state['flow_key'], state)
    from plugins.fleet_lifecycle import source_session
    monkeypatch.setattr(source_session, 'scope_finished', lambda *args: True)
    for name in ['snapshot', 'unchanged', 'identity']:
        monkeypatch.setattr(runtime, name, getattr(Runtime, name), raising=False)
    def action(self, phase, registered, native):
        if phase == 'verify': return [{'boundary_double': 'NOT_ACTUAL_PROJECT_VERIFICATION'}]
        if phase in {'precommit_review', 'exact_review'}:
            return {'verdict': 'APPROVE', 'findings': [], 'phase': phase, 'base': plan.data['base'],
                'head': plan.data['base'] if phase == 'precommit_review' else registered['head'],
                'diff_hash': registered['snapshot']['diff_hash'],
                'manifest_hash': registered['snapshot']['manifest_hash']}
        return Runtime.action(self, phase, registered, native)
    monkeypatch.setattr(runtime, 'action', action, raising=False)
    actual_tick = flow.tick_flow
    def tick():
        out = actual_tick(policy, state['task_id'], board='default', runtime_factory=runtime)
        assert out['stage'] != 'halted', json.dumps(out, sort_keys=True)
        return out
    if controller_restart is not None:
        controller_restart(tick, root, state, plan, world)
    for _ in range(12):
        out = tick()
        if out['stage'] == 'awaiting_publication': break
    assert out['stage'] == 'awaiting_publication', out
    with Ledger(plan.data['state_root']) as ledger: registered = ledger.load(plan.digest)
    with Native(plan).connect(True) as conn:
        decide_gate(conn, state['task_id'], stage='push', decision='approve', sha=registered['head'],
                    actor=plan.data['gate']['actor'], platform='slack')
    if publication_restart is not None:
        publication_restart(tick, root, state, plan, world)
    for _ in range(5):
        out = tick()
        if out['stage'] == 'awaiting_ready': break
    assert out['stage'] == 'awaiting_ready' and world['effects'] == ['push', 'create_draft']
    for _ in range(2): assert tick()['stage'] == 'awaiting_ready'
    assert world['effects'] == ['push', 'create_draft']
    with Native(plan).connect(True) as conn:
        decide_gate(conn, state['task_id'], stage='ready', decision='approve', sha=registered['head'],
                    actor=plan.data['gate']['actor'], platform='slack')
    if ready_restart is not None:
        ready_restart(tick, root, state, plan, world)
    if driver == 'recurring':
        def recurring_tick(policy, task_id, *, board):
            return actual_tick(policy, task_id, board=board, runtime_factory=runtime)
        monkeypatch.setattr(flow, 'tick_flow', recurring_tick)
    with Ledger(root) as ledger:
        out = flow.public_state(ledger.load(state['flow_key']))
    for _ in range(3):
        if out['stage'] == 'prepare_merge': break
        if driver == 'recurring':
            from plugins.fleet_lifecycle.flow_worker import worker_pass
            result = worker_pass(policy, max_steps=1)
            assert result['steps'] == 1, result
            out = result['flows'][0]
        else: out = tick()
        if out['stage'] == 'prepare_merge': break
    assert out['stage'] == 'prepare_merge', out
    assert world['effects'] == ['push', 'create_draft', 'ready'] and world['pr']['draft'] is False
    with Ledger(root) as ledger: current = ledger.load(state['flow_key'])
    return policy, plan, current, runtime, world, tick


@pytest.mark.parametrize('driver', ['direct', 'recurring'])
def test_public_flow_continues_after_ready_approval_without_new_merge_authority(running, prepared, monkeypatch, driver):
    policy, plan, state, runtime, world, tick = complete_ready(running, prepared, monkeypatch, driver)
    assert tick()['stage'] == 'prepare_merge'
    with Native(plan).connect() as conn:
        from hermes_cli.kanban_human_gate import latest_gate
        assert latest_gate(conn, state['task_id'], 'merge') is None



def test_public_tick_preserves_committed_publication_intent_on_signal(running, prepared, monkeypatch):
    from plugins.fleet_lifecycle import publication
    from plugins.fleet_lifecycle.controller import Halt
    original = publication.consume
    committed = []
    def restart(tick, root, state, plan, world):
        def interrupted(*args, **kwargs):
            event = original(*args, **kwargs)
            with Native(plan).connect() as conn:
                row = conn.execute('SELECT task_id,kind FROM task_events WHERE id=?', (event,)).fetchone()
            assert row['task_id'] == state['task_id'] and row['kind'] == publication.KIND
            committed.append(event)
            raise Halt('interrupted_action')
        with monkeypatch.context() as m:
            m.setattr(publication, 'consume', interrupted)
            with pytest.raises(Halt, match='interrupted_action'): tick()
        with Ledger(root) as ledger: saved = ledger.load(state['flow_key'])
        assert saved['stage'] == 'awaiting_publication' and saved['intent'] == 'consume_publication'
        assert 'publication' not in saved and world['effects'] == [] and len(committed) == 1
    policy, plan, state, runtime, world, tick = complete_ready(
        running, prepared, monkeypatch, publication_restart=restart)
    with Native(plan).connect() as conn:
        rows = conn.execute('SELECT id FROM task_events WHERE task_id=? AND kind=?',
                            (state['task_id'], publication.KIND)).fetchall()
    assert [row['id'] for row in rows] == committed
    assert state['publication']['consumption_event'] == committed[0]
    assert world['effects'] == ['push', 'create_draft', 'ready']


def interrupt_committed_consumption(monkeypatch, module, name, advance, root, state, plan, world, stage, intent):
    """Inject only after the actual native transaction is independently visible."""
    from plugins.fleet_lifecycle.controller import Halt
    original = getattr(module, name)
    effects = list(world['effects'])
    with Native(plan).connect() as conn:
        runs = [dict(x) for x in conn.execute('SELECT * FROM task_runs WHERE task_id=?', (state['task_id'],))]
    committed = []
    def interrupted(*args, **kwargs):
        event = original(*args, **kwargs)
        with Native(plan).connect() as conn:
            row = conn.execute('SELECT task_id,kind FROM task_events WHERE id=?', (event,)).fetchone()
        assert row['task_id'] == state['task_id'] and row['kind'] == module.KIND
        committed.append(event)
        raise Halt('interrupted_action')
    with monkeypatch.context() as m:
        m.setattr(module, name, interrupted)
        with pytest.raises(Halt, match='interrupted_action'):
            advance()
    with Ledger(root) as ledger:
        saved = ledger.load(state['flow_key'])
    assert saved['stage'] == stage and saved['intent'] == intent
    assert len(committed) == 1 and world['effects'] == effects
    with Native(plan).connect() as conn:
        events = conn.execute('SELECT id FROM task_events WHERE task_id=? AND kind=?',
                             (state['task_id'], module.KIND)).fetchall()
        assert [row['id'] for row in events] == committed
        assert [dict(x) for x in conn.execute('SELECT * FROM task_runs WHERE task_id=?', (state['task_id'],))] == runs
    return committed[0]


@pytest.mark.parametrize('driver', ['direct', 'recurring'])
def test_public_ready_signal_preserves_consumed_gate_and_resumes_once(running, prepared, monkeypatch, driver):
    from plugins.fleet_lifecycle import ready
    committed = []
    def restart(tick, root, state, plan, world):
        actual = flow.tick_flow
        def advance():
            if driver == 'direct': return tick()
            from plugins.fleet_lifecycle.flow_worker import worker_pass
            result = worker_pass(prepared[0], max_steps=1)
            assert result['steps'] == 1
            return result['flows'][0]
        with monkeypatch.context() as m:
            if driver == 'recurring':
                m.setattr(flow, 'tick_flow', lambda policy,task_id,*,board:
                    actual(policy,task_id,board=board,runtime_factory=prepared[3]))
            committed.append(interrupt_committed_consumption(m, ready, 'consume', advance,
                root, state, plan, world, 'awaiting_ready', 'consume_ready'))
    policy, plan, state, runtime, world, tick = complete_ready(
        running, prepared, monkeypatch, driver=driver, ready_restart=restart)
    assert state['ready']['consumption_event'] == committed[0]
    assert world['effects'] == ['push', 'create_draft', 'ready']
    with Native(plan).connect() as conn:
        events = conn.execute('SELECT id FROM task_events WHERE task_id=? AND kind=?',
                             (state['task_id'], ready.KIND)).fetchall()
    assert [row['id'] for row in events] == committed


@pytest.mark.parametrize('phase', ['commit', 'request_push'])
@pytest.mark.parametrize('boundary', ['effect', 'action_return', 'result_journal'])
@pytest.mark.parametrize('driver', ['direct', 'recurring'])
def test_public_controller_committed_effect_recovery_never_repeats_action(running, prepared, monkeypatch, phase, boundary, driver):
    from plugins.fleet_lifecycle.controller import Halt
    from hermes_cli.kanban_human_gate import latest_gate
    calls = []
    def restart(tick, root, state, plan, world):
        runtime = prepared[3]
        for _ in range(12):
            with Ledger(plan.data['state_root']) as ledger:
                inner = ledger.load(plan.digest)
            if inner['stage'] == phase: break
            tick()
        assert inner['stage'] == phase
        original_action, original_git = runtime.action, Git.call
        original_push, original_save = Native.request_push, Ledger.save
        def action(self, current, registered, native):
            if current == phase: calls.append(current)
            value = original_action(self, current, registered, native)
            if current == phase and boundary == 'action_return': raise Halt('interrupted_action')
            return value
        def git(self, *args, **kwargs):
            value = original_git(self, *args, **kwargs)
            if (phase == 'commit' and boundary == 'effect' and
                    args[:3] == ('-c', 'core.autocrlf=false', 'commit')):
                assert original_git(self, 'rev-parse', 'HEAD').decode().strip() != plan.data['base']
                raise Halt('interrupted_action')
            return value
        def push(self, registered):
            event = original_push(self, registered)
            if phase == 'request_push' and boundary == 'effect':
                with self.connect() as conn:
                    assert latest_gate(conn, state['task_id'], 'push')['request_event_id'] == event
                raise Halt('interrupted_action')
            return event
        def save(self, key, value):
            result = original_save(self, key, value)
            receipt = value.get('observed_action_result')
            if key == plan.digest and boundary == 'result_journal' and isinstance(receipt, dict) and receipt.get('phase') == phase:
                raise Halt('interrupted_action')
            return result
        actual_tick = flow.tick_flow
        def advance():
            if driver == 'direct': return tick()
            from plugins.fleet_lifecycle.flow_worker import worker_pass
            result = worker_pass(prepared[0], max_steps=1)
            assert result['steps'] == 1
            return result['flows'][0]
        with monkeypatch.context() as m:
            m.setattr(runtime, 'action', action)
            m.setattr(Git, 'call', git)
            m.setattr(Native, 'request_push', push)
            m.setattr(Ledger, 'save', save)
            if driver == 'recurring':
                m.setattr(flow, 'tick_flow', lambda policy,task_id,*,board:
                    actual_tick(policy,task_id,board=board,runtime_factory=runtime))
            with pytest.raises(Halt, match='interrupted_action'): advance()
        with Ledger(root) as ledger: outer = ledger.load(state['flow_key'])
        with Ledger(plan.data['state_root']) as ledger: pending = ledger.load(plan.digest)
        assert outer['stage'] == 'continue_verification' and outer['intent'] == 'controller_tick'
        assert pending['stage'] == pending['intent'] == phase
        assert calls == [phase] and world['effects'] == []
        head = runtime(plan).git.call('rev-parse', 'HEAD').decode().strip()
        assert head != plan.data['base']
        with Native(plan).connect() as conn:
            prior_gate = latest_gate(conn, state['task_id'], 'push')
        assert (prior_gate is not None) == (phase == 'request_push')
        # Recovery must use the real Runtime observer, never the action double.
        with monkeypatch.context() as m:
            m.setattr(runtime, 'recover_action', Runtime.recover_action, raising=False)
            def forbidden(self, current, *args):
                if current == phase: raise AssertionError('committed action replayed')
                return original_action(self, current, *args)
            m.setattr(runtime, 'action', forbidden)
            tick()
        with Ledger(plan.data['state_root']) as ledger: recovered = ledger.load(plan.digest)
        assert recovered['stage'] == ('exact_review' if phase == 'commit' else 'awaiting_push')
        assert recovered['intent'] is None and 'observed_action_result' not in recovered
        assert recovered['head'] == head and calls == [phase]
        assert runtime(plan).git.call('rev-list', '--count', plan.data['base']+'..HEAD').strip() == b'1'
        if phase == 'request_push':
            assert recovered['gate_event'] == prior_gate['request_event_id']
            with Native(plan).connect() as conn:
                assert latest_gate(conn, state['task_id'], 'push') == prior_gate
        assert world['effects'] == []
    policy, plan, state, runtime, world, tick = complete_ready(
        running, prepared, monkeypatch, controller_restart=restart)
    assert world['effects'] == ['push', 'create_draft', 'ready']


@pytest.mark.parametrize('phase', ['commit', 'request_push', 'precommit_review'])
def test_public_controller_unconfirmed_action_halts_without_replay(running, prepared, monkeypatch, phase):
    from plugins.fleet_lifecycle.controller import Halt
    from hermes_cli.kanban_human_gate import latest_gate
    class CheckedStop(BaseException): pass
    calls = []
    def restart(tick, root, state, plan, world):
        runtime = prepared[3]
        for _ in range(12):
            with Ledger(plan.data['state_root']) as ledger: inner=ledger.load(plan.digest)
            if inner['stage'] == phase: break
            tick()
        assert inner['stage'] == phase
        original = runtime.action
        def interrupted(self, current, *args):
            if current == phase:
                calls.append(current)
                raise Halt('interrupted_action')
            return original(self, current, *args)
        with monkeypatch.context() as m:
            m.setattr(runtime, 'action', interrupted)
            with pytest.raises(Halt, match='interrupted_action'): tick()
        before = runtime(plan).git.call('rev-parse','HEAD')
        def forbidden(*args): raise AssertionError('unconfirmed action replayed')
        with monkeypatch.context() as m:
            m.setattr(runtime, 'action', forbidden)
            m.setattr(runtime, 'recover_action', Runtime.recover_action, raising=False)
            result=flow.tick_flow(prepared[0],state['task_id'],board='default',runtime_factory=runtime)
        assert result['stage']=='halted' and result['reason']=='interrupted_action'
        assert flow.tick_flow(prepared[0],state['task_id'],board='default',runtime_factory=runtime)==result
        with Ledger(plan.data['state_root']) as ledger: final=ledger.load(plan.digest)
        assert final['stage']=='halted' and final['intent'] is None
        assert final['attempts']==inner['attempts']+(['precommit_review'] if phase=='precommit_review' else [])
        assert calls==[phase] and runtime(plan).git.call('rev-parse','HEAD')==before
        with Native(plan).connect() as conn: assert latest_gate(conn,state['task_id'],'push') is None
        assert world['effects']==[]
        raise CheckedStop()
    with pytest.raises(CheckedStop):
        complete_ready(running,prepared,monkeypatch,controller_restart=restart)


@pytest.mark.parametrize('phase', ['commit', 'request_push'])
def test_public_controller_recovery_rejects_changed_committed_metadata(running, prepared, monkeypatch, phase):
    from plugins.fleet_lifecycle.controller import Halt, canonical
    from hermes_cli.kanban_human_gate import latest_gate
    class CheckedStop(BaseException): pass
    calls = []
    def restart(tick, root, state, plan, world):
        runtime = prepared[3]
        for _ in range(12):
            with Ledger(plan.data['state_root']) as ledger: inner=ledger.load(plan.digest)
            if inner['stage']==phase: break
            tick()
        assert inner['stage']==phase
        original=runtime.action
        def interrupted(self,current,*args):
            value=original(self,current,*args)
            if current==phase:
                calls.append(current)
                raise Halt('interrupted_action')
            return value
        with monkeypatch.context() as m:
            m.setattr(runtime,'action',interrupted)
            with pytest.raises(Halt,match='interrupted_action'):tick()
        if phase=='commit':
            path=Path(plan.data['workspace'])/plan.data['candidate_paths'][0]
            path.write_bytes(path.read_bytes()+b'# fixture artifact drift\n')
        else:
            with Native(plan).connect(True) as conn:
                gate=latest_gate(conn,state['task_id'],'push')
                changed=dict(gate['request']);changed['sha']='d'*40
                conn.execute('UPDATE task_events SET payload=? WHERE id=?',
                    (canonical(changed).decode(),gate['request_event_id']))
                conn.commit()
        with Native(plan).connect() as conn:
            before=[dict(x) for x in conn.execute('SELECT * FROM task_events WHERE task_id=? AND kind=?',
                (state['task_id'],'gate_requested'))]
        def forbidden(*args):raise AssertionError('changed effect replayed')
        with monkeypatch.context() as m:
            m.setattr(runtime,'action',forbidden)
            m.setattr(runtime,'recover_action',Runtime.recover_action,raising=False)
            result=flow.tick_flow(prepared[0],state['task_id'],board='default',runtime_factory=runtime)
        assert result['stage']=='halted' and result['reason']=='identity_drift'
        assert calls==[phase] and world['effects']==[]
        with Native(plan).connect() as conn:
            assert [dict(x) for x in conn.execute('SELECT * FROM task_events WHERE task_id=? AND kind=?',
                (state['task_id'],'gate_requested'))]==before
        raise CheckedStop()
    with pytest.raises(CheckedStop):complete_ready(running,prepared,monkeypatch,controller_restart=restart)


@pytest.mark.parametrize('effect',['push','ready'])
@pytest.mark.parametrize('driver',['direct','recurring'])
def test_public_transport_signal_reconciles_branch_and_ready_without_replay(running,prepared,monkeypatch,effect,driver):
    from plugins.fleet_lifecycle.controller import Halt
    from plugins.fleet_lifecycle.publication_github import GitHubPublication
    def restart(tick,root,state,plan,world):
        # Reach the actual external-effect stage, after native consumption.
        assert tick()['stage']==('publication_push' if effect=='push' else 'ready_apply')
        actual_tick=flow.tick_flow
        def advance():
            if driver=='direct':return tick()
            from plugins.fleet_lifecycle.flow_worker import worker_pass
            result=worker_pass(prepared[0],max_steps=1)
            assert result['steps']==1
            return result['flows'][0]
        original_git,original_run=Git.call,GitHubPublication._run
        def git(self,*args,**kwargs):
            value=original_git(self,*args,**kwargs)
            if effect=='push' and args[0]=='push':raise Halt('interrupted_action')
            return value
        def run(self,args,**kwargs):
            value=original_run(self,args,**kwargs)
            if effect=='ready' and args[:2]==['pr','ready']:raise Halt('interrupted_action')
            return value
        with monkeypatch.context() as outer:
            if driver=='recurring':
                outer.setattr(flow,'tick_flow',lambda policy,task_id,*,board:
                    actual_tick(policy,task_id,board=board,runtime_factory=prepared[3]))
            with monkeypatch.context() as inner:
                inner.setattr(Git,'call',git);inner.setattr(GitHubPublication,'_run',run)
                with pytest.raises(Halt,match='interrupted_action'):advance()
            with Ledger(root) as ledger:pending=ledger.load(state['flow_key'])
            assert (pending['stage'],pending['intent'])==(
                ('publication_push','publication_push') if effect=='push' else ('ready_apply','mark_ready'))
            effects=list(world['effects'])
            assert advance()['stage']==('publication_pr' if effect=='push' else 'prepare_merge')
            assert world['effects']==effects
    kw={'publication_restart':restart} if effect=='push' else {'ready_restart':restart}
    policy,plan,state,runtime,world,tick=complete_ready(running,prepared,monkeypatch,driver=driver,**kw)
    assert world['effects']==['push','create_draft','ready']
