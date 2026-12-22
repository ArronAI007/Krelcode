"""Tool/Sandbox diagnosis, metrics and real-boundary spans."""

from __future__ import annotations

from krelcode.contracts.agent_semantics import AgentSemanticKind
from krelcode.core.events import ToolCallCompleted
from krelcode.core.messages import ToolCall
from krelcode.core.redact import SecretRedactor
from krelcode.observability.journal import ObservabilitySink
from krelcode.observability.metric_export import InMemoryMetricExporter
from krelcode.observability.models import EventEnvelope, RunManifest
from krelcode.observability.semantic_trace import build_semantic_trace
from krelcode.observability.tool_diagnostics import (
    build_tool_execution_diagnosis,
)
from krelcode.observability.tool_sandbox_metrics import (
    ToolSandboxMetricRecorder,
)


TRACE_ID = "b" * 32


def event(
    sequence: int,
    name: str,
    timestamp: float,
    *,
    kind: str = "tool",
    payload: dict[str, object] | None = None,
    action_id: str = "",
    approval_id: str = "",
) -> EventEnvelope:
    return EventEnvelope(
        run_id="run-1",
        sequence=sequence,
        timestamp=timestamp,
        source_timestamp=timestamp,
        observed_at=timestamp,
        event_id=f"event-{sequence}",
        trace_id=TRACE_ID,
        session_id="session-1",
        action_id=action_id,
        approval_id=approval_id,
        kind=kind,
        name=name,
        payload=payload or {},
    )


def _events() -> list[EventEnvelope]:
    tool_call = {
        "id": "tool-1",
        "name": "run_command",
        "arguments": {"command": "pytest"},
    }
    execution = {
        "runtime": "mcp",
        "status": "failure",
        "error_category": "signal",
        "started_at": 10.2,
        "ended_at": 11.0,
        "duration_ms": 800.0,
        "environment": {"environment_id": "env-1"},
    }
    return [
        event(1, "tool_call_started", 10.0, payload={
            "tool_call": tool_call,
        }),
        event(2, "security_decision_recorded", 10.05, kind="permission",
              payload={
                  "tool_call_id": "tool-1",
                  "security": {"result": "allow", "rule": "sandbox"},
              }),
        event(3, "approval_requested", 10.06, kind="permission",
              approval_id="approval-1", payload={
                  "request_id": "approval-1",
                  "tool_call": tool_call,
              }),
        event(4, "approval_resolved", 10.1, kind="approval",
              approval_id="approval-1", payload={
                  "request_id": "approval-1",
                  "decision": "approved",
              }),
        event(5, "environment_lifecycle_changed", 10.12,
              kind="environment", payload={
                  "environment_id": "env-1",
                  "action": "create",
                  "phase": "create",
                  "state": "ready",
                  "backend": "microvm",
                  "duration_ms": 20.0,
              }),
        event(6, "environment_lifecycle_changed", 10.2,
              kind="environment", payload={
                  "environment_id": "env-1",
                  "action": "prepare",
                  "phase": "prepare",
                  "state": "ready",
                  "backend": "microvm",
                  "duration_ms": 80.0,
              }),
        event(7, "tool_call_completed", 11.2, payload={
            "tool_call": tool_call,
            "content": "failed",
            "content_chars": 6,
            "is_error": True,
            "diagnostics": {"mcp_server": "remote-tools"},
            "execution": execution,
            "data": {
                "termination": {
                    "termination": "signal",
                    "exit_code": -15,
                    "signal": "SIGTERM",
                    "signal_number": 15,
                    "timed_out": False,
                    "cancelled": False,
                    "oom": None,
                    "root_pid": 42,
                    "parent_pid": 1,
                    "process_group_id": 42,
                    "process_tree": [
                        {"pid": 42, "parent_pid": 1},
                        {"pid": 43, "parent_pid": 42},
                    ],
                    "duration_ms": 750.0,
                    "output_bytes": 6,
                    "output_truncated": False,
                    "resource_usage": {
                        "wall_time_ms": 750.0,
                        "peak_memory_bytes": 1048576,
                    },
                },
            },
        }),
    ]


def test_diagnosis_joins_intent_policy_environment_command_and_os_evidence() -> None:
    report = build_tool_execution_diagnosis(
        _events(),
        audit_records=({
            "seq": 9,
            "type": "runtime_side_effect",
            "observed_at": 11.01,
            "data": {
                "evidence_id": "os-1",
                "backend": "ebpf",
                "kind": "process_exit",
                "task_id": "task-1",
                "run_id": "run-1",
                "tool_call_id": "tool-1",
                "environment_id": "env-1",
                "pid": 43,
                "parent_pid": 42,
                "occurred_at": 11.0,
                "observed_at": 11.01,
            },
        },),
        audit_chain_valid=True,
    )

    assert report.run_id == "run-1"
    assert report.coverage["os_side_effects"] == "verified"
    assert report.coverage["environment_stage_timing"] == "recorded"
    tool = report.tools[0]
    assert tool.tool_call_id == "tool-1"
    assert tool.runtime == "mcp"
    assert tool.status == "failed"
    assert tool.error_category == "signal"
    assert round(tool.timing.pre_execution_ms or 0) == 200
    assert round(tool.timing.execution_ms or 0) == 800
    assert round(tool.timing.post_execution_ms or 0) == 200
    assert tool.dominant_stage == "execution"
    assert [item.phase for item in tool.environment_stages] == [
        "create", "prepare"]
    assert tool.command is not None
    assert tool.command.termination == "signal"
    assert tool.command.signal == "SIGTERM"
    assert tool.command.oom is None
    assert [item.pid for item in tool.command.process_tree] == [42, 43]
    assert tool.side_effects[0].evidence_id == "os-1"
    assert tool.side_effects[0].pid == 43
    assert tool.infrastructure_boundaries[0].kind == "mcp"
    guardrail = next(
        item for item in tool.events if item.phase == "guardrail")
    assert guardrail.attributes["security.result"] == "allow"
    assert tool.first_failure is not None
    assert tool.first_failure.phase == "execution"


def test_tool_sandbox_metrics_use_bounded_dimensions() -> None:
    exporter = InMemoryMetricExporter()
    recorder = ToolSandboxMetricRecorder(exporter)
    events = _events()
    recorder.record(events[-1])
    recorder.record(events[-2])

    tool_labels = {
        "tool_name": "run_command",
        "runtime": "mcp",
        "outcome": "failed",
    }
    assert exporter.counter_value("krelcode.tool.calls", tool_labels) == 1
    assert exporter.counter_value("krelcode.tool.failures", {
        **tool_labels, "error_class": "signal",
    }) == 1
    assert exporter.counter_value("krelcode.tool.command.terminations", {
        "tool_name": "run_command",
        "runtime": "mcp",
        "termination": "signal",
        "exit_class": "signal",
    }) == 1
    assert exporter.histogram_values("krelcode.tool.duration") == (800.0,)
    assert exporter.counter_value("krelcode.environment.transitions", {
        "backend": "microvm",
        "action": "prepare",
        "phase": "prepare",
        "state": "ready",
        "reuse_class": "not_applicable",
    }) == 1
    assert exporter.histogram_values(
        "krelcode.environment.stage.duration") == (80.0,)
    for observation in exporter.observations:
        assert "tool_call_id" not in observation.labels
        assert "environment_id" not in observation.labels
        assert "trace_id" not in observation.labels


def test_observability_sink_emits_tool_metrics(tmp_path) -> None:
    exporter = InMemoryMetricExporter()
    sink = ObservabilitySink(
        tmp_path,
        RunManifest(
            run_id="run-metrics",
            started_at=1.0,
            workspace_root=str(tmp_path),
            code_version="test",
            provider="mock",
            model="mock",
            run_mode="test",
            permission_mode="default",
            config_hash="config",
            tool_catalog_hash="tools",
        ),
        SecretRedactor(),
        metric_exporter=exporter,
    )
    call = ToolCall("tool-1", "run_command", {})
    sink.on_event(ToolCallCompleted(
        tool_call=call,
        content="ok",
        is_error=False,
        data={
            "termination": {
                "termination": "success",
                "duration_ms": 25.0,
            },
        },
        execution={
            "runtime": "sandbox",
            "status": "success",
            "duration_ms": 30.0,
        },
    ))

    assert exporter.counter_value("krelcode.tool.calls", {
        "tool_name": "run_command",
        "runtime": "sandbox",
        "outcome": "succeeded",
    }) == 1
    assert exporter.histogram_values("krelcode.tool.duration") == (30.0,)
    assert exporter.histogram_values(
        "krelcode.tool.command.duration") == (25.0,)


def test_infrastructure_span_is_only_added_for_real_boundary() -> None:
    trace = build_semantic_trace(_events())
    infrastructure = [
        item for item in trace.spans
        if item.kind is AgentSemanticKind.INFRASTRUCTURE
    ]

    assert len(infrastructure) == 1
    span = infrastructure[0]
    assert span.name == "mcp.call"
    assert span.parent_span_id
    assert span.attributes["boundary_kind"] == "mcp"
    assert span.attributes["mcp_server"] == "remote-tools"
    assert span.started_at == 10.2
    assert span.ended_at == 11.0

    local_events = _events()
    completed = local_events[-1]
    execution = dict(completed.payload["execution"])
    execution.update({
        "runtime": "local",
        "environment": {},
    })
    local_events[-1] = EventEnvelope.from_dict({
        **completed.to_dict(),
        "payload": {
            **dict(completed.payload),
            "execution": execution,
        },
    })
    local_trace = build_semantic_trace(local_events)
    assert not any(
        item.kind is AgentSemanticKind.INFRASTRUCTURE
        for item in local_trace.spans
    )


def test_sandbox_command_metric_reports_backend_and_isolation() -> None:
    exporter = InMemoryMetricExporter()
    recorder = ToolSandboxMetricRecorder(exporter)
    recorder.record(event(
        1,
        "tool_call_completed",
        1.0,
        payload={
            "tool_call": {"id": "c1", "name": "run_command", "arguments": {}},
            "execution": {"runtime": "sandbox", "status": "success"},
            "data": {
                "sandbox_backend": "static",
                "sandbox_isolated": False,
                "sandbox_isolation_level": "static",
                "sandbox_permission_profile": "workspace",
                "sandbox_auto_user_install": False,
            },
        },
    ))
    assert exporter.counter_value("krelcode.tool.sandbox.commands", {
        "tool_name": "run_command",
        "backend": "static",
        "isolation": "static",
        "permission_profile": "workspace",
        "auto_user_install": "no",
        "isolated": "no",
    }) == 1


def test_sandbox_command_metric_skipped_when_no_sandbox_data() -> None:
    exporter = InMemoryMetricExporter()
    recorder = ToolSandboxMetricRecorder(exporter)
    recorder.record(event(
        1,
        "tool_call_completed",
        1.0,
        payload={
            "tool_call": {"id": "c1", "name": "read_file", "arguments": {}},
            "execution": {"runtime": "local", "status": "success"},
            "data": {},
        },
    ))
    names = {item.name for item in exporter.observations}
    assert "krelcode.tool.sandbox.commands" not in names
