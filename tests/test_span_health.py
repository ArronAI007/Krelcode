"""Span-level health scores derived from semantic traces."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path

from krelcode.interfaces.webui.server import DashboardHTTPServer
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability.health_stats import (
    SPAN_HEALTH_POLICY_VERSION,
    build_span_health_report,
)
from krelcode.observability.models import EventEnvelope, RunManifest
from krelcode.observability.otel_semconv import OTelSemanticMapper
from krelcode.observability.semantic_trace import build_semantic_trace

TRACE_ID = "b" * 32
TOKEN = "TEST-TOKEN-SPAN-HEALTH"


def _event(
    sequence: int,
    timestamp: float,
    name: str,
    kind: str,
    *,
    run_id: str = "run-1",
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
        session_id="session-1",
        turn_id="turn-1",
        kind=kind,
        name=name,
        payload=payload or {},
    )


def _base_events() -> list[EventEnvelope]:
    return [
        _event(1, 10.0, "run_started", "run", payload={
            "workflow": {"id": "fix", "title": "Fix", "task_type": "bug_fix"},
        }),
        _event(2, 10.1, "step_started", "step", payload={"step": 1}),
        _event(3, 10.2, "llm_attempt_completed", "model", payload={
            "call_id": "call-1", "attempt_id": "attempt-1",
            "provider": "mock", "model": "mock-model", "outcome": "completed",
            "started_at": 10.2, "finished_at": 10.3,
            "input_tokens": 10, "output_tokens": 4,
        }),
        _event(4, 10.4, "tool_call_started", "tool", payload={
            "tool_call": {"id": "tool-1", "name": "read_file", "arguments": {}},
        }),
        _event(5, 10.8, "tool_call_completed", "tool", payload={
            "tool_call": {"id": "tool-1", "name": "read_file"},
            "is_error": False,
            "execution": {"status": "success", "started_at": 10.4, "ended_at": 10.8},
        }),
        _event(6, 11.0, "run_finished", "run"),
    ]


def _by_kind(report: dict[str, object], kind: str) -> list[dict[str, object]]:
    return [item for item in report["spans"] if item["kind"] == kind]


def test_span_health_report_scores_operations_containers_and_failure_chain() -> None:
    events = _base_events() + [
        _event(7, 11.1, "tool_call_started", "tool", payload={
            "tool_call": {"id": "tool-2", "name": "shell", "arguments": {}},
        }),
        _event(8, 11.3, "tool_call_completed", "tool", payload={
            "tool_call": {"id": "tool-2", "name": "shell"},
            "is_error": True,
            "execution": {
                "status": "failed", "error_category": "timeout",
                "started_at": 11.1, "ended_at": 11.3,
            },
        }),
        _event(9, 11.4, "run_failed", "run"),
    ]
    trace = build_semantic_trace(events)
    report = build_span_health_report(trace, events)

    assert report["policy_version"] == SPAN_HEALTH_POLICY_VERSION
    assert report["metadata"]["read_only_projection"] is True
    assert report["metadata"]["content_free"] is True
    assert report["summary"]["first_failure_span_id"] != ""
    llm = _by_kind(report, "LLM")[0]
    assert llm["grade"] == "healthy"
    assert set(llm["dimensions"]) == {"outcome", "latency", "retry", "usage", "response"}
    failed_tools = [item for item in _by_kind(report, "TOOL") if "timeout" in item["flags"]]
    assert len(failed_tools) == 1
    failed_tool = failed_tools[0]
    assert failed_tool["severity"] == "critical"
    assert set(failed_tool["flags"]) >= {"first_failure", "on_propagation_chain", "timeout"}
    assert failed_tool["dimensions"]["outcome"] == 0.0
    assert failed_tool["score"] <= 35.0
    assert any(item["code"] == "outcome_below_max" for item in failed_tool["penalties"])
    by_span = report["by_span_id"]
    assert by_span[failed_tool["span_id"]]["grade"] == "critical"
    ancestors = [
        item for item in report["spans"]
        if item["span_id"] != failed_tool["span_id"]
        and "on_propagation_chain" in item["flags"]
    ]
    assert ancestors
    run_score = _by_kind(report, "RUN")[0]
    assert run_score["score"] <= 35.0
    assert run_score["severity"] == "critical"
    assert "on_propagation_chain" in run_score["flags"]
    assert "first_failure" not in run_score["flags"]
    assert report["worst_spans"][0]["span_id"] == failed_tool["span_id"]


def test_policy_semantics_guardrail_denial_is_not_a_low_health_score() -> None:
    events = _base_events() + [
        _event(7, 11.1, "permission_denied", "security", payload={
            "tool_name": "shell", "reason": "denied by policy",
        }),
        _event(8, 11.2, "run_finished", "run"),
    ]
    report = build_span_health_report(build_semantic_trace(events), events)
    guardrails = _by_kind(report, "GUARDRAIL")
    assert len(guardrails) == 1
    denied = guardrails[0]
    assert denied["status"] == "denied"
    assert "policy_denied" in denied["flags"]
    assert denied["grade"] == "healthy"
    assert denied["score"] >= 85.0
    assert denied["dimensions"]["outcome"] == 90.0


def test_kind_specific_dimensions_and_flags() -> None:
    events = [
        _event(1, 10.0, "run_started", "run", payload={}),
        _event(2, 10.1, "step_started", "step", payload={"step": 1}),
        _event(3, 10.2, "llm_attempt_completed", "model", payload={
            "call_id": "c2", "attempt_id": "a2", "attempt_index": 1,
            "provider": "mock", "model": "mock-model", "outcome": "completed",
            "started_at": 10.2, "finished_at": 10.3,
            "input_tokens": 10, "output_tokens": 4,
            "termination": "length", "recovery_action": "fallback",
        }),
        _event(4, 10.4, "knowledge_loaded", "retrieval", payload={
            "status": "ok", "retrieval_ms": 10.0,
            "document_ids": [], "chunk_ids": [],
        }),
        _event(5, 10.5, "memory_written", "memory", payload={
            "status": "ok", "action": "add", "operation": "write",
            "source": "user", "confidence": 1.0,
        }),
        _event(6, 10.6, "memory_governance_changed", "memory", payload={
            "status": "ok", "action": "hard_delete", "operation": "delete",
            "source": "user", "confidence": 1.0,
            "deletion_manifest": {"status": "partial"},
        }),
        _event(7, 10.7, "approval_requested", "approval", payload={
            "request_id": "req-1", "reason": "run shell",
        }),
        _event(8, 20.0, "approval_resolved", "approval", payload={
            "request_id": "req-1", "decision": "approved",
        }),
        _event(9, 20.1, "context_compressed", "context", payload={
            "before_tokens": 100, "after_tokens": 200,
        }),
        _event(10, 20.2, "run_finished", "run"),
    ]
    report = build_span_health_report(build_semantic_trace(events), events)

    llm = _by_kind(report, "LLM")[0]
    assert set(llm["dimensions"]) == {"outcome", "latency", "retry", "usage", "response"}
    assert "retry" in llm["flags"]
    assert "truncated" in llm["flags"]
    assert "fallback_used" in llm["flags"]
    assert llm["dimensions"]["response"] == 50.0

    retrieval = _by_kind(report, "RETRIEVAL")[0]
    assert set(retrieval["dimensions"]) == {
        "outcome", "evidence", "relevance", "latency", "index_health"}
    assert "empty_retrieval" in retrieval["flags"]
    assert retrieval["dimensions"]["evidence"] == 50.0

    memories = _by_kind(report, "MEMORY")
    assert len(memories) == 2
    assert all(set(item["dimensions"]) == {
        "outcome", "policy", "metadata", "latency", "integrity"}
        for item in memories)
    partial = [item for item in memories if "residual_partial" in item["flags"]]
    assert len(partial) == 1
    assert partial[0]["dimensions"]["integrity"] == 25.0
    assert partial[0]["score"] <= 60.0

    hitl = _by_kind(report, "HITL")[0]
    assert set(hitl["dimensions"]) == {
        "outcome", "wait_time", "evidence", "consumption"}
    assert hitl["status"] == "succeeded"

    compaction = _by_kind(report, "COMPACTION")[0]
    assert set(compaction["dimensions"]) == {
        "outcome", "compression", "preservation", "latency"}
    assert compaction["dimensions"]["compression"] == 50.0


def test_otel_maps_span_health_attributes() -> None:
    trace = build_semantic_trace(_base_events())
    report = build_span_health_report(trace)
    span = next(item for item in trace.spans if item.kind.value == "TOOL")
    mapped = OTelSemanticMapper().map_span(
        span, health=report["by_span_id"][span.span_id])
    attrs = mapped["attributes"]
    assert attrs["krelcode.semantic.health_grade"] == "healthy"
    assert float(str(attrs["krelcode.semantic.health_score"])) >= 85.0
    assert attrs["krelcode.semantic.health_severity"] == "healthy"


def test_side_effect_unknown_caps_tool_health() -> None:
    events = _base_events()[:3] + [
        _event(4, 10.4, "tool_call_started", "tool", payload={
            "tool_call": {"id": "tool-3", "name": "write_file", "arguments": {}},
        }),
        _event(5, 10.8, "tool_call_completed", "tool", payload={
            "tool_call": {"id": "tool-3", "name": "write_file"},
            "is_error": True,
            "execution": {
                "status": "failed", "started_at": 10.4, "ended_at": 10.8,
                "side_effect_status": "unknown",
            },
        }),
        _event(6, 11.0, "run_finished", "run"),
    ]
    report = build_span_health_report(build_semantic_trace(events), events)
    tool = _by_kind(report, "TOOL")[0]
    assert "side_effect_unknown" in tool["flags"]
    assert tool["dimensions"]["safety"] == 10.0
    assert tool["severity"] == "critical"
    assert tool["score"] <= 20.0


def _write_run(workspace: Path, events: list[EventEnvelope]) -> None:
    run_dir = workspace / ".krelcode" / "observability" / "runs" / "run-1"
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = RunManifest(
        run_id="run-1", started_at=events[0].timestamp,
        workspace_root=str(workspace), code_version="test",
        provider="mock", model="mock", run_mode="test",
        permission_mode="default", config_hash="c", tool_catalog_hash="t",
        session_id="session-1",
    )
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest.to_dict()), encoding="utf-8")
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(event.to_dict()) for event in events) + "\n",
        encoding="utf-8")


def test_span_health_store_and_http_api(tmp_path: Path) -> None:
    _write_run(tmp_path, _base_events())
    store = DashboardStore(tmp_path)
    report = store.span_health("run-1")
    assert report["span_count"] == len(report["spans"])
    assert _by_kind(report, "TOOL")[0]["grade"] == "healthy"

    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        request = urllib.request.Request(
            f"{base}/api/v1/runs/run-1/span-health?token={TOKEN}")
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert body["policy_version"] == SPAN_HEALTH_POLICY_VERSION
        assert body["summary"]["healthy"] >= 1
        assert "by_span_id" in body
    finally:
        instance.shutdown()
        thread.join(timeout=5)
