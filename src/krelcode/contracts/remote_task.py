"""Remote Agent task contracts.

The contracts model a remote agent as a task, not as a synchronous function.
They are protocol-neutral and can represent A2A or a vendor-specific Agent API.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol, Sequence

from .application import ApplicationRequest
from .communication import (
    CommunicationContract,
    CommunicationGapStatus,
    CommunicationNegotiation,
    TransportBackpressure,
)
from .delegation import DelegationContract
from .loop import WaitCondition, WaitKind
from krelcode.contracts.runtime_state import RuntimeTaskStatus
from .remote_update import (
    RemoteAgentPushPort,
    RemoteAgentStreamingPort,
    RemoteAgentTrustEvidence,
    RemotePushRegistration,
    RemoteTaskUpdateMode,
    select_remote_update_mode,
)
from .trace import TraceContext










# re-exported from .remote_wire (public surface preserved)
from .remote_wire import (
    RemoteTaskAdmission as RemoteTaskAdmission,
    RemoteTaskBackpressureError as RemoteTaskBackpressureError,
    RemoteTaskControl as RemoteTaskControl,
    RemoteTaskEventKind as RemoteTaskEventKind,
    RemoteTaskStatus as RemoteTaskStatus,
)



@dataclass(frozen=True)
class RemoteRuntimeTaskProjection:
    remote_status: RemoteTaskStatus | str
    runtime_status: RuntimeTaskStatus | str
    wait_condition: Optional[WaitCondition] = None
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "remote_status", RemoteTaskStatus(self.remote_status))
        object.__setattr__(
            self, "runtime_status", RuntimeTaskStatus(self.runtime_status))
        object.__setattr__(
            self, "reason", str(self.reason or "").strip())

    def to_dict(self) -> dict[str, object]:
        return {
            "remote_status": RemoteTaskStatus(self.remote_status).value,
            "runtime_status": RuntimeTaskStatus(self.runtime_status).value,
            "wait_condition": (
                self.wait_condition.as_record()
                if self.wait_condition is not None else None),
            "reason": self.reason,
        }


def project_remote_runtime_status(
    snapshot: "RemoteTaskSnapshot",
) -> RemoteRuntimeTaskProjection:
    """Map remote Task state to a local projection without mutating Runtime."""
    status = RemoteTaskStatus(snapshot.status)
    remote_task_id = snapshot.binding.remote_task_id
    if status is RemoteTaskStatus.WAITING:
        return RemoteRuntimeTaskProjection(
            remote_status=status,
            runtime_status=RuntimeTaskStatus.WAITING,
            wait_condition=WaitCondition(
                kind=WaitKind.EXTERNAL_EVENT,
                request_id=remote_task_id,
                reason=snapshot.message or "remote agent waiting",
                resume_token=remote_task_id,
            ),
            reason=snapshot.message,
        )
    if status is RemoteTaskStatus.INPUT_REQUIRED:
        return RemoteRuntimeTaskProjection(
            remote_status=status,
            runtime_status=RuntimeTaskStatus.WAITING,
            wait_condition=WaitCondition(
                kind=WaitKind.USER_INPUT,
                request_id=remote_task_id,
                reason=snapshot.message or "remote agent input required",
                resume_token=remote_task_id,
            ),
            reason=snapshot.message,
        )
    if status is RemoteTaskStatus.PAUSED:
        return RemoteRuntimeTaskProjection(
            remote_status=status,
            runtime_status=RuntimeTaskStatus.PAUSED,
            reason=snapshot.message or "remote agent paused",
        )
    if status is RemoteTaskStatus.UNKNOWN:
        return RemoteRuntimeTaskProjection(
            remote_status=status,
            runtime_status=RuntimeTaskStatus.WAITING,
            wait_condition=WaitCondition(
                kind=WaitKind.EXTERNAL_EVENT,
                request_id=remote_task_id,
                reason=snapshot.message or "remote agent status unknown",
                resume_token=remote_task_id,
            ),
            reason=snapshot.message or "remote agent status unknown",
        )
    return RemoteRuntimeTaskProjection(
        remote_status=status,
        runtime_status={
            RemoteTaskStatus.SUBMITTED: RuntimeTaskStatus.QUEUED,
            RemoteTaskStatus.QUEUED: RuntimeTaskStatus.QUEUED,
            RemoteTaskStatus.RUNNING: RuntimeTaskStatus.RUNNING,
            RemoteTaskStatus.COMPLETED: RuntimeTaskStatus.COMPLETED,
            RemoteTaskStatus.FAILED: RuntimeTaskStatus.FAILED,
            RemoteTaskStatus.REJECTED: RuntimeTaskStatus.FAILED,
            RemoteTaskStatus.LOST: RuntimeTaskStatus.FAILED,
            RemoteTaskStatus.CANCELLED: RuntimeTaskStatus.CANCELLED,
        }[status],
        reason=snapshot.message,
    )








# re-exported from .remote_agent (public surface preserved)
from .remote_agent import (
    RemoteAgentDescriptor as RemoteAgentDescriptor,
    RemoteTaskBinding as RemoteTaskBinding,
    RemoteTaskRequest as RemoteTaskRequest,
    RemoteTaskSubmissionReceipt as RemoteTaskSubmissionReceipt,
)



@dataclass(frozen=True)
class RemoteTaskEvent:
    remote_task_id: str
    sequence: int
    kind: RemoteTaskEventKind | str
    status: RemoteTaskStatus | str | None = None
    message: str = ""
    artifact_refs: tuple[str, ...] = ()
    error_code: str = ""
    data: Mapping[str, object] = field(default_factory=dict)
    created_at: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "remote_task_id", str(self.remote_task_id or "").strip())
        if not self.remote_task_id:
            raise ValueError("RemoteTaskEvent.remote_task_id 不能为空")
        object.__setattr__(self, "sequence", max(0, int(self.sequence)))
        object.__setattr__(self, "kind", RemoteTaskEventKind(self.kind))
        if self.status is not None:
            object.__setattr__(self, "status", _status(self.status))
        object.__setattr__(self, "message", str(self.message or ""))
        object.__setattr__(self, "artifact_refs", _strings(self.artifact_refs))
        object.__setattr__(
            self, "error_code", str(self.error_code or "").strip())
        object.__setattr__(self, "data", MappingProxyType(dict(self.data)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at or 0.0)))

    def to_dict(self) -> dict[str, object]:
        return {
            "remote_task_id": self.remote_task_id,
            "sequence": self.sequence,
            "kind": RemoteTaskEventKind(self.kind).value,
            "status": (
                RemoteTaskStatus(self.status).value
                if self.status is not None else None
            ),
            "message": self.message,
            "artifact_refs": list(self.artifact_refs),
            "error_code": self.error_code,
            "data": dict(self.data),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class RemoteTaskEventPage:
    binding: RemoteTaskBinding
    events: tuple[RemoteTaskEvent, ...] = ()
    latest_sequence: int = 0
    requested_after_sequence: int | None = None
    retained_from_sequence: int = 0
    has_more: bool = False
    gap_status: CommunicationGapStatus | str = CommunicationGapStatus.NONE
    snapshot_required: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        events = tuple(self.events)
        latest = max(
            [self.binding.event_cursor, int(self.latest_sequence)]
            + [event.sequence for event in events]
        )
        object.__setattr__(self, "events", events)
        object.__setattr__(self, "latest_sequence", max(0, latest))
        requested_cursor = (
            self.binding.event_cursor
            if self.requested_after_sequence is None
            else max(0, int(self.requested_after_sequence)))
        object.__setattr__(
            self, "requested_after_sequence", requested_cursor)
        object.__setattr__(
            self, "retained_from_sequence",
            max(0, int(self.retained_from_sequence)))
        object.__setattr__(self, "has_more", bool(self.has_more))
        gap_status = CommunicationGapStatus(self.gap_status)
        if (
            gap_status is CommunicationGapStatus.NONE
            and self.retained_from_sequence > 0
            and requested_cursor + 1 < self.retained_from_sequence
        ):
            gap_status = CommunicationGapStatus.HISTORY_UNAVAILABLE
        if (
            gap_status is CommunicationGapStatus.NONE
            and requested_cursor > 0
            and events
            and events[0].sequence > requested_cursor + 1
        ):
            gap_status = CommunicationGapStatus.HISTORY_UNAVAILABLE
        object.__setattr__(self, "gap_status", gap_status)
        object.__setattr__(
            self,
            "snapshot_required",
            bool(
                self.snapshot_required
                or gap_status is not CommunicationGapStatus.NONE
            ),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def next_sequence(self) -> int:
        return self.events[-1].sequence if self.events else self.binding.event_cursor

    def advanced_binding(self) -> RemoteTaskBinding:
        return self.binding.advance(self.next_sequence)

    def to_dict(self) -> dict[str, object]:
        return {
            "binding": self.binding.to_dict(),
            "events": [event.to_dict() for event in self.events],
            "latest_sequence": self.latest_sequence,
            "requested_after_sequence": self.requested_after_sequence,
            "retained_from_sequence": self.retained_from_sequence,
            "has_more": self.has_more,
            "gap_status": CommunicationGapStatus(self.gap_status).value,
            "snapshot_required": self.snapshot_required,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class RemoteTaskResult:
    status: RemoteTaskStatus | str
    summary: str = ""
    structured_output: Mapping[str, object] = field(default_factory=dict)
    artifact_refs: tuple[str, ...] = ()
    evidence: Mapping[str, object] = field(default_factory=dict)
    budget_usage: Mapping[str, float] = field(default_factory=dict)
    contract_hash: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", RemoteTaskStatus(self.status))
        object.__setattr__(self, "summary", str(self.summary or ""))
        object.__setattr__(
            self,
            "structured_output",
            MappingProxyType(dict(self.structured_output)),
        )
        object.__setattr__(self, "artifact_refs", _strings(self.artifact_refs))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))
        object.__setattr__(
            self,
            "budget_usage",
            MappingProxyType({
                str(key): float(value)
                for key, value in self.budget_usage.items()
            }),
        )
        object.__setattr__(
            self, "contract_hash", str(self.contract_hash or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "status": RemoteTaskStatus(self.status).value,
            "summary": self.summary,
            "structured_output": dict(self.structured_output),
            "artifact_refs": list(self.artifact_refs),
            "evidence": dict(self.evidence),
            "budget_usage": dict(self.budget_usage),
            "contract_hash": self.contract_hash,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class RemoteTaskError:
    category: str
    message: str
    retryable: bool = False
    side_effect_observed: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "category", str(self.category or "remote_error").strip())
        object.__setattr__(self, "message", str(self.message or ""))
        object.__setattr__(self, "retryable", bool(self.retryable))
        object.__setattr__(
            self, "side_effect_observed", bool(self.side_effect_observed))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "category": self.category,
            "message": self.message,
            "retryable": self.retryable,
            "side_effect_observed": self.side_effect_observed,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class RemoteTaskSnapshot:
    binding: RemoteTaskBinding
    status: RemoteTaskStatus | str
    progress: float = 0.0
    message: str = ""
    result: Optional[RemoteTaskResult] = None
    error: Optional[RemoteTaskError] = None
    updated_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", RemoteTaskStatus(self.status))
        progress = min(1.0, max(0.0, float(self.progress)))
        object.__setattr__(self, "progress", progress)
        object.__setattr__(self, "message", str(self.message or ""))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at or 0.0)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def terminal(self) -> bool:
        return RemoteTaskStatus(self.status).terminal

    def to_dict(self) -> dict[str, object]:
        return {
            "binding": self.binding.to_dict(),
            "status": RemoteTaskStatus(self.status).value,
            "progress": self.progress,
            "message": self.message,
            "result": self.result.to_dict() if self.result is not None else None,
            "error": self.error.to_dict() if self.error is not None else None,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }


class RemoteAgentTransportPort(Protocol):
    """Protocol adapter for discovery, task execution and event streaming."""

    async def describe(self, agent_id: str) -> RemoteAgentDescriptor: ...

    async def submit(self, request: RemoteTaskRequest) -> RemoteTaskBinding: ...

    async def inspect(self, binding: RemoteTaskBinding) -> RemoteTaskSnapshot: ...

    async def events(
        self,
        binding: RemoteTaskBinding,
        *,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> RemoteTaskEventPage: ...

    async def control(
        self,
        binding: RemoteTaskBinding,
        action: RemoteTaskControl | str,
    ) -> RemoteTaskSnapshot: ...

    async def wait(
        self,
        binding: RemoteTaskBinding,
        *,
        timeout: Optional[float] = None,
    ) -> RemoteTaskSnapshot: ...


class RemoteAgentAdmissionPort(Protocol):
    """Optional extended submission surface with a structured receipt."""

    async def submit_with_receipt(
        self,
        request: RemoteTaskRequest,
    ) -> RemoteTaskSubmissionReceipt: ...


async def submit_remote_task(
    transport: RemoteAgentTransportPort,
    request: RemoteTaskRequest,
) -> RemoteTaskSubmissionReceipt:
    """Use the admission surface when present, preserving legacy transports."""
    extended = getattr(transport, "submit_with_receipt", None)
    if callable(extended):
        receipt = await extended(request)
        if not isinstance(receipt, RemoteTaskSubmissionReceipt):
            raise TypeError(
                "submit_with_receipt 必须返回 RemoteTaskSubmissionReceipt")
        return receipt
    binding = await transport.submit(request)
    admission = binding.admission or RemoteTaskAdmission(
        accepted=True,
        reason_code="accepted_legacy_transport",
        metadata={"legacy_receipt": True},
    )
    return RemoteTaskSubmissionReceipt(
        accepted=True,
        admission=admission,
        binding=binding,
        metadata={"legacy_transport": True},
    )


def remote_task_status(value: object) -> RemoteTaskStatus:
    """Normalize daemon/vendor status names into the protocol-neutral enum."""
    return _status(value)


def _status(value: object) -> RemoteTaskStatus:
    if isinstance(value, RemoteTaskStatus):
        return value
    normalized = str(value or "unknown").strip().lower().replace("-", "_")
    aliases = {
        "pending": RemoteTaskStatus.SUBMITTED,
        "accepted": RemoteTaskStatus.SUBMITTED,
        "in_progress": RemoteTaskStatus.RUNNING,
        "waiting_input": RemoteTaskStatus.INPUT_REQUIRED,
        "waiting_storage": RemoteTaskStatus.WAITING,
        "input-required": RemoteTaskStatus.INPUT_REQUIRED,
        "killed": RemoteTaskStatus.CANCELLED,
        "canceled": RemoteTaskStatus.CANCELLED,
        "complete": RemoteTaskStatus.COMPLETED,
        "done": RemoteTaskStatus.COMPLETED,
        "error": RemoteTaskStatus.FAILED,
    }
    if normalized in aliases:
        return aliases[normalized]
    try:
        return RemoteTaskStatus(normalized)
    except ValueError:
        return RemoteTaskStatus.UNKNOWN


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, Sequence) and not isinstance(
        value, (bytes, bytearray, str)
    ):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in values if str(item).strip()))


def _mapping(value: object) -> Mapping[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _int(value: object) -> int:
    try:
        return int(value) if isinstance(value, (int, float, str)) else 0
    except (TypeError, ValueError):
        return 0


def _float(value: object, default: float = 0.0) -> float:
    try:
        return float(value) if isinstance(value, (int, float, str)) else default
    except (TypeError, ValueError):
        return default


def _trace_fields(
    trace_id: str,
    traceparent: str,
    trace_state: Mapping[str, str],
) -> tuple[str, str, dict[str, str]]:
    state = {str(key): str(value) for key, value in trace_state.items()}
    if traceparent:
        trace = TraceContext.from_traceparent(
            traceparent, trace_state=state)
        return trace_id or trace.trace_id, trace.traceparent, dict(trace.trace_state)
    if trace_id:
        trace = TraceContext.new_root(seed=trace_id)
        return trace_id, trace.traceparent, state or dict(trace.trace_state)
    return "", "", state


__all__ = [
    "RemoteAgentDescriptor",
    "RemoteAgentAdmissionPort",
    "RemoteAgentPushPort",
    "RemoteAgentStreamingPort",
    "RemoteAgentTrustEvidence",
    "RemoteAgentTransportPort",
    "RemoteRuntimeTaskProjection",
    "RemoteTaskBinding",
    "RemoteTaskAdmission",
    "RemoteTaskBackpressureError",
    "RemoteTaskControl",
    "RemoteTaskError",
    "RemoteTaskEvent",
    "RemoteTaskEventKind",
    "RemoteTaskEventPage",
    "RemoteTaskRequest",
    "RemoteTaskResult",
    "RemoteTaskSnapshot",
    "RemoteTaskStatus",
    "RemoteTaskSubmissionReceipt",
    "RemoteTaskUpdateMode",
    "submit_remote_task",
    "RemotePushRegistration",
    "select_remote_update_mode",
    "remote_task_status",
    "project_remote_runtime_status",
]
