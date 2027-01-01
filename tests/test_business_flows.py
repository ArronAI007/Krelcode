"""Business-flow projection over semantic traces (Session -> Flow -> Stage)."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from krelcode.interfaces.webui.server import DashboardHTTPServer
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability.health_stats import build_business_flow_report
from krelcode.observability.models import EventEnvelope, RunManifest
from krelcode.observability.semantic_trace import build_semantic_trace

TRACE_ID = "a" * 32
TOKEN = "TEST-TOKEN-BUSINESS-FLOW"


def _event(
    sequence: int,
    timestamp: float,
    name: str,
    kind: str,
    *,
    run_id: str = "run-1",
    session_id: str = "session-1",
    turn_id: str = "turn-1",
    payload: dict[str, object] | None = None,
) -> EventEnvelope:
    return EventEnvelope(
        run_id=run_id,
        sequence=sequence,
        timestamp=timestamp,
        source_timestamp=timestamp,
        observed_at=timestamp,
        event_id=f"event-{run_id}-{sequence}",
        trace_id=TRACE_ID,
        session_id=session_id,
        turn_id=turn_id,
        kind=kind,
        name=name,
        payload=payload or {},
    )


def _run_events(
    *,
    run_id: str = "run-1",
    session_id: str = "session-1",
    workflow: dict[str, object] | None = None,
    turn_id: str = "turn-1",
    offset: int = 0,
) -> list[EventEnvelope]:
    workflow_payload = workflow or {
        "id": "bug-fix",
        "title": "Bug fix",
        "task_type": "bug_fix",
        "version": "1",
    }
    return [
        _event(offset + 1, 10.0, "run_started", "run",
               run_id=run_id, session_id=session_id, turn_id=turn_id,
               payload={"workflow": workflow_payload, "task_id": "task-1"}),
        _event(offset + 2, 10.1, "step_started", "step",
               run_id=run_id, session_id=session_id, turn_id=turn_id,
               payload={"step": 1}),
        _event(offset + 3, 10.2, "llm_attempt_completed", "model",
               run_id=run_id, session_id=session_id, turn_id=turn_id,
               payload={
                   "call_id": "call-1",
                   "attempt_id": "attempt-1",
                   "provider": "mock",
                   "model": "mock-model",
                   "outcome": "completed",
                   "started_at": 10.2,
                   "finished_at": 11.0,
                   "output_tokens": 4,
               }),
        _event(offset + 4, 11.1, "tool_call_started", "tool",
               run_id=run_id, session_id=session_id, turn_id=turn_id,
               payload={
                   "business_stage": "查询订单",
                   "tool_call": {
                       "id": "tool-1",
                       "name": "read_file",
                       "arguments": {"path": "x.py"},
                   },
               }),
        _event(offset + 5, 11.5, "tool_call_completed", "tool",
               run_id=run_id, session_id=session_id, turn_id=turn_id,
               payload={
                   "tool_call": {"id": "tool-1", "name": "read_file"},
                   "is_error": False,
                   "execution": {
                       "status": "success",
                       "started_at": 11.1,
                       "ended_at": 11.5,
                   },
               }),
        _event(offset + 6, 12.0, "run_finished", "run",
               run_id=run_id, session_id=session_id, turn_id=turn_id),
    ]


def test_business_flow_projects_turns_into_read_only_stages() -> None:
    events = [
        *_run_events(offset=0),
        *_run_events(
            turn_id="turn-2",
            workflow={
                "id": "code-review",
                "title": "Code review",
                "task_type": "code_review",
            },
            offset=10,
        ),
    ]
    trace = build_semantic_trace(events)
    report = build_business_flow_report(
        trace, events, session_id="session-1", run_id="run-1")
    payload = report.to_dict()

    assert payload["session_id"] == "session-1"
    assert payload["run_id"] == "run-1"
    assert payload["flow_count"] == 2
    assert payload["metadata"]["read_only_projection"] is True
    flows = payload["flows"]
    assert [flow["name"] for flow in flows] == ["Bug fix", "Code review"]
    assert [flow["turn_id"] for flow in flows] == ["turn-1", "turn-2"]
    assert flows[0]["status"] == "succeeded"
    assert flows[0]["workflow_id"] == "bug-fix"
    assert flows[0]["task_type"] == "bug_fix"

    stages = flows[0]["stages"]
    assert [stage["name"] for stage in stages] == [
        "模型调用 · mock-model", "查询订单"]
    assert [stage["kind"] for stage in stages] == ["LLM", "TOOL"]
    assert all(stage["kind"] not in {"RUN", "ENTRY", "AGENT"} for stage in stages)
    assert stages[1]["span_id"] == "tool:run-1:tool-1"
    assert stages[1]["attributes"]["tool_name"] == "read_file"
    assert "arguments" not in stages[1]["attributes"]


def test_business_flow_groups_turns_with_explicit_business_flow_id() -> None:
    workflow = {
        "id": "order-flow",
        "title": "订单状态查询",
        "task_type": "code_review",
        "business_flow_id": "order-42",
    }
    events = [
        *_run_events(turn_id="turn-1", workflow=workflow, offset=0),
        *_run_events(turn_id="turn-2", workflow=workflow, offset=10),
    ]
    report = build_business_flow_report(
        build_semantic_trace(events), events,
        session_id="session-1", run_id="run-1")
    assert len(report.flows) == 1
    flow = report.flows[0]
    assert flow.flow_id == "run-1:order-42"
    assert flow.turn_ids == ("turn-1", "turn-2")
    assert flow.attributes["entry_count"] == 2
    assert flow.attributes["explicit_business_flow_id"] == "order-42"
    assert len(flow.stages) == 4


def _write_run(
    workspace: Path,
    *,
    run_id: str,
    session_id: str,
    events: list[EventEnvelope],
) -> None:
    run_dir = workspace / ".krelcode" / "observability" / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = RunManifest(
        run_id=run_id,
        started_at=events[0].timestamp if events else 1.0,
        workspace_root=str(workspace),
        code_version="test",
        provider="mock",
        model="mock",
        run_mode="test",
        permission_mode="default",
        config_hash="c",
        tool_catalog_hash="t",
        session_id=session_id,
    )
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest.to_dict()), encoding="utf-8")
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(event.to_dict()) for event in events) + "\n",
        encoding="utf-8",
    )


def test_dashboard_store_business_flows_scope_session_and_run(tmp_path: Path) -> None:
    _write_run(
        tmp_path,
        run_id="run-1",
        session_id="session-1",
        events=[
            *_run_events(run_id="run-1", session_id="session-1", offset=0),
            *_run_events(
                run_id="run-1", session_id="session-1",
                turn_id="turn-2", offset=10),
        ],
    )
    _write_run(
        tmp_path,
        run_id="run-2",
        session_id="session-1",
        events=_run_events(
            run_id="run-2", session_id="session-1",
            workflow={"id": "review", "title": "Review", "task_type": "code_review"},
        ),
    )
    _write_run(
        tmp_path,
        run_id="run-3",
        session_id="session-2",
        events=_run_events(run_id="run-3", session_id="session-2"),
    )
    store = DashboardStore(tmp_path)

    session_report = store.business_flows(session_id="session-1")
    assert session_report["session_id"] == "session-1"
    assert session_report["flow_count"] == 3
    assert {flow["run_id"] for flow in session_report["flows"]} == {
        "run-1", "run-2"}

    run_report = store.business_flows(run_id="run-1")
    assert run_report["run_id"] == "run-1"
    assert run_report["flow_count"] == 2

    mismatch = store.business_flows(session_id="session-2", run_id="run-1")
    assert mismatch["flow_count"] == 0

    with pytest.raises(KeyError):
        store.business_flows(run_id="missing-run")


def test_business_flows_http_api_returns_scoped_report(tmp_path: Path) -> None:
    _write_run(
        tmp_path,
        run_id="run-1",
        session_id="session-1",
        events=_run_events(),
    )
    instance = DashboardHTTPServer(
        ("127.0.0.1", 0), DashboardStore(tmp_path), TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        request = urllib.request.Request(
            f"{base}/api/v1/business-flows?session_id=session-1&token={TOKEN}")
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert body["session_id"] == "session-1"
        assert body["flow_count"] == 1
        assert body["flows"][0]["name"] == "Bug fix"
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(
                f"{base}/api/v1/business-flows?run_id=missing&token={TOKEN}",
                timeout=5)
        assert exc_info.value.code == 404
    finally:
        instance.shutdown()
        thread.join(timeout=5)


def test_business_flow_stages_expose_role_and_subtype() -> None:
    events = [
        _event(1, 10.0, "run_started", "run", payload={
            "workflow": {
                "id": "bug-fix", "title": "Bug fix", "task_type": "bug_fix",
            },
        }),
        _event(2, 10.1, "step_started", "step", payload={"step": 1}),
        _event(3, 10.2, "memory_loaded", "memory", payload={
            "entry_ids": ["memory-1"],
            "tokens": 3,
            "retrieval_ms": 20.0,
            "status": "ok",
        }),
        _event(4, 10.3, "approval_requested", "permission", payload={
            "request_id": "approval-1",
            "tool_call": {"id": "tool-1", "name": "read_file"},
            "reason": "policy",
        }),
        _event(5, 10.4, "security_decision_recorded", "permission", payload={
            "tool_call_id": "tool-1",
            "security": {"decision": "allow"},
        }),
        _event(6, 11.0, "run_finished", "run"),
    ]
    trace = build_semantic_trace(events)
    report = build_business_flow_report(
        trace, events, session_id="session-1", run_id="run-1")
    assert len(report.flows) == 1
    stages = report.flows[0].stages
    assert [stage.name for stage in stages] == ["记忆加载", "等待审批", "安全决策"]
    assert [stage.kind for stage in stages] == ["MEMORY", "HITL", "GUARDRAIL"]
    assert [stage.subtype for stage in stages] == [
        "load", "approval", "security_decision"]
    assert all(stage.role == "operation" for stage in stages)
    assert [stage.attributes["subtype"] for stage in stages] == [
        "load", "approval", "security_decision"]
