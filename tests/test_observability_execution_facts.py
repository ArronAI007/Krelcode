"""Execution facts, attempt spans, capture policy and audit correlation."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from krelcode.contracts.content_capture import ContentCapturePolicy
from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics
from krelcode.contracts.gateway_request import GatewayCorrelation
from krelcode.contracts.tool_execution import (
    ActionResultStatus,
    ToolExecutionResult,
)
from krelcode.contracts.trace import TraceLink
from krelcode.core.events import (
    EnvironmentLifecycleChanged,
    EventBus,
    LLMAttemptCompleted,
    LLMResponseReceived,
    RunStarted,
    SecurityDecisionRecorded,
    ToolCallCompleted,
    ToolCallStarted,
)
from krelcode.core.messages import Message, ToolCall
from krelcode.core.redact import SecretRedactor
from krelcode.decision.governance.audit.audit import AuditConfig, ComplianceAuditor
from krelcode.observability.projection import EventProjector
from krelcode.observability.settings import ObservabilityOptions
from krelcode.observability.models import EventEnvelope
from krelcode.decision.agent.turn.model.model_turn import ModelTurnExecutor
from krelcode.decision.agent.turn.tool.tool_support import build_tool_execution_facts
from krelcode.state.session.continuation import SessionContinuationAdapter
from krelcode.contracts.task_lifecycle import TaskContinuation


def _enterprise_capture() -> ContentCapturePolicy:
    return ContentCapturePolicy.profile_defaults("enterprise")


def test_tool_execution_facts_survive_capture_minimization() -> None:
    projector = EventProjector(
        "run-facts",
        SecretRedactor(("super-secret",)),
        capture_policy=_enterprise_capture(),
    )
    call = ToolCall("tool-1", "run_command", {"command": "echo super-secret"})
    result = ToolExecutionResult(
        content="stdout super-secret",
        runtime="sandbox",
        status=ActionResultStatus.SUCCESS,
        started_at=10.0,
        ended_at=11.5,
        side_effect_observed=True,
        environment={"id": "env-1", "workspace": "private/path"},
        evidence={"verification": {"passed": True}},
    )
    envelope = projector.project(ToolCallCompleted(
        call,
        result.content,
        result.is_error,
        data={"output": "super-secret"},
        execution=build_tool_execution_facts(
            result, lambda value: value.replace("super-secret", "***")),
        source_timestamp=11.5,
        observed_at=11.6,
    ), 1)

    assert envelope.payload["content"] == ""
    assert envelope.payload["data"]["output"] == ""
    assert envelope.payload["tool_call"]["arguments"]["command"] == ""
    execution = envelope.payload["execution"]
    assert execution["runtime"] == "sandbox"
    assert execution["status"] == "success"
    assert execution["side_effect_observed"] is True
    assert execution["duration_ms"] == 1500.0
    assert execution["environment"]["id"] == "env-1"
    assert envelope.source_timestamp == 11.5
    assert envelope.observed_at == 11.6
    assert "super-secret" not in json.dumps(envelope.to_dict())


def test_llm_attempt_uses_gateway_identity_for_trace_span() -> None:
    projector = EventProjector("run-attempt", SecretRedactor())
    envelope = projector.project(LLMAttemptCompleted(
        call_id="call-123",
        attempt_id="call-123:attempt:1:abcd",
        attempt_index=1,
        provider="deepseek",
        model="deepseek-chat",
        outcome="completed",
        started_at=20.0,
        finished_at=21.0,
        first_token_at=20.2,
        normal_finished_at=21.0,
        total_duration_ms=1000.0,
        ttft_ms=120.0,
        usage_source="provider",
        settlement_status="settled",
        price_version="price-v1",
        provider_request_id="provider-request-1",
        upstream_http_status=200,
        failure_origin="completed",
        step_id="step-1",
        source_timestamp=21.0,
        trace_id="f" * 32,
    ), 1)

    assert envelope.kind == "model"
    assert envelope.name == "llm_attempt_completed"
    assert envelope.model_call_id == "call-123"
    assert envelope.attempt_id == "call-123:attempt:1:abcd"
    assert envelope.span_id == "call-123:attempt:1:abcd"
    assert envelope.trace_id == "f" * 32
    assert envelope.traceparent.split("-")[1] == "f" * 32
    assert envelope.source_timestamp == 21.0
    assert envelope.payload["ttft_ms"] == 120.0
    assert envelope.payload["first_token_at"] == 20.2
    assert envelope.payload["normal_finished_at"] == 21.0
    assert envelope.payload["price_version"] == "price-v1"
    assert envelope.payload["provider_request_id"] == "provider-request-1"
    assert envelope.payload["upstream_http_status"] == 200
    assert envelope.payload["failure_origin"] == "completed"
    restored = EventEnvelope.from_dict(envelope.to_dict())
    assert restored.attempt_id == envelope.attempt_id
    assert restored.source_timestamp == envelope.source_timestamp
    assert restored.observed_at == envelope.observed_at


def test_model_turn_emits_gateway_attempt_with_same_identity() -> None:
    attempt = GatewayAttemptMetrics(
        correlation=GatewayCorrelation(
            request_id="request-1",
            call_id="call-123",
            task_id="task-1",
            trace_id="e" * 32,
        ),
        request_reservation_id="reservation-1",
        attempt_id="call-123:attempt:0:abcd",
        attempt_index=0,
        requested_model="deepseek-chat",
        provider="deepseek",
        model="deepseek-chat",
        adapter_version="v1",
        usage_source="provider",
        outcome="completed",
        started_at=10.0,
        finished_at=11.0,
        total_duration_ms=1000.0,
        input_tokens=10,
        output_tokens=20,
        provider_request_id="provider-request-1",
        upstream_http_status=200,
        actual_cost_usd=0.01,
        step_id="step-1",
        call_id="call-123",
    )
    emitted = []

    async def emit(event: object) -> None:
        emitted.append(event)

    executor = ModelTurnExecutor.__new__(ModelTurnExecutor)
    executor.host = SimpleNamespace(_emit=emit)
    executor.dependencies = SimpleNamespace(llm=SimpleNamespace(
        metrics=SimpleNamespace(attempts=[attempt]),
    ))

    final_attempt = asyncio.run(executor._emit_attempts(
        call_id="call-123",
        seen=set(),
    ))

    assert final_attempt == "call-123:attempt:0:abcd"
    assert len(emitted) == 1
    event = emitted[0]
    assert isinstance(event, LLMAttemptCompleted)
    assert event.call_id == attempt.call_id
    assert event.attempt_id == attempt.attempt_id
    assert event.provider_request_id == "provider-request-1"
    assert event.upstream_http_status == 200
    assert event.failure_origin == "completed"


def test_content_capture_profiles_and_field_overrides() -> None:
    args = argparse.Namespace(observability=None)
    enterprise = ObservabilityOptions.from_args_and_config(
        args,
        {
            "observability": {
                "content_profile": "enterprise",
            },
        },
    )
    assert enterprise.capture_policy == _enterprise_capture()

    custom = ObservabilityOptions.from_args_and_config(
        args,
        {
            "observability": {
                "content_profile": "custom",
                "capture_prompt": True,
                "capture_model_output": False,
            },
        },
    )
    assert custom.capture_policy.capture_prompt is True
    assert custom.capture_policy.capture_model_output is False

    legacy = ObservabilityOptions.from_args_and_config(
        args,
        {
            "observability": {
                "include_text_previews": False,
            },
        },
    )
    assert not legacy.capture_policy.allows("tool_arguments")

    audit = AuditConfig.from_mapping({
        "enabled": True,
        "content_profile": "enterprise",
        "content_capture": {
            "capture_tool_arguments": True,
        },
    })
    assert audit.capture_policy.profile == "enterprise"
    assert audit.capture_policy.capture_tool_arguments is True
    assert audit.capture_policy.capture_prompt is False


def test_projection_applies_field_capture_before_payloads() -> None:
    projector = EventProjector(
        "run-capture",
        SecretRedactor(),
        capture_policy=_enterprise_capture(),
    )
    started = projector.project(RunStarted("private prompt"), 1)
    model = projector.project(
        LLMResponseReceived(Message.assistant("private answer")), 2)
    tool = projector.project(ToolCallStarted(ToolCall(
        "tool-1",
        "read_file",
        {"path": "private/file.py"},
    )), 3)

    assert started.payload["input"] == ""
    assert started.payload["input_chars"] == len("private prompt")
    assert model.payload["message"]["content"] == ""
    assert tool.payload["tool_call"]["arguments"]["path"] == ""
    assert tool.payload["tool_call"]["arguments_present"] is True
    assert tool.payload["tool_call"]["arguments_captured"] is False


def test_audit_maps_security_environment_and_trace_correlation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "audit.jsonl"
    auditor = ComplianceAuditor(
        path,
        organization="org",
        principal="user",
        session_id="session-1",
        capture_policy=_enterprise_capture(),
        enabled=True,
        required=True,
    )
    bus = EventBus()
    auditor.attach(bus)
    trace_id = "a" * 32

    async def emit() -> None:
        await bus.emit(SecurityDecisionRecorded(
            tool_call_id="tool-1",
            security={
                "decision": "allow",
                "trace_id": trace_id,
                "span_id": "b" * 16,
                "policy_version": "v2",
            },
            trace_id=trace_id,
            span_id="b" * 16,
        ))
        await bus.emit(EnvironmentLifecycleChanged(
            environment_id="env-1",
            action="create",
            state="ready",
            task_id="task-1",
            contract_digest="digest-1",
            backend="bubblewrap",
        ))
        await bus.emit(RunStarted(
            "private prompt",
            turn_id="turn-1",
            session_id="session-1",
        ))

    asyncio.run(emit())
    records = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    by_type = {record["type"]: record for record in records}
    security = by_type["security_decision"]
    environment = by_type["environment_lifecycle"]
    user_input = by_type["user_input"]

    assert security["trace_id"] == trace_id
    assert security["span_id"] == "b" * 16
    assert security["tool_call_id"] == "tool-1"
    assert security["data"]["security"]["decision"] == "allow"
    assert environment["task_id"] == "task-1"
    assert environment["data"]["environment_id"] == "env-1"
    assert environment["data"]["backend"] == "bubblewrap"
    assert user_input["data"]["content"] == ""
    assert user_input["source_timestamp"] > 0
    assert user_input["observed_at"] > 0


def test_generic_trace_link_projects_and_resume_binds_previous_span() -> None:
    link = TraceLink(
        trace_id="c" * 32,
        span_id="d" * 16,
        relation="resumed_from",
        attributes={"checkpoint_id": "checkpoint-1"},
    )
    projector = EventProjector("run-resume", SecretRedactor())
    envelope = projector.project(RunStarted(
        "continue",
        trace_links=(link.to_dict(),),
    ), 1)
    assert envelope.trace_links == (link,)

    def _append_pending_trace_link(link_dict):
        loop.pending_trace_links = (*loop.pending_trace_links, dict(link_dict))

    loop = SimpleNamespace(
        pending_trace_links=(),
        append_pending_trace_link=_append_pending_trace_link,
    )
    adapter = SessionContinuationAdapter.__new__(SessionContinuationAdapter)
    adapter.loop = loop
    adapter._apply_resume_trace_link(TaskContinuation(
        objective="continue",
        recovery_checkpoint_id="checkpoint-1",
        metadata={
            "trace_id": link.trace_id,
            "span_id": link.span_id,
            "session_id": "session-1",
            "turn_id": "turn-1",
        },
    ))
    assert loop.pending_trace_links[0]["relation"] == "resumed_from"
    assert loop.pending_trace_links[0]["trace_id"] == link.trace_id
