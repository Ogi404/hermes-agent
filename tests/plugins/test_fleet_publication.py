"""Publication consumer against real disposable native gates and ledger.

Verification/commit/review and remote GitHub effects are explicit boundary
fixtures, not live publication or actual application-verification evidence.
"""
import copy
import importlib.util

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_human_gate import decide_gate
from plugins.fleet_lifecycle.controller import Ledger
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_lifecycle_controller import native_lifecycle as native_lifecycle, native_builder_handoff


def module():
    assert importlib.util.find_spec('plugins.fleet_lifecycle.publication') is not None, 'missing reusable gated publication consumer'
    from plugins.fleet_lifecycle import publication
    return publication


@pytest.fixture
def ready(native_lifecycle, tmp_path):
    controller, backend, task_id, auth = native_lifecycle
    controller.admit()
    native_builder_handoff(task_id)
    while controller.tick()['stage'] != 'awaiting_push': pass
    with Ledger(controller.plan.data['state_root']) as ledger:
        registered = ledger.load(controller.plan.digest)
        # The base fixture fakes reviewer output. Make this boundary explicit
        # and complete; no actual model review or source commit is claimed.
        for phase in ['precommit_review', 'exact_review']:
            registered[phase].update(phase=phase, base=controller.plan.data['base'],
                head=registered['head'] if phase == 'exact_review' else controller.plan.data['base'],
                diff_hash=registered['snapshot']['diff_hash'], manifest_hash=registered['snapshot']['manifest_hash'])
        ledger.save(controller.plan.digest, registered)
    state = {'stage': 'awaiting_publication', 'intent': None, 'board': 'default', 'task_id': task_id,
             'flow_key': 'a'*64, 'held_scope': {'plan_hash': controller.plan.digest}}
    root = tmp_path / 'publication-flow'; root.mkdir(mode=0o700)
    recipe = {'schema': 1, 'repository': 'example/controller', 'target_branch': 'main',
              'gh_binary': '/fixture/gh', 'gh_sha256': 'b'*64}
    class Remote:
        effects = []
        branch = None
        pr = None
        lose_push_reply = False
        lose_create_reply = False
        def __init__(self, plan, runtime, recipe):
            self.plan = plan
        def inspect_source(self, registered):
            assert registered['stage'] == 'awaiting_push'
            return {'target': controller.plan.data['base'], 'branch': self.branch}
        def push(self, head):
            self.effects.append('push'); self.branch = head
            if self.lose_push_reply: raise OSError('fixture lost push reply')
        def find_pr(self): return copy.deepcopy(self.pr)
        def create_pr(self, head, body):
            self.effects.append('create_draft')
            self.pr = {'url': 'https://github.com/example/controller/pull/2', 'head': head,
                       'base': controller.plan.data['base'], 'target_branch': 'main', 'draft': True,
                       'files': controller.plan.data['candidate_paths'], 'body': body}
            if self.lose_create_reply: raise OSError('fixture lost PR reply')
            return copy.deepcopy(self.pr)
        def verify_pr(self, pr, head, body):
            assert pr == self.pr and pr['head'] == head and pr['draft'] is True and pr['body'] == body
            return copy.deepcopy(pr)
    remote = Remote(controller.plan, backend, recipe)
    return controller, backend, state, root, recipe, remote


def approve(controller):
    with kbc.connect() as conn:
        decide_gate(conn, controller.plan.data['task_id'], stage='push', decision='approve',
                    sha='f'*40, actor='UOWNER', platform='slack')


def step(ready):
    controller, backend, state, root, recipe, remote = ready
    with Ledger(root) as ledger:
        ledger.save(state['flow_key'], state)
        module().validate_recipe(recipe)
        module().registered_source(controller.plan)
        out = module().publication_step(ledger, state, controller.plan, backend, recipe,
                                         publisher_factory=lambda *args: remote)
        assert out['stage'] != 'halted', out.get('reason')
        return out


def test_publication_waits_without_authenticated_push_authority(ready):
    out = step(ready)
    assert out['stage'] == 'awaiting_publication' and ready[-1].effects == []


def test_publication_reserves_once_pushes_then_creates_verified_draft_and_separate_ready_gate(ready):
    controller, backend, state, root, recipe, remote = ready
    approve(controller)
    for _ in range(4):
        out = step(ready)
        if out['stage'] == 'awaiting_ready': break
    assert out['stage'] == 'awaiting_ready' and remote.effects == ['push', 'create_draft']
    with kbc.connect() as conn:
        from hermes_cli.kanban_human_gate import latest_gate
        observed = latest_gate(conn, state['task_id'], 'ready')
        spent = conn.execute('SELECT * FROM task_events WHERE task_id=? AND kind=?',
                             (state['task_id'], 'fleet_publication_consumed')).fetchall()
    assert len(spent) == 1 and observed['request']['sha'] == 'f'*40
    assert observed['request']['pr_url'] == remote.pr['url'] and observed['decision'] is None
    assert step(ready)['stage'] == 'awaiting_ready' and remote.effects == ['push', 'create_draft']


def test_publication_reconciles_lost_ready_request_reply_without_requesting_again(ready, monkeypatch):
    controller, backend, state, root, recipe, remote = ready
    approve(controller)
    for _ in range(3): step(ready)
    assert state['stage'] == 'publication_ready'
    from hermes_cli import kanban_human_gate as gates
    original = gates.request_gate
    requests = []
    def lost_reply(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs.get('stage') == 'ready':
            requests.append(result[0])
            raise OSError('fixture lost committed READY request reply')
        return result
    monkeypatch.setattr(gates, 'request_gate', lost_reply)
    assert step(ready)['stage'] == 'publication_ready'
    out = step(ready)
    assert out['stage'] == 'awaiting_ready' and len(requests) == 1
    assert state['publication']['ready_request_event'] == requests[0]
    assert remote.effects == ['push', 'create_draft']


def test_publication_rechecks_native_reservation_before_resuming_remote_effects(ready):
    controller, backend, state, root, recipe, remote = ready
    approve(controller)
    assert step(ready)['stage'] == 'publication_push'
    state['publication']['consumption_event'] += 10000
    with Ledger(root) as ledger:
        out = module().publication_step(ledger, state, controller.plan, backend, recipe,
                                        publisher_factory=lambda *args: remote)
    assert out['stage'] == 'halted' and out['reason'] == 'publication_consumption_changed'
    assert remote.effects == []


@pytest.mark.parametrize('failure', ['push_reply', 'create_reply'])
def test_publication_recovers_remote_readback_without_repeating_uncertain_effect(ready, failure):
    controller, backend, state, root, recipe, remote = ready
    approve(controller)
    remote.lose_push_reply = failure == 'push_reply'
    remote.lose_create_reply = failure == 'create_reply'
    for _ in range(6):
        out = step(ready)
        if out['stage'] == 'awaiting_ready': break
    assert out['stage'] == 'awaiting_ready' and remote.effects == ['push', 'create_draft']



def consumption_rows(controller):
    from plugins.fleet_lifecycle.controller import Native
    with Native(controller.plan).connect() as conn:
        return [dict(row) for row in conn.execute(
            'SELECT * FROM task_events WHERE kind=? AND task_id=? ORDER BY id',
            (module().KIND, controller.plan.data['task_id'])).fetchall()]


@pytest.mark.parametrize('fault', ['lost_reply', 'process_loss', 'flow_save'])
def test_publication_adopts_exact_committed_consumption_after_restart(ready, monkeypatch, fault):
    controller, backend, state, root, recipe, remote = ready
    approve(controller)
    assert consumption_rows(controller) == []
    from plugins.fleet_lifecycle.controller import Native
    with Native(controller.plan).connect() as conn:
        before_task = dict(Native(controller.plan).task(conn, True))
    class ProcessLoss(BaseException): pass
    consume = module().consume
    save = Ledger.save
    committed = []
    def lose_consumption_reply(*args, **kwargs):
        event = consume(*args, **kwargs)
        committed.append(event)
        assert consumption_rows(controller)[0]['id'] == event
        if fault == 'lost_reply': raise OSError('fixture committed consumption reply lost')
        if fault == 'process_loss': raise ProcessLoss()
        return event
    def lose_flow_save(self, key, value):
        if fault == 'flow_save' and value['stage'] == 'publication_push':
            assert committed and len(consumption_rows(controller)) == 1
            raise ProcessLoss()
        return save(self, key, value)
    with monkeypatch.context() as m:
        m.setattr(module(), 'consume', lose_consumption_reply)
        m.setattr(Ledger, 'save', lose_flow_save)
        if fault == 'lost_reply':
            assert step(ready)['stage'] == 'awaiting_publication'
        else:
            with pytest.raises(ProcessLoss): step(ready)
    assert len(committed) == 1 and remote.effects == []
    before_events = consumption_rows(controller)
    with Ledger(root) as ledger: restarted = ledger.load(state['flow_key'])
    assert restarted['stage'] == 'awaiting_publication'
    assert restarted['intent'] == 'consume_publication' and 'publication' not in restarted
    restarted_ready = (controller, backend, restarted, root, recipe, remote)
    assert step(restarted_ready)['stage'] == 'publication_push'
    assert restarted['publication']['consumption_event'] == committed[0]
    assert restarted['intent'] is None and remote.effects == []
    assert consumption_rows(controller) == before_events
    with Native(controller.plan).connect() as conn:
        assert dict(Native(controller.plan).task(conn, True)) == before_task
    with Ledger(root) as ledger: assert ledger.load(state['flow_key']) == restarted


@pytest.mark.parametrize('change', ['missing_intent', 'other_intent', 'recipe', 'payload', 'duplicate', 'decision'])
def test_publication_consumption_recovery_rejects_unowned_or_changed_reservation(ready, monkeypatch, change):
    controller, backend, state, root, recipe, remote = ready
    approve(controller)
    original = module().consume
    def lost_reply(*args, **kwargs):
        event = original(*args, **kwargs)
        assert consumption_rows(controller)[0]['id'] == event
        raise OSError('fixture committed consumption reply lost')
    with monkeypatch.context() as m:
        m.setattr(module(), 'consume', lost_reply)
        assert step(ready)['stage'] == 'awaiting_publication'
    with Ledger(root) as ledger: restarted = ledger.load(state['flow_key'])
    assert restarted['intent'] == 'consume_publication'
    from plugins.fleet_lifecycle.controller import Native, canonical, strict_json
    if change == 'missing_intent': restarted['intent'] = None
    elif change == 'other_intent': restarted['intent'] = 'unowned_action'
    elif change == 'recipe': recipe = {**recipe, 'target_branch': 'other'}
    else:
        with Native(controller.plan).connect(True) as conn:
            if change == 'decision':
                row = conn.execute('SELECT id,payload FROM task_events WHERE task_id=? AND kind=? ORDER BY id DESC LIMIT 1',
                                   (state['task_id'], 'gate_decided')).fetchone()
                payload = strict_json(row['payload'])
                assert payload['stage'] == 'push' and payload['decision'] == 'approve'
                payload['decision'] = 'reject'
                conn.execute('UPDATE task_events SET payload=? WHERE id=?',
                             (canonical(payload).decode(), row['id']))
            else:
                row = consumption_rows(controller)[0]
                payload = strict_json(row['payload'])
                if change == 'payload':
                    payload['plan_hash'] = 'c'*64
                    conn.execute('UPDATE task_events SET payload=? WHERE id=?',
                                 (canonical(payload).decode(), row['id']))
                else:
                    from hermes_cli import kanban_db as kb
                    kb._append_event(conn, state['task_id'], module().KIND, payload)
            conn.commit()
    before = consumption_rows(controller)
    with Ledger(root) as ledger:
        ledger.save(restarted['flow_key'], restarted)
        out = module().publication_step(ledger, restarted, controller.plan, backend, recipe,
                                       publisher_factory=lambda *args: remote)
    assert out['stage'] == 'halted'
    assert out['reason'] == ('publication_rejected' if change == 'decision' else
                             'publication_consumption_ambiguous' if change == 'other_intent' else
                             'publication_already_consumed')
    assert consumption_rows(controller) == before and remote.effects == []
