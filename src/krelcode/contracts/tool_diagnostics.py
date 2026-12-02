"""Read-only Tool and Sandbox execution diagnosis contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping


def _text(value: object) -> str:
    return str(value or "").strip()


def _float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return max(0.0, float(str(value or 0.0)))
    except (TypeError, ValueError):
        return 0.0


def _optional_float(value: object) -> float | None:
    if value in (None, ""):
        return None
    parsed = _float(value)
    return parsed if parsed > 0 else None


def _int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(str(value or 0)))
    except (TypeError, ValueError):
        return 0


def _optional_int(value: object) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return int(value)
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _optional_bool(value: object) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    normalized = _text(value).lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return None


@dataclass(frozen=True)
class ToolDiagnosticEvent:
    """One content-light event used to explain a tool execution."""

    event_id: str
    name: str
    phase: str
    status: str = ""
    source_timestamp: float = 0.0
    observed_at: float = 0.0
    duration_ms: float | None = None
    evidence_ids: tuple[str, ...] = ()
    attributes: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("event_id", "name", "phase", "status"):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(
            self, "source_timestamp",
            _float(self.source_timestamp))
        object.__setattr__(self, "observed_at", _float(self.observed_at))
        object.__setattr__(
            self, "duration_ms", _optional_float(self.duration_ms))
        object.__setattr__(
            self,
            "evidence_ids",
            tuple(dict.fromkeys(
                _text(item) for item in self.evidence_ids if _text(item))),
        )
        object.__setattr__(
            self, "attributes", MappingProxyType(dict(self.attributes)))

    def to_dict(self) -> dict[str, object]:
        return {
            "event_id": self.event_id,
            "name": self.name,
            "phase": self.phase,
            "status": self.status,
            "source_timestamp": self.source_timestamp,
            "observed_at": self.observed_at,
            "duration_ms": self.duration_ms,
            "evidence_ids": list(self.evidence_ids),
            "attributes": dict(self.attributes),
        }


@dataclass(frozen=True)
class ToolExecutionTiming:
    """Source and observed timing retained separately."""

    requested_at: float = 0.0
    request_observed_at: float = 0.0
    execution_started_at: float = 0.0
    execution_ended_at: float = 0.0
    completion_source_at: float = 0.0
    completion_observed_at: float = 0.0
    pre_execution_ms: float | None = None
    execution_ms: float | None = None
    post_execution_ms: float | None = None
    end_to_end_ms: float | None = None
    basis: str = "unknown"

    def __post_init__(self) -> None:
        for name in (
            "requested_at",
            "request_observed_at",
            "execution_started_at",
            "execution_ended_at",
            "completion_source_at",
            "completion_observed_at",
        ):
            object.__setattr__(
                self, name, _float(getattr(self, name)))
        for name in (
            "pre_execution_ms",
            "execution_ms",
            "post_execution_ms",
            "end_to_end_ms",
        ):
            object.__setattr__(
                self, name, _optional_float(getattr(self, name)))
        object.__setattr__(
            self, "basis", _text(self.basis) or "unknown")

    def to_dict(self) -> dict[str, object]:
        return {
            "requested_at": self.requested_at,
            "request_observed_at": self.request_observed_at,
            "execution_started_at": self.execution_started_at,
            "execution_ended_at": self.execution_ended_at,
            "completion_source_at": self.completion_source_at,
            "completion_observed_at": self.completion_observed_at,
            "pre_execution_ms": self.pre_execution_ms,
            "execution_ms": self.execution_ms,
            "post_execution_ms": self.post_execution_ms,
            "end_to_end_ms": self.end_to_end_ms,
            "basis": self.basis,
        }


@dataclass(frozen=True)
class ProcessTreeEntry:
    pid: int
    parent_pid: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "pid", _int(self.pid))
        object.__setattr__(
            self, "parent_pid", _int(self.parent_pid))

    def to_dict(self) -> dict[str, int]:
        return {"pid": self.pid, "parent_pid": self.parent_pid}


@dataclass(frozen=True)
class CommandTerminationFacts:
    """Observable facts for one foreground command."""

    termination: str = "unknown"
    exit_code: int | None = None
    signal: str = ""
    signal_number: int | None = None
    timed_out: bool = False
    cancelled: bool = False
    oom: bool | None = None
    root_pid: int = 0
    parent_pid: int = 0
    process_group_id: int = 0
    process_tree: tuple[ProcessTreeEntry, ...] = ()
    duration_ms: float | None = None
    output_bytes: int = 0
    output_truncated: bool = False
    resource_usage: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "termination", _text(self.termination) or "unknown")
        object.__setattr__(self, "exit_code", _optional_int(self.exit_code))
        object.__setattr__(self, "signal", _text(self.signal))
        object.__setattr__(
            self, "signal_number", _optional_int(self.signal_number))
        for name in ("timed_out", "cancelled"):
            object.__setattr__(self, name, bool(getattr(self, name)))
        object.__setattr__(self, "oom", _optional_bool(self.oom))
        for name in ("root_pid", "parent_pid", "process_group_id"):
            object.__setattr__(
                self, name, _int(getattr(self, name)))
        object.__setattr__(
            self, "process_tree", tuple(self.process_tree))
        object.__setattr__(
            self, "duration_ms", _optional_float(self.duration_ms))
        object.__setattr__(
            self, "output_bytes", _int(self.output_bytes))
        object.__setattr__(
            self, "output_truncated", bool(self.output_truncated))
        resource_usage = {
            key: _float(value)
            for key, value in self.resource_usage.items()
            if _text(key)
        }
        object.__setattr__(
            self,
            "resource_usage",
            MappingProxyType(resource_usage),
        )

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "CommandTerminationFacts":
        tree = raw.get("process_tree")
        entries: list[ProcessTreeEntry] = []
        if isinstance(tree, (list, tuple)):
            for item in tree:
                if not isinstance(item, Mapping):
                    continue
                entries.append(ProcessTreeEntry(
                    pid=_int(item.get("pid")),
                    parent_pid=_int(item.get("parent_pid")),
                ))
        resources = raw.get("resource_usage")
        return cls(
            termination=_text(raw.get("termination")),
            exit_code=_optional_int(raw.get("exit_code")),
            signal=_text(raw.get("signal")),
            signal_number=_optional_int(raw.get("signal_number")),
            timed_out=bool(raw.get("timed_out")),
            cancelled=bool(raw.get("cancelled")),
            oom=_optional_bool(raw.get("oom")),
            root_pid=_int(raw.get("root_pid")),
            parent_pid=_int(raw.get("parent_pid")),
            process_group_id=_int(raw.get("process_group_id")),
            process_tree=tuple(entries),
            duration_ms=_optional_float(raw.get("duration_ms")),
            output_bytes=_int(raw.get("output_bytes")),
            output_truncated=bool(raw.get("output_truncated")),
            resource_usage=(
                dict(resources) if isinstance(resources, Mapping) else {}),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "termination": self.termination,
            "exit_code": self.exit_code,
            "signal": self.signal,
            "signal_number": self.signal_number,
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "oom": self.oom,
            "root_pid": self.root_pid,
            "parent_pid": self.parent_pid,
            "process_group_id": self.process_group_id,
            "process_tree": [item.to_dict() for item in self.process_tree],
            "duration_ms": self.duration_ms,
            "output_bytes": self.output_bytes,
            "output_truncated": self.output_truncated,
            "resource_usage": dict(self.resource_usage),
        }


@dataclass(frozen=True)
class EnvironmentStageFact:
    """One standardized Environment lifecycle stage."""

    environment_id: str
    phase: str
    action: str
    state: str = ""
    completed_at: float = 0.0
    source_timestamp: float = 0.0
    observed_at: float = 0.0
    duration_ms: float | None = None
    source_event_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("environment_id", "phase", "action", "state"):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        for name in ("completed_at", "source_timestamp", "observed_at"):
            object.__setattr__(
                self, name, _float(getattr(self, name)))
        object.__setattr__(
            self, "duration_ms", _optional_float(self.duration_ms))
        object.__setattr__(
            self,
            "source_event_ids",
            tuple(dict.fromkeys(
                _text(item)
                for item in self.source_event_ids
                if _text(item)
            )),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "environment_id": self.environment_id,
            "phase": self.phase,
            "action": self.action,
            "state": self.state,
            "completed_at": self.completed_at,
            "source_timestamp": self.source_timestamp,
            "observed_at": self.observed_at,
            "duration_ms": self.duration_ms,
            "source_event_ids": list(self.source_event_ids),
        }


@dataclass(frozen=True)
class RuntimeSideEffectRef:
    """A content-light reference to externally observed OS evidence."""

    evidence_id: str
    backend: str
    kind: str
    occurred_at: float = 0.0
    observed_at: float = 0.0
    pid: int = 0
    parent_pid: int = 0
    path: str = ""
    target: str = ""
    action: str = ""
    digest: str = ""

    def __post_init__(self) -> None:
        for name in (
            "evidence_id", "backend", "kind", "path", "target", "action",
            "digest",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        for name in ("occurred_at", "observed_at"):
            object.__setattr__(
                self, name, _float(getattr(self, name)))
        for name in ("pid", "parent_pid"):
            object.__setattr__(
                self, name, _int(getattr(self, name)))

    def to_dict(self) -> dict[str, object]:
        return {
            "evidence_id": self.evidence_id,
            "backend": self.backend,
            "kind": self.kind,
            "occurred_at": self.occurred_at,
            "observed_at": self.observed_at,
            "pid": self.pid,
            "parent_pid": self.parent_pid,
            "path": self.path,
            "target": self.target,
            "action": self.action,
            "digest": self.digest,
        }


@dataclass(frozen=True)
class InfrastructureBoundaryFact:
    kind: str
    runtime: str
    mcp_server: str = ""
    sandbox_backend: str = ""
    environment_id: str = ""

    def __post_init__(self) -> None:
        for name in (
            "kind", "runtime", "mcp_server", "sandbox_backend",
            "environment_id",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "runtime": self.runtime,
            "mcp_server": self.mcp_server,
            "sandbox_backend": self.sandbox_backend,
            "environment_id": self.environment_id,
        }


@dataclass(frozen=True)
class ToolExecutionDiagnosis:
    tool_call_id: str
    tool_name: str
    runtime: str = "unknown"
    status: str = "unknown"
    is_error: bool = False
    error_category: str = ""
    timing: ToolExecutionTiming = field(
        default_factory=ToolExecutionTiming)
    events: tuple[ToolDiagnosticEvent, ...] = ()
    environment_id: str = ""
    environment_stages: tuple[EnvironmentStageFact, ...] = ()
    command: CommandTerminationFacts | None = None
    side_effects: tuple[RuntimeSideEffectRef, ...] = ()
    infrastructure_boundaries: tuple[
        InfrastructureBoundaryFact, ...] = ()
    first_failure: ToolDiagnosticEvent | None = None
    dominant_stage: str = ""
    dominant_stage_ms: float | None = None
    source_event_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "tool_call_id", "tool_name", "runtime", "status",
            "error_category", "environment_id", "dominant_stage",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(self, "is_error", bool(self.is_error))
        object.__setattr__(
            self, "dominant_stage_ms",
            _optional_float(self.dominant_stage_ms))
        object.__setattr__(
            self,
            "source_event_ids",
            tuple(dict.fromkeys(
                _text(item)
                for item in self.source_event_ids
                if _text(item)
            )),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "runtime": self.runtime,
            "status": self.status,
            "is_error": self.is_error,
            "error_category": self.error_category,
            "timing": self.timing.to_dict(),
            "events": [item.to_dict() for item in self.events],
            "environment_id": self.environment_id,
            "environment_stages": [
                item.to_dict() for item in self.environment_stages],
            "command": self.command.to_dict() if self.command else None,
            "side_effects": [
                item.to_dict() for item in self.side_effects],
            "infrastructure_boundaries": [
                item.to_dict()
                for item in self.infrastructure_boundaries
            ],
            "first_failure": (
                self.first_failure.to_dict()
                if self.first_failure is not None else None
            ),
            "dominant_stage": self.dominant_stage,
            "dominant_stage_ms": self.dominant_stage_ms,
            "source_event_ids": list(self.source_event_ids),
        }


@dataclass(frozen=True)
class ToolExecutionDiagnosisReport:
    run_id: str
    trace_id: str
    tools: tuple[ToolExecutionDiagnosis, ...] = ()
    coverage: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _text(self.run_id))
        object.__setattr__(self, "trace_id", _text(self.trace_id))
        object.__setattr__(
            self, "coverage", MappingProxyType(dict(self.coverage)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "tool_count": len(self.tools),
            "tools": [item.to_dict() for item in self.tools],
            "coverage": dict(self.coverage),
            "metadata": dict(self.metadata),
        }


__all__ = [
    "CommandTerminationFacts",
    "EnvironmentStageFact",
    "InfrastructureBoundaryFact",
    "ProcessTreeEntry",
    "RuntimeSideEffectRef",
    "ToolDiagnosticEvent",
    "ToolExecutionDiagnosis",
    "ToolExecutionDiagnosisReport",
    "ToolExecutionTiming",
]
