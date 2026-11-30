"""READY-authority tracer against actual disposable native gates.

Drafted outside the review-frozen checkout. Publication/verification/reviewer
and remote transport boundaries come from the explicitly labelled fixture;
this does not establish actual GitHub readiness or an operational release.
"""
import copy
import importlib.util

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_human_gate import decide_gate
from plugins.fleet_lifecycle.controller import Ledger
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_lifecycle_controller import native_lifecycle, native_builder_handoff
from tests.plugins.test_fleet_publication import ready as ready, approve, step


def module():
    assert importlib.util.find_spec('plugins.fleet_lifecycle.ready') is not None, 'missing reusable authenticated READY consumer'
    from plugins.fleet_lifecycle import ready as consumer
    return consumer


def prepared(ready):
    approve(ready[0])
    for _ in range(4): step(ready)
    assert ready[2]['stage'] == 'awaiting_ready'
    return ready


def tick(bundle):
    controller, backend, state, root, recipe, remote = bundle
    with Ledger(root) as ledger:
        return module().ready_step(ledger, state, controller.plan, backend, recipe,
                                   publisher_factory=lambda *args: remote)


def test_ready_waits_for_its_own_authenticated_decision(ready):
    bundle = prepared(ready)
    out = tick(bundle)
    assert out['stage'] == 'awaiting_ready'
    assert bundle[-1].effects == ['push', 'create_draft']
    with kbc.connect() as conn:
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',
            (bundle[2]['task_id'], 'fleet_ready_consumed')).fetchone()[0] == 0


def test_ready_consumes_exact_native_decision_before_any_new_remote_effect(ready):
    bundle = prepared(ready)
    controller, backend, state, root, recipe, remote = bundle
    with kbc.connect() as conn:
        decide_gate(conn, state['task_id'], stage='ready', decision='approve',
                    sha='f'*40, actor='UOWNER', platform='slack')
    out = tick(bundle)
    assert out['stage'] == 'ready_apply' and remote.effects == ['push', 'create_draft']
    with kbc.connect() as conn:
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',
            (state['task_id'], 'fleet_ready_consumed')).fetchone()[0] == 1


def ready_effect_boundary(bundle, monkeypatch, *, lose_reply=False):
    controller, backend, state, root, recipe, remote = bundle
    remote.pr.update(head_branch=controller.plan.data['branch'], state='open')
    def verify(pr, head, body, *, draft=True):
        observed = remote.pr
        assert observed['url'] == pr['url'] and observed['head'] == head
        assert observed['base'] == controller.plan.data['base'] and observed['state'] == 'open'
        assert observed['head_branch'] == controller.plan.data['branch']
        assert observed['files'] == controller.plan.data['candidate_paths']
        assert observed['body'] == body and observed['draft'] is draft
        return copy.deepcopy(observed)
    def mark_ready(pr, head, body):
        verify(pr, head, body)
        remote.effects.append('ready')
        remote.pr['draft'] = False
        if lose_reply: raise OSError('fixture lost READY mutation reply')
    monkeypatch.setattr(remote, 'verify_pr', verify)
    monkeypatch.setattr(remote, 'mark_ready', mark_ready, raising=False)


@pytest.mark.parametrize('lose_reply', [False, True])
def test_ready_marks_reviewed_draft_once_then_stops_before_merge_authority(ready, monkeypatch, lose_reply):
    bundle = prepared(ready)
    controller, backend, state, root, recipe, remote = bundle
    ready_effect_boundary(bundle, monkeypatch, lose_reply=lose_reply)
    with kbc.connect() as conn:
        decide_gate(conn, state['task_id'], stage='ready', decision='approve',
                    sha='f'*40, actor='UOWNER', platform='slack')
    assert tick(bundle)['stage'] == 'ready_apply'
    for _ in range(2):
        out = tick(bundle)
        if out['stage'] == 'prepare_merge': break
    assert out['stage'] == 'prepare_merge'
    assert remote.effects == ['push', 'create_draft', 'ready'] and remote.pr['draft'] is False
    assert tick(bundle)['stage'] == 'prepare_merge' and remote.effects.count('ready') == 1
    with kbc.connect() as conn:
        from hermes_cli.kanban_human_gate import latest_gate
        assert latest_gate(conn, state['task_id'], 'merge') is None
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',
            (state['task_id'], 'fleet_ready_consumed')).fetchone()[0] == 1


def test_ready_recovers_committed_reservation_after_lost_reply_without_reconsuming(ready, monkeypatch):
    bundle = prepared(ready)
    controller, backend, state, root, recipe, remote = bundle
    ready_effect_boundary(bundle, monkeypatch)
    with kbc.connect() as conn:
        decide_gate(conn, state['task_id'], stage='ready', decision='approve',
                    sha='f'*40, actor='UOWNER', platform='slack')
    owner = module()
    original = owner.consume
    replies = []
    def lost_reply(*args, **kwargs):
        event = original(*args, **kwargs)
        if not replies:
            replies.append(event)
            raise OSError('fixture lost committed native reservation reply')
        return event
    monkeypatch.setattr(owner, 'consume', lost_reply)
    assert tick(bundle)['stage'] == 'awaiting_ready' and state['intent'] == 'consume_ready'
    assert remote.effects == ['push', 'create_draft']
    assert tick(bundle)['stage'] == 'ready_apply'
    assert tick(bundle)['stage'] == 'prepare_merge'
    assert state['ready']['consumption_event'] == replies[0]
    with kbc.connect() as conn:
        assert conn.execute('SELECT count(*) FROM task_events WHERE task_id=? AND kind=?',
            (state['task_id'], 'fleet_ready_consumed')).fetchone()[0] == 1
    assert remote.effects == ['push', 'create_draft', 'ready']


@pytest.mark.parametrize('tamper', ['missing_owned_intent', 'changed_native_payload'])
def test_ready_does_not_adopt_a_reservation_without_its_exact_owned_intent(ready, monkeypatch, tamper):
    bundle = prepared(ready)
    controller, backend, state, root, recipe, remote = bundle
    ready_effect_boundary(bundle, monkeypatch)
    with kbc.connect() as conn:
        decide_gate(conn, state['task_id'], stage='ready', decision='approve',
                    sha='f'*40, actor='UOWNER', platform='slack')
    original = module().consume
    def lost_reply(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError('fixture lost committed native reservation reply')
    monkeypatch.setattr(module(), 'consume', lost_reply)
    assert tick(bundle)['stage'] == 'awaiting_ready'
    monkeypatch.setattr(module(), 'consume', original)
    if tamper == 'missing_owned_intent': state['intent'] = None
    else:
        import json
        with kbc.connect() as conn:
            row = conn.execute('SELECT id,payload FROM task_events WHERE task_id=? AND kind=?',
                (state['task_id'], 'fleet_ready_consumed')).fetchone()
            payload = json.loads(row['payload']); payload['head'] = '0'*40
            conn.execute('UPDATE task_events SET payload=? WHERE id=?', (json.dumps(payload), row['id']))
            conn.commit()
    out = tick(bundle)
    assert out['stage'] == 'halted' and out['reason'] == 'ready_already_consumed'
    assert remote.effects == ['push', 'create_draft']


def test_ready_rechecks_consumed_native_authority_before_remote_mutation(ready, monkeypatch):
    bundle = prepared(ready)
    controller, backend, state, root, recipe, remote = bundle
    ready_effect_boundary(bundle, monkeypatch)
    with kbc.connect() as conn:
        decide_gate(conn, state['task_id'], stage='ready', decision='approve',
                    sha='f'*40, actor='UOWNER', platform='slack')
    assert tick(bundle)['stage'] == 'ready_apply'
    state['ready']['consumption_event'] += 10000
    out = tick(bundle)
    assert out['stage'] == 'halted' and out['reason'] == 'ready_consumption_changed'
    assert remote.effects == ['push', 'create_draft']


@pytest.mark.parametrize('actor,platform', [('UOTHER', 'slack'), ('UOWNER', 'cli')])
def test_ready_rejects_nonowner_or_non_slack_decision_without_effect(ready, actor, platform):
    bundle = prepared(ready)
    with kbc.connect() as conn:
        decide_gate(conn, bundle[2]['task_id'], stage='ready', decision='approve',
                    sha='f'*40, actor=actor, platform=platform)
    out = tick(bundle)
    assert out['stage'] == 'halted' and out['reason'] == 'ready_approval_invalid'
    assert bundle[-1].effects == ['push', 'create_draft']
