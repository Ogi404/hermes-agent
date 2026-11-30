"""Public preparation rejects non-UTF-8 declared identity text without effects.

Native task/gate/private-ledger fixture operations are real and disposable.
Only Git.base_blob for the declared static identity path is a boundary double;
all other Git reads remain real. No worker, reviewer inference or project run.
"""
import pytest

from plugins.fleet_lifecycle import flow
from plugins.fleet_lifecycle.controller import Halt, digest
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home
from tests.plugins.test_fleet_task_intake import source
from tests.plugins.test_fleet_task_staging import staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_execution_preparation import (
    base_held as _fleet_fixture_export_base_held, declared_execution, native_snapshot, read_state,
)
from tests.plugins import test_fleet_flow_execution_preparation as execution_preparation
base_held = _fleet_fixture_export_base_held


@pytest.fixture
def held(base_held, request):
    bundle = execution_preparation.held.__wrapped__(base_held)
    # Declare the exact identity/hash BEFORE eligibility/flow policy binding.
    bundle[0]['projects'][0]['source_execution']['identity'] = [
        {'path': 'static-identity.bin', 'sha256': digest(request.param)},
    ]
    return bundle


@pytest.mark.parametrize('held,blob,expected', [
    (b'\xff', b'\xff', None),
    (b'\xc3', b'\xc3', None),
    (b'caf\xc3\xa9', b'caf\xc3\xa9', 'caf\u00e9'),
], indirect=['held'], ids=['invalid-leading-byte', 'truncated-sequence', 'valid-nonascii'])
def test_public_execution_preparation_classifies_identity_encoding(prepared, held, blob, expected, monkeypatch):
    from plugins.fleet_lifecycle.runtime import Git
    policy, row, *_ = prepared
    assert policy is held[0]
    start, plan, runtime = declared_execution(prepared, monkeypatch)
    original = Git.base_blob
    def identity_read(self, base, path):
        return blob if path == 'static-identity.bin' else original(self, base, path)
    monkeypatch.setattr(Git, 'base_blob', identity_read)
    before = native_snapshot(row['id'])
    state = read_state(policy, start['flow_key'])
    assert state['stage'] == 'prepare_execution'
    if expected is None:
        with pytest.raises(Halt) as caught:
            flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
        assert caught.value.code == 'flow_source_identity_encoding'
        assert read_state(policy, start['flow_key']) == state
    else:
        result = flow.tick_flow(policy, row['id'], board='default', runtime_factory=runtime)
        assert result['stage'] == 'execution_scope_review'
        after = read_state(policy, start['flow_key'])
        assert after['execution_package']['identity'][0]['source'] == expected
        assert after['execution_package']['execution_authorized'] is False
    assert native_snapshot(row['id']) == before
