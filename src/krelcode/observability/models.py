"""Stable, provider-neutral observability records."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

from krelcode.contracts.runtime_release import (
    RUNTIME_RELEASE_SCHEMA_VERSION,
    RuntimeReleaseManifest,
)
from krelcode.contracts.observability_metrics import LogRecord, LogSeverity
from krelcode.contracts.trace import TraceContext, TraceLink
from krelcode.core.codec import (
    history_to_dicts,
    message_to_dict,
    tool_block_to_dict,
)
from krelcode.core.events import (
    AgentEvent,
    LLMResponseReceived,
    ToolCallCompleted,
)

SCHEMA_VERSION = 1


def utc_timestamp() -> float:
    return time.time()


def stable_hash(value: object) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class EventEnvelope:
    """One append-only observability event.

    ``sequence`` is contiguous per run except when the bounded sink queue drops
    events.  Consumers use the gap to identify loss instead of pretending the
    trace is complete.  Payloads are always redacted and size-bounded before
    they reach this object.
    """

    run_id: str
    sequence: int
    timestamp: float
    kind: str
    name: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    source_timestamp: float = 0.0
    observed_at: float = 0.0
    event_id: str = ""
    session_id: str = ""
    turn_id: str = ""
    step: int = 0
    span_id: str = ""
    parent_span_id: str = ""
    trace_id: str = ""
    traceparent: str = ""
    trace_state: Mapping[str, str] = field(default_factory=dict)
    parent_event_id: str = ""
    model_call_id: str = ""
    attempt_id: str = ""
    context_manifest_id: str = ""
    action_id: str = ""
    approval_id: str = ""
    artifact_id: str = ""
    verifier_id: str = ""
    remote_task_id: str = ""
    trace_links: tuple[TraceLink, ...] = ()
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))
        object.__setattr__(
            self, "trace_state", MappingProxyType(dict(self.trace_state)))
        object.__setattr__(
            self,
            "trace_links",
            _trace_links(self.trace_links),
        )
        observed_at = float(self.observed_at or self.timestamp or 0.0)
        source_timestamp = float(
            self.source_timestamp or observed_at or 0.0)
        object.__setattr__(self, "observed_at", observed_at)
        object.__setattr__(self, "source_timestamp", source_timestamp)
        if not self.timestamp:
            object.__setattr__(self, "timestamp", observed_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "run_id": self.run_id,
            "sequence": self.sequence,
            "timestamp": self.timestamp,
            "source_timestamp": self.source_timestamp,
            "observed_at": self.observed_at,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "step": self.step,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "trace_id": self.trace_id,
            "traceparent": self.traceparent,
            "trace_state": dict(self.trace_state),
            "parent_event_id": self.parent_event_id,
            "model_call_id": self.model_call_id,
            "attempt_id": self.attempt_id,
            "context_manifest_id": self.context_manifest_id,
            "action_id": self.action_id,
            "approval_id": self.approval_id,
            "artifact_id": self.artifact_id,
            "verifier_id": self.verifier_id,
            "remote_task_id": self.remote_task_id,
            "trace_links": [item.to_dict() for item in self.trace_links],
            "kind": self.kind,
            "name": self.name,
            "payload": dict(self.payload),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "EventEnvelope":
        payload = raw.get("payload") or {}
        trace_state_raw = raw.get("trace_state")
        trace_state = (
            dict(trace_state_raw)
            if isinstance(trace_state_raw, Mapping) else {})
        return cls(
            run_id=str(raw.get("run_id") or ""),
            sequence=int(raw.get("sequence") or 0),
            timestamp=float(raw.get("timestamp") or 0.0),
            kind=str(raw.get("kind") or "unknown"),
            name=str(raw.get("name") or "unknown"),
            payload=dict(payload) if isinstance(payload, Mapping) else {},
            source_timestamp=float(raw.get("source_timestamp") or 0.0),
            observed_at=float(raw.get("observed_at") or 0.0),
            event_id=str(raw.get("event_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            turn_id=str(raw.get("turn_id") or ""),
            step=int(raw.get("step") or 0),
            span_id=str(raw.get("span_id") or ""),
            parent_span_id=str(raw.get("parent_span_id") or ""),
            trace_id=str(raw.get("trace_id") or ""),
            traceparent=str(raw.get("traceparent") or ""),
            trace_state={
                str(key): str(value)
                for key, value in trace_state.items()
            },
            parent_event_id=str(raw.get("parent_event_id") or ""),
            model_call_id=str(raw.get("model_call_id") or ""),
            attempt_id=str(raw.get("attempt_id") or ""),
            context_manifest_id=str(raw.get("context_manifest_id") or ""),
            action_id=str(raw.get("action_id") or ""),
            approval_id=str(raw.get("approval_id") or ""),
            artifact_id=str(raw.get("artifact_id") or ""),
            verifier_id=str(raw.get("verifier_id") or ""),
            remote_task_id=str(raw.get("remote_task_id") or ""),
            trace_links=_trace_links(raw.get("trace_links")),
            schema_version=int(raw.get("schema_version") or SCHEMA_VERSION),
        )


@dataclass(frozen=True)
class RunManifest:
    """Immutable identity and experiment context frozen at run start."""

    run_id: str
    started_at: float
    workspace_root: str
    code_version: str
    provider: str
    model: str
    run_mode: str
    permission_mode: str
    config_hash: str
    tool_catalog_hash: str
    tool_names: tuple[str, ...] = ()
    session_id: str = ""
    experiment_id: str = ""
    experiment_name: str = ""
    experiment_hash: str = ""
    experiment_knobs: Mapping[str, object] = field(default_factory=dict)
    runtime_release: Mapping[str, object] | RuntimeReleaseManifest | None = None
    trace_id: str = ""
    traceparent: str = ""
    trace_state: Mapping[str, str] = field(default_factory=dict)
    trace_links: tuple[TraceLink, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "tool_names", tuple(self.tool_names))
        object.__setattr__(
            self,
            "trace_links",
            _trace_links(self.trace_links),
        )
        object.__setattr__(
            self, "experiment_knobs",
            MappingProxyType(dict(self.experiment_knobs)))
        release = self.runtime_release
        if isinstance(release, Mapping):
            release = RuntimeReleaseManifest.from_dict(release)
        object.__setattr__(self, "runtime_release", release)
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))
        if self.traceparent:
            trace = TraceContext.from_traceparent(
                self.traceparent, trace_state=self.trace_state)
            trace_id = trace.trace_id
            traceparent = trace.traceparent
        else:
            trace = TraceContext.new_root(seed=self.run_id)
            trace_id = trace.trace_id
            traceparent = trace.traceparent
        object.__setattr__(
            self, "trace_id", str(self.trace_id or trace_id))
        object.__setattr__(self, "traceparent", traceparent)
        object.__setattr__(
            self, "trace_state",
            MappingProxyType(dict(self.trace_state) or dict(trace.trace_state)),
        )

    @property
    def manifest_hash(self) -> str:
        return stable_hash(self.to_dict(include_hash=False))

    def to_dict(self, *, include_hash: bool = True) -> dict[str, Any]:
        record: dict[str, Any] = {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "started_at": self.started_at,
            "workspace_root": self.workspace_root,
            "code_version": self.code_version,
            "provider": self.provider,
            "model": self.model,
            "run_mode": self.run_mode,
            "permission_mode": self.permission_mode,
            "config_hash": self.config_hash,
            "tool_catalog_hash": self.tool_catalog_hash,
            "tool_names": list(self.tool_names),
            "session_id": self.session_id,
            "experiment_id": self.experiment_id,
            "experiment_name": self.experiment_name,
            "experiment_hash": self.experiment_hash,
            "experiment_knobs": dict(self.experiment_knobs),
            "runtime_release": (
                self.runtime_release.to_dict()
                if isinstance(self.runtime_release, RuntimeReleaseManifest)
                else None
            ),
            "runtime_release_id": (
                self.runtime_release.release_id
                if isinstance(self.runtime_release, RuntimeReleaseManifest)
                else ""
            ),
            "runtime_release_hash": (
                self.runtime_release.release_hash
                if isinstance(self.runtime_release, RuntimeReleaseManifest)
                else ""
            ),
            "trace_id": self.trace_id,
            "traceparent": self.traceparent,
            "trace_state": dict(self.trace_state),
            "trace_links": [item.to_dict() for item in self.trace_links],
            "metadata": dict(self.metadata),
        }
        if include_hash:
            record["manifest_hash"] = self.manifest_hash
        return record

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "RunManifest":
        names = raw.get("tool_names") or ()
        knobs = raw.get("experiment_knobs") or {}
        metadata = raw.get("metadata") or {}
        release = raw.get("runtime_release")
        trace_state = raw.get("trace_state")
        trace_links = raw.get("trace_links")
        return cls(
            run_id=str(raw.get("run_id") or ""),
            started_at=float(raw.get("started_at") or 0.0),
            workspace_root=str(raw.get("workspace_root") or ""),
            code_version=str(raw.get("code_version") or ""),
            provider=str(raw.get("provider") or ""),
            model=str(raw.get("model") or ""),
            run_mode=str(raw.get("run_mode") or ""),
            permission_mode=str(raw.get("permission_mode") or ""),
            config_hash=str(raw.get("config_hash") or ""),
            tool_catalog_hash=str(raw.get("tool_catalog_hash") or ""),
            tool_names=tuple(str(item) for item in names)
            if isinstance(names, (list, tuple)) else (),
            session_id=str(raw.get("session_id") or ""),
            experiment_id=str(raw.get("experiment_id") or ""),
            experiment_name=str(raw.get("experiment_name") or ""),
            experiment_hash=str(raw.get("experiment_hash") or ""),
            experiment_knobs=dict(knobs) if isinstance(knobs, Mapping) else {},
            runtime_release=(
                RuntimeReleaseManifest.from_dict(release)
                if isinstance(release, Mapping) else None
            ),
            trace_id=str(raw.get("trace_id") or ""),
            traceparent=str(raw.get("traceparent") or ""),
            trace_state=(
                dict(trace_state)
                if isinstance(trace_state, Mapping) else {}),
            trace_links=_trace_links(trace_links),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
            schema_version=int(raw.get("schema_version") or SCHEMA_VERSION),
        )


def interaction_log_records(
    event: AgentEvent,
    *,
    run_id: str = "",
    trace_id: str = "",
    span_id: str = "",
) -> tuple[LogRecord, ...]:
    """Build full-content LLM/tool interaction logs from raw AgentEvents."""
    if isinstance(event, LLMResponseReceived):
        messages = history_to_dicts(list(event.request_messages))
        tools = [
            dict(item) for item in event.request_tools
            if isinstance(item, Mapping)
        ]
        completion = message_to_dict(event.message)
        completion_text = event.message.content or ""
        prompt_chars = sum(
            len(str(item.get("content") or ""))
            for item in messages
        )
        attributes: dict[str, object] = {
            "interaction_type": "llm",
            "provider": event.provider,
            "model": event.model,
            "call_id": event.call_id,
            "attempt_id": event.attempt_id,
            "prompt_messages": messages,
            "prompt_tools": tools,
            "completion_text": completion_text,
            "completion_message": completion,
            "usage": dict(event.usage),
            "prompt_message_count": len(messages),
            "prompt_chars": prompt_chars,
            "completion_chars": len(completion_text),
        }
        return (LogRecord(
            timestamp=float(event.source_timestamp or event.observed_at or time.time()),
            severity=LogSeverity.INFO,
            message=(
                f"LLM interaction {event.provider or '?'}/"
                f"{event.model or '?'} call={event.call_id or '-'} · "
                f"{len(messages)} messages → {len(completion_text)} chars"),
            logger="krelcode.llm.interaction",
            source="llm_interaction",
            run_id=run_id,
            trace_id=event.trace_id or trace_id,
            span_id=event.span_id or event.attempt_id or span_id,
            task_id=event.business_task_id or event.task_id,
            step=max(0, int(event.step or 0)),
            attributes=attributes,
            metadata={
                "call_id": event.call_id,
                "attempt_id": event.attempt_id,
                "turn_id": event.turn_id,
                "session_id": event.session_id,
            },
        ),)
    if isinstance(event, ToolCallCompleted):
        tool_call = event.tool_call
        arguments = (
            dict(tool_call.arguments)
            if isinstance(tool_call.arguments, Mapping) else {})
        execution = dict(event.execution)
        diagnostics = dict(event.diagnostics)
        data = dict(event.data)
        blocks = [tool_block_to_dict(item) for item in event.blocks]
        output = event.full_content or event.content
        status = str(execution.get("status") or "")
        side_effect = {
            "observed": execution.get("side_effect_observed"),
            "environment": execution.get("environment"),
            "artifact_refs": execution.get("artifact_refs"),
            "raw_result_ref": execution.get("raw_result_ref"),
            "logs_ref": execution.get("logs_ref"),
            "evidence_digest": execution.get("evidence_digest"),
            "evidence_keys": execution.get("evidence_keys"),
            "data": data,
            "diagnostics": diagnostics,
            "execution_status": status,
            "error_category": execution.get("error_category"),
        }
        attributes = {
            "interaction_type": "tool",
            "tool_call_id": tool_call.id,
            "tool_name": tool_call.name,
            "input": arguments,
            "arguments": arguments,
            "output": output,
            "output_blocks": blocks,
            "data": data,
            "execution": execution,
            "diagnostics": diagnostics,
            "side_effects": side_effect,
            "side_effect_observed": execution.get("side_effect_observed"),
            "artifact_refs": execution.get("artifact_refs"),
            "environment": execution.get("environment"),
            "is_error": bool(event.is_error),
            "status": status,
            "error_category": execution.get("error_category"),
            "input_chars": len(json.dumps(
                arguments, ensure_ascii=False, default=str)),
            "output_chars": len(output),
        }
        return (LogRecord(
            timestamp=float(event.source_timestamp or event.observed_at or time.time()),
            severity=(
                LogSeverity.ERROR if event.is_error else LogSeverity.INFO),
            message=(
                f"tool {tool_call.name or 'unknown'} {status or 'completed'} · "
                f"input {len(json.dumps(arguments, ensure_ascii=False, default=str))} chars · "
                f"output {len(output)} chars · "
                f"side_effect={execution.get('side_effect_observed')}"),
            logger="krelcode.tool.execution",
            source="tool_execution",
            run_id=run_id,
            trace_id=event.trace_id or trace_id,
            span_id=event.span_id or tool_call.id or span_id,
            task_id=event.task_id,
            agent_id=event.agent_id,
            attributes=attributes,
            metadata={
                "tool_call_id": tool_call.id,
                "action_id": execution.get("action_id"),
                "tool_name": tool_call.name,
            },
        ),)
    return ()


_LOG_EVENTS = frozenset({
    "run_started",
    "run_finished",
    "run_failed",
    "run_cancelled",
    "error_occurred",
    "error_classified",
    "tool_call_completed",
    "llm_attempt_completed",
    "permission_denied",
    "hook_triggered",
    "security_decision_recorded",
    "side_effect_confirmation_required",
    "budget_threshold_reached",
    "resource_pressure_decided",
    "recovery_decided",
    "acceptance_evaluated",
    "task_state_changed",
    "subagent_finished",
    "shell_job_finished",
})


def log_records_from_event(envelope: EventEnvelope) -> tuple[LogRecord, ...]:
    """Project significant execution events into content-light logs."""
    name = envelope.name
    if name not in _LOG_EVENTS:
        return ()
    payload = envelope.payload
    if name in {"tool_call_completed"} and not bool(payload.get("is_error")):
        return ()
    if name == "acceptance_evaluated":
        if _acceptance_status(payload) == "passed":
            return ()
    if name == "llm_attempt_completed":
        outcome = str(payload.get("outcome") or "").lower()
        error_kind = str(payload.get("error_kind") or "").lower()
        if outcome in {"completed", "success", "succeeded"} and not error_kind:
            return ()
    if name == "hook_triggered" and not bool(payload.get("blocked")):
        return ()
    if name == "security_decision_recorded":
        security = payload.get("security")
        decision = str(
            dict(security).get("decision") if isinstance(security, Mapping)
            else "").lower()
        if "deny" not in decision:
            return ()
    if name == "subagent_finished":
        status = str(payload.get("status") or "").lower()
        if status in {"succeeded", "completed", "success"}:
            return ()
    if name == "shell_job_finished":
        exit_code = payload.get("exit_code")
        if exit_code in (None, 0, "0"):
            return ()
    severity = _event_log_severity(name, payload)
    return (LogRecord(
        timestamp=float(
            envelope.source_timestamp or envelope.timestamp or 0.0),
        severity=severity,
        message=_event_log_message(envelope),
        logger=f"krelcode.event.{envelope.kind or 'event'}.{name}",
        source="observability_event",
        run_id=envelope.run_id,
        trace_id=envelope.trace_id,
        span_id=envelope.span_id,
        task_id=str(
            payload.get("task_id")
            or payload.get("business_task_id")
            or ""),
        agent_id=str(payload.get("agent_id") or ""),
        step=int(envelope.step or payload.get("step") or 0),
        attributes=_event_log_attributes(envelope),
        metadata={"event_id": envelope.event_id, "name": name},
    ),)


def _acceptance_mapping(payload: Mapping[str, object]) -> Mapping[str, object]:
    acceptance = payload.get("acceptance")
    return acceptance if isinstance(acceptance, Mapping) else payload


def _acceptance_status(payload: Mapping[str, object]) -> str:
    acceptance = _acceptance_mapping(payload)
    status = str(acceptance.get("status") or "").strip().lower()
    if status:
        return status
    passed = acceptance.get("passed")
    if passed is True:
        return "passed"
    if passed is False:
        return "failed"
    return "unknown"


def _event_log_severity(
    name: str,
    payload: Mapping[str, object],
) -> LogSeverity:
    if name in {"run_failed", "error_occurred", "side_effect_confirmation_required"}:
        return LogSeverity.ERROR
    if name == "error_classified":
        category = str(payload.get("category") or "").lower()
        code = str(payload.get("code") or "").lower()
        if category == "performance" or code == "subscriber_slow":
            return LogSeverity.WARNING
        return (
            LogSeverity.WARNING
            if bool(payload.get("retryable")) else LogSeverity.ERROR
        )
    if name == "tool_call_completed":
        return LogSeverity.ERROR
    if name == "llm_attempt_completed":
        action = str(payload.get("recovery_action") or "").lower()
        return (
            LogSeverity.WARNING
            if "retry" in action or "fallback" in action
            else LogSeverity.ERROR
        )
    if name == "run_cancelled":
        return LogSeverity.WARNING
    if name == "acceptance_evaluated":
        status = _acceptance_status(payload)
        return (
            LogSeverity.ERROR if status == "failed"
            else LogSeverity.WARNING
        )
    if name == "task_state_changed":
        state = str(payload.get("state") or "").lower()
        return (
            LogSeverity.ERROR if state == "failed"
            else LogSeverity.WARNING if state in {"partial", "cancelled"}
            else LogSeverity.INFO
        )
    if name in {
        "permission_denied", "hook_triggered", "security_decision_recorded",
        "budget_threshold_reached", "resource_pressure_decided",
        "recovery_decided", "acceptance_evaluated", "subagent_finished",
        "shell_job_finished",
    }:
        return LogSeverity.WARNING
    return LogSeverity.INFO


def _event_log_message(envelope: EventEnvelope) -> str:
    payload = envelope.payload
    name = envelope.name
    if name in {"error_occurred", "error_classified"}:
        details = payload.get("details")
        details = details if isinstance(details, Mapping) else {}
        parts = [
            str(payload.get("category") or ""),
            str(payload.get("code") or ""),
            str(payload.get("error") or payload.get("message") or ""),
        ]
        subscriber = str(details.get("subscriber") or "")
        if subscriber:
            parts.append(f"subscriber={subscriber}")
        detail = str(details.get("detail") or "")
        if detail:
            parts.append(detail)
        return " · ".join(item for item in parts if item) or name
    if name == "tool_call_completed":
        tool_call = payload.get("tool_call")
        tool_name = (
            str(tool_call.get("name") or "")
            if isinstance(tool_call, Mapping) else ""
        )
        execution = payload.get("execution")
        category = (
            str(execution.get("error_category") or "")
            if isinstance(execution, Mapping) else ""
        )
        return f"tool {tool_name or 'unknown'} failed" + (
            f": {category}" if category else "")
    if name == "llm_attempt_completed":
        return (
            f"LLM attempt {payload.get('provider') or '?'}/"
            f"{payload.get('model') or '?'} "
            f"{payload.get('outcome') or 'error'}"
            + (f": {payload.get('error_kind')}" if payload.get(
                "error_kind") else "")
        )
    if name == "run_started":
        return f"run started task={payload.get('task_id') or '-'}"
    if name == "run_finished":
        return "run finished"
    if name == "run_failed":
        return f"run failed: {payload.get('reason') or payload.get('error') or ''}"
    if name == "run_cancelled":
        return f"run cancelled: {payload.get('reason') or ''}"
    if name == "task_state_changed":
        return (
            f"task {payload.get('task_id') or '-'} -> "
            f"{payload.get('state') or 'unknown'}"
            + (f" ({payload.get('reason')})" if payload.get("reason") else "")
        )
    if name == "acceptance_evaluated":
        acceptance = _acceptance_mapping(payload)
        status = _acceptance_status(payload)
        raw_checks = acceptance.get("checks")
        checks = raw_checks if isinstance(raw_checks, (list, tuple)) else ()
        failed = [
            check for check in checks
            if isinstance(check, Mapping) and not bool(check.get("passed"))
        ]
        parts = [f"acceptance {status}"]
        reason = str(acceptance.get("reason") or "").strip()
        if reason:
            parts.append(reason)
        if failed:
            parts.append("; ".join(
                f"{check.get('criterion') or 'check'}: "
                f"{check.get('reason') or 'failed'}"
                for check in failed[:5]
            ))
        return " · ".join(parts)
    if name == "recovery_decided":
        return (
            f"recovery strategy={payload.get('strategy') or '?'} "
            f"retryable={bool(payload.get('retryable'))}"
        )
    if name == "subagent_finished":
        return f"subagent {payload.get('agent_id') or '?'} finished: {payload.get('status') or ''}"
    if name == "shell_job_finished":
        return f"shell job {payload.get('job_id') or '?'} exit={payload.get('exit_code')}"
    if name == "side_effect_confirmation_required":
        return (
            f"side effect {payload.get('effect_id') or '?'} "
            f"{payload.get('kind') or '?'}/{payload.get('resource') or '?'} "
            f"status={payload.get('status') or 'unknown'}: "
            f"{payload.get('reason') or ''}")
    return name


def _event_log_attributes(
    envelope: EventEnvelope,
) -> dict[str, object]:
    payload = envelope.payload
    attributes: dict[str, object] = {
        "event_name": envelope.name,
        "event_kind": envelope.kind,
    }
    for key in (
        "category", "code", "error_kind", "error_type", "provider", "model",
        "outcome", "retryable", "recovery_action", "side_effect_status",
        "state", "reason", "strategy", "loop_phase", "resource",
        "pressure_ratio", "threshold", "exit_code", "status",
        "max_steps", "step", "task_type", "effect_id", "kind",
        "resource", "tool_call_id", "action_id",
    ):
        value = payload.get(key)
        if isinstance(value, (str, int, float, bool)) and str(value) != "":
            attributes[key] = value
    if envelope.name == "acceptance_evaluated":
        acceptance = _acceptance_mapping(payload)
        if acceptance:
            checks = acceptance.get("checks")
            checks = (
                list(checks) if isinstance(checks, (list, tuple)) else [])
            evidence = acceptance.get("evidence")
            attributes.update({
                "acceptance_status": _acceptance_status(payload),
                "acceptance_reason": str(acceptance.get("reason") or ""),
                "acceptance_check_count": len(checks),
                "acceptance_failed_checks": [
                    {
                        "criterion": item.get("criterion"),
                        "reason": item.get("reason"),
                    }
                    for item in checks
                    if isinstance(item, Mapping)
                    and not bool(item.get("passed"))
                ],
                "acceptance_evidence_count": len(
                    evidence if isinstance(evidence, (list, tuple)) else ()),
            })
    details = payload.get("details")
    if isinstance(details, Mapping):
        for key in ("subscriber", "event_type", "failure_kind", "failure_count", "detail"):
            value = details.get(key)
            if isinstance(value, (str, int, float, bool)) and str(value) != "":
                attributes[f"details_{key}"] = value
    tool_call = payload.get("tool_call")
    if isinstance(tool_call, Mapping):
        attributes["tool_name"] = str(tool_call.get("name") or "")
    execution = payload.get("execution")
    if isinstance(execution, Mapping):
        for key in ("runtime", "status", "error_category", "duration_ms"):
            value = execution.get(key)
            if isinstance(value, (str, int, float, bool)) and str(value) != "":
                attributes[f"execution_{key}"] = value
    return attributes


def _trace_links(value: object) -> tuple[TraceLink, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    output: list[TraceLink] = []
    for item in value:
        if isinstance(item, TraceLink):
            output.append(item)
        elif isinstance(item, Mapping):
            try:
                output.append(TraceLink.from_dict(item))
            except (TypeError, ValueError):
                continue
    return tuple(output)


__all__ = [
    "EventEnvelope",
    "LogRecord",
    "LogSeverity",
    "RunManifest",
    "interaction_log_records",
    "log_records_from_event",
    "RuntimeReleaseManifest",
    "SCHEMA_VERSION",
    "RUNTIME_RELEASE_SCHEMA_VERSION",
    "stable_hash",
    "utc_timestamp",
]
