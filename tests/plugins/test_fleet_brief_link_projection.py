"""Verified issue links survive the actual held-native projection boundary."""
import copy
from pathlib import Path

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_contract_guard import _extract_contract, _contract_hash
from plugins.fleet_lifecycle import brief
from plugins.fleet_lifecycle.held_brief import project_captured_brief
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_task_intake import source as source
from tests.plugins.test_fleet_held_brief import inputs as inputs
from tests.plugins.test_fleet_brief_issue_links import linked_inputs


def test_verified_links_project_once_without_rewriting_capture_or_source(source, inputs):
    policy, row, _proposal, _gate = source
    bp, message, calls, read_message, call, created, _reference = linked_inputs(inputs)
    bp['projects'][0]['slug'] = 'hermes-agent'
    receipt = brief.capture_brief(bp, 'hermes-agent', message['ts'], read_message, call)
    base, error = _extract_contract(row['body'])
    assert error is None
    before = {str(p): p.read_bytes() for p in Path(bp['state_root']).rglob('*') if p.is_file()}
    remote_before = copy.deepcopy(created)

    def normalize(raw):
        contract = copy.deepcopy(base)
        contract.update(issue_id=raw['id'], linear_id=raw['uuid'], title=raw['title'],
                        description=raw['description'], status=raw['status'], url=raw['url'],
                        agent_ready=False, labels=[], fetched_at='2026-11-19T00:00:00Z')
        contract['contract_sha256'] = _contract_hash(contract)
        return contract

    def readonly(name, args):
        assert name == 'get_issue'
        return call(name, args)

    with kbc.connect() as conn:
        result = project_captured_brief(bp, policy, 'hermes-agent', message['ts'], read_message,
                                       readonly, normalize, row['project_id'], board='default', conn=conn)
        assert result['stage'] == 'held_native_projected'
        assert result['execution_authorized'] is False
        assert conn.execute('SELECT COUNT(*) FROM tasks WHERE idempotency_key=?',
                            ('linear:' + receipt['linear_id'],)).fetchone()[0] == 1
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()
    assert {str(p): p.read_bytes() for p in Path(bp['state_root']).rglob('*') if p.is_file()} == before
    assert created == remote_before
    assert [name for name, _ in calls].count('save_issue') == 1
    assert len([args for name, args in calls if name == 'get_issue' and args['id'] == 'APP-7']) == 2
