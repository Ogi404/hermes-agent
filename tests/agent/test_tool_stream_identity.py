"""Exercise real tool projections through the JSONL emitter and strict source audit."""
import json
from types import SimpleNamespace

import pytest

from agent import tool_executor as executor
from hermes_cli.stream_json import StreamJsonEmitter
from plugins.fleet_lifecycle.source_audit import _Audit
from tools.budget_config import DEFAULT_BUDGET


@pytest.fixture
def projected_agent(monkeypatch):
    emitter = StreamJsonEmitter(model="test-model", session_id="test-session")
    agent = SimpleNamespace(
        quiet_mode=True, verbose_logging=False, tool_progress_mode="off",
        tool_progress_callback=emitter.on_tool_progress, tool_start_callback=None,
        _checkpoint_mgr=SimpleNamespace(enabled=False), _touch_activity=lambda *_: None,
        _subdirectory_hints=SimpleNamespace(check_tool_call=lambda *_: None),
        _tool_result_content_for_active_model=lambda _name, result: result,
        tool_result_metadata_callback=None,
    )
    # Only external activity, metrics and durable-store boundaries are substituted.
    monkeypatch.setattr(executor, "_set_worker_activity_callback", lambda *_: None)
    monkeypatch.setattr(executor, "get_active_env", lambda *_: None)
    monkeypatch.setattr(executor, "note_tool_result", lambda *_: None)
    monkeypatch.setattr("hermes_cli.observability.shared_metrics_harness.observe_tool_outcome", lambda *_: None)
    return agent, emitter


def _complete(agent, messages, ref):
    return executor._commit_tool_result(
        agent, messages, ref, json.dumps({"contents": ref.call_id}),
        budget=DEFAULT_BUDGET, tool_duration=0.01, is_error=False,
        blocked=False, effect_disposition=None,
    )


def test_parallel_same_name_calls_keep_identity_through_durable_projection(projected_agent, tmp_path, monkeypatch, capsys):
    agent, emitter = projected_agent
    messages, persisted = [], []

    def flush(_agent, observed, *, stage):
        assert observed is messages
        persisted.append(messages[-1]["tool_call_id"])
        return True

    monkeypatch.setattr(executor, "_flush_session_db_after_tool_progress", flush)
    a = executor._ToolCallRef("read_file", {"path": "a.txt"}, "task", "call-a", [])
    b = executor._ToolCallRef("read_file", {"path": "b.txt"}, "task", "call-b", [])
    executor._begin_tool_execution(agent, a, None)
    executor._begin_tool_execution(agent, b, None)
    assert _complete(agent, messages, b) is not None
    assert _complete(agent, messages, a) is not None
    emitter.emit_result({"final_response": "done", "failed": False}, session_id="test-session")
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    uses = [e for e in events if e["type"] == "tool_use"]
    results = [e for e in events if e["type"] == "tool_result"]
    assert [e.get("tool_call_id") for e in uses] == ["call-a", "call-b"]
    assert [e.get("tool_call_id") for e in results] == ["call-b", "call-a"]
    assert persisted == ["call-b", "call-a"]
    assert [json.loads(e["output"])["contents"] for e in results] == persisted
    audit = _Audit(SimpleNamespace(data={"workspace": str(tmp_path.resolve())}), {})
    for event in events:
        if event["type"] == "tool_use":
            audit.use(event)
        elif event["type"] == "tool_result":
            audit.reply(event)
    assert audit.pending == []


def test_legacy_four_argument_start_callback_is_still_called(projected_agent):
    agent, _emitter = projected_agent
    observed = []

    def callback(event_type, name, preview, args):
        observed.append((event_type, name, args))

    agent.tool_progress_callback = callback
    ref = executor._ToolCallRef("read_file", {"path": "a.txt"}, "task", "call-a", [])
    executor._begin_tool_execution(agent, ref, None)
    assert observed == [("tool.started", "read_file", {"path": "a.txt"})]


def test_failed_durable_flush_does_not_emit_completion(projected_agent, monkeypatch, capsys):
    agent, _emitter = projected_agent
    monkeypatch.setattr(executor, "_flush_session_db_after_tool_progress", lambda *_a, **_k: False)
    ref = executor._ToolCallRef("read_file", {"path": "a.txt"}, "task", "call-a", [])
    executor._begin_tool_execution(agent, ref, None)
    assert _complete(agent, [], ref) is None
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert not any(e["type"] == "tool_result" for e in events)
