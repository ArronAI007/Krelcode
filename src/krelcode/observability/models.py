"""Stable, provider-neutral observability records."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Optional

from krelcode.contracts.runtime_release import (
    RUNTIME_RELEASE_SCHEMA_VERSION,
    RuntimeReleaseManifest,
)
from krelcode.contracts.observability_metrics import (
    LogRecord,
    LogSeverity,
    parse_log_severity,
    severity_rank,
)
from krelcode.contracts.trace import TraceContext, TraceLink
from krelcode.core.redact import SecretRedactor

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


def _append_log_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    encoded = json.dumps(
        record, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str,
    ) + "\n"
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
        os.chmod(path, 0o600)
    except Exception:
        raise


class LocalLogSink:
    """Append-only, redacted structured evaluation log store."""

    def __init__(
        self,
        path: Path,
        *,
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self.path = Path(path)
        self.redactor = redactor
        self._lock = threading.RLock()

    def append(self, record: LogRecord) -> LogRecord:
        with self._lock:
            payload = record.to_dict()
            if self.redactor is not None:
                rendered = self.redactor.redact(json.dumps(
                    payload, ensure_ascii=False, sort_keys=True,
                    default=str))
                decoded = json.loads(rendered)
                payload = decoded if isinstance(decoded, dict) else payload
            _append_log_jsonl(self.path, payload)
            return LogRecord.from_mapping(payload)

    def record(
        self,
        *,
        severity: LogSeverity | str = LogSeverity.INFO,
        message: str,
        logger: str = "",
        source: str = "application",
        run_id: str = "",
        trace_id: str = "",
        span_id: str = "",
        task_id: str = "",
        agent_id: str = "",
        step: int = 0,
        attributes: Optional[Mapping[str, object]] = None,
        metadata: Optional[Mapping[str, object]] = None,
    ) -> LogRecord:
        return self.append(LogRecord(
            timestamp=time.time(),
            severity=severity,
            message=message,
            logger=logger,
            source=source,
            run_id=run_id,
            trace_id=trace_id,
            span_id=span_id,
            task_id=task_id,
            agent_id=agent_id,
            step=step,
            attributes=attributes or {},
            metadata=metadata or {},
        ))

    def append_event(
        self,
        envelope: EventEnvelope,
    ) -> tuple[LogRecord, ...]:
        return tuple(
            self.append(record)
            for record in log_records_from_event(envelope)
        )

    def list(
        self,
        *,
        limit: int = 500,
        run_id: str = "",
        trace_id: str = "",
        severity_min: str = "",
        source: str = "",
        logger: str = "",
        query_text: str = "",
    ) -> tuple[LogRecord, ...]:
        return read_log_records(
            self.path,
            limit=limit,
            run_id=run_id,
            trace_id=trace_id,
            severity_min=severity_min,
            source=source,
            logger=logger,
            query_text=query_text,
        )


class StructuredLogHandler(logging.Handler):
    """Bridge Python logging records into the local evaluation log sink."""

    def __init__(
        self,
        sink: LocalLogSink,
        level: int = logging.WARNING,
    ) -> None:
        super().__init__(level)
        self.sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        try:
            attributes = {
                key: value for key in (
                    "run_id", "trace_id", "span_id", "task_id",
                    "agent_id", "step",
                )
                if (value := getattr(record, key, None)) not in (None, "")
            }
            self.sink.record(
                severity=record.levelname.lower(),
                message=record.getMessage(),
                logger=record.name,
                source="python_logging",
                run_id=str(getattr(record, "run_id", "") or ""),
                trace_id=str(getattr(record, "trace_id", "") or ""),
                span_id=str(getattr(record, "span_id", "") or ""),
                task_id=str(getattr(record, "task_id", "") or ""),
                agent_id=str(getattr(record, "agent_id", "") or ""),
                step=int(getattr(record, "step", 0) or 0),
                attributes=attributes,
            )
        except Exception:
            self.handleError(record)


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


def _event_log_severity(
    name: str,
    payload: Mapping[str, object],
) -> LogSeverity:
    if name in {"run_failed", "error_occurred", "side_effect_confirmation_required"}:
        return LogSeverity.ERROR
    if name == "error_classified":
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
        return " · ".join(item for item in (
            str(payload.get("category") or ""),
            str(payload.get("code") or ""),
            str(payload.get("error") or payload.get("message") or ""),
        ) if item) or name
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
        acceptance = payload.get("acceptance")
        passed = (
            acceptance.get("passed")
            if isinstance(acceptance, Mapping) else None)
        return f"acceptance {'passed' if passed else 'failed'}"
    if name == "recovery_decided":
        return (
            f"recovery strategy={payload.get('strategy') or '?'} "
            f"retryable={bool(payload.get('retryable'))}"
        )
    if name == "subagent_finished":
        return f"subagent {payload.get('agent_id') or '?'} finished: {payload.get('status') or ''}"
    if name == "shell_job_finished":
        return f"shell job {payload.get('job_id') or '?'} exit={payload.get('exit_code')}"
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
        "max_steps", "step", "task_type",
    ):
        value = payload.get(key)
        if isinstance(value, (str, int, float, bool)) and str(value) != "":
            attributes[key] = value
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


def filter_log_records(
    records: Iterable[LogRecord],
    *,
    limit: int = 500,
    run_id: str = "",
    trace_id: str = "",
    severity_min: str = "",
    source: str = "",
    logger: str = "",
    query_text: str = "",
) -> tuple[LogRecord, ...]:
    minimum_rank = (
        severity_rank(severity_min) if severity_min.strip() else -1)
    needle = query_text.strip().lower()
    output: list[LogRecord] = []
    for record in records:
        if run_id and record.run_id != run_id:
            continue
        if trace_id and record.trace_id != trace_id:
            continue
        if minimum_rank >= 0 and record.rank < minimum_rank:
            continue
        if source and record.source != source:
            continue
        if logger and logger not in record.logger:
            continue
        if needle and needle not in (
            record.message + " " + json.dumps(
                dict(record.attributes), default=str)
        ).lower():
            continue
        output.append(record)
        if len(output) >= max(1, int(limit)):
            break
    return tuple(output)


def read_log_records(
    path: Path,
    *,
    limit: int = 500,
    run_id: str = "",
    trace_id: str = "",
    severity_min: str = "",
    source: str = "",
    logger: str = "",
    query_text: str = "",
) -> tuple[LogRecord, ...]:
    file_path = Path(path)
    if not file_path.is_file():
        return ()
    try:
        lines = file_path.read_text(
            encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ()
    minimum_rank = (
        severity_rank(severity_min) if severity_min.strip() else -1)
    needle = query_text.strip().lower()
    output: list[LogRecord] = []
    for line in reversed(lines):
        if len(output) >= max(1, int(limit)):
            break
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            if not isinstance(raw, Mapping):
                continue
            record = LogRecord.from_mapping(raw)
        except (ValueError, TypeError, json.JSONDecodeError):
            continue
        if run_id and record.run_id != run_id:
            continue
        if trace_id and record.trace_id != trace_id:
            continue
        if minimum_rank >= 0 and record.rank < minimum_rank:
            continue
        if source and record.source != source:
            continue
        if logger and logger not in record.logger:
            continue
        if needle and needle not in (
            record.message + " " + json.dumps(
                dict(record.attributes), default=str)
        ).lower():
            continue
        output.append(record)
    return tuple(output)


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
    "LocalLogSink",
    "LogRecord",
    "LogSeverity",
    "RunManifest",
    "StructuredLogHandler",
    "filter_log_records",
    "log_records_from_event",
    "read_log_records",
    "RuntimeReleaseManifest",
    "SCHEMA_VERSION",
    "RUNTIME_RELEASE_SCHEMA_VERSION",
    "stable_hash",
    "utc_timestamp",
]
