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
from .runtime import RuntimeTaskStatus
from .remote_update import (
    RemoteAgentPushPort,
    RemoteAgentStreamingPort,
    RemoteAgentTrustEvidence,
    RemotePushRegistration,
    RemoteTaskUpdateMode,
    select_remote_update_mode,
)
from .trace import TraceContext


class RemoteTaskStatus(str, Enum):
    SUBMITTED = "submitted"
    QUEUED = "queued"
    RUNNING = "running"
    INPUT_REQUIRED = "input_required"
    WAITING = "waiting"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    LOST = "lost"
    UNKNOWN = "unknown"

    @property
    def terminal(self) -> bool:
        return self in {
            RemoteTaskStatus.COMPLETED,
            RemoteTaskStatus.FAILED,
            RemoteTaskStatus.CANCELLED,
            RemoteTaskStatus.REJECTED,
            RemoteTaskStatus.LOST,
        }


class RemoteTaskEventKind(str, Enum):
    STATUS = "status"
    PROGRESS = "progress"
    MESSAGE = "message"
    ARTIFACT = "artifact"
    ERROR = "error"


@dataclass(frozen=True)
class RemoteTaskAdmission:
    """Structured result of a remote submission attempt."""

    accepted: bool
    reason_code: str = ""
    message: str = ""
    retryable: bool = False
    backpressure: TransportBackpressure = field(
        default_factory=TransportBackpressure)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "accepted", bool(self.accepted))
        for name in ("reason_code", "message"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "retryable", bool(self.retryable))
        backpressure = self.backpressure
        if isinstance(backpressure, Mapping):
            backpressure = TransportBackpressure.from_dict(backpressure)
        if not isinstance(backpressure, TransportBackpressure):
            raise TypeError(
                "RemoteTaskAdmission.backpressure 类型无效")
        object.__setattr__(self, "backpressure", backpressure)
        object.__setattr__(self, "metadata", MappingProxyType(
            dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "accepted": self.accepted,
            "reason_code": self.reason_code,
            "message": self.message,
            "retryable": self.retryable,
            "backpressure": self.backpressure.to_dict(),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "RemoteTaskAdmission":
        return cls(
            accepted=bool(raw.get("accepted", False)),
            reason_code=str(raw.get("reason_code") or ""),
            message=str(raw.get("message") or ""),
            retryable=bool(raw.get("retryable", False)),
            backpressure=TransportBackpressure.from_dict(
                _mapping(raw.get("backpressure"))),
            metadata=_mapping(raw.get("metadata")),
        )


class RemoteTaskBackpressureError(RuntimeError):
    """A transport rejected submission before creating a remote task."""

    def __init__(self, admission: RemoteTaskAdmission) -> None:
        if admission.accepted:
            raise ValueError(
                "RemoteTaskBackpressureError 只接受 rejected admission")
        super().__init__(
            admission.message
            or admission.reason_code
            or "remote task admission rejected")
        self.admission = admission


class RemoteTaskControl(str, Enum):
    CANCEL = "cancel"
    PAUSE = "pause"
    RESUME = "resume"
    RETRY = "retry"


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


@dataclass(frozen=True)
class RemoteAgentDescriptor:
    """Discoverable identity and capability declaration of a remote agent."""

    agent_id: str
    name: str = ""
    version: str = "1"
    protocol: str = "a2a"
    endpoint: str = ""
    description: str = ""
    capabilities: tuple[str, ...] = ()
    input_modes: tuple[str, ...] = ("text",)
    output_modes: tuple[str, ...] = ("text", "artifact")
    auth_schemes: tuple[str, ...] = ()
    tenant_scope: str = ""
    healthy: bool = True
    update_modes: tuple[RemoteTaskUpdateMode | str, ...] = (
        RemoteTaskUpdateMode.POLLING,)
    communication_contract: CommunicationContract = field(
        default_factory=CommunicationContract)
    trust_evidence: Optional[RemoteAgentTrustEvidence] = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        agent_id = str(self.agent_id or "").strip()
        if not agent_id:
            raise ValueError("RemoteAgentDescriptor.agent_id 不能为空")
        object.__setattr__(self, "agent_id", agent_id)
        object.__setattr__(self, "name", str(self.name or agent_id).strip())
        object.__setattr__(self, "version", str(self.version or "1").strip())
        object.__setattr__(
            self, "protocol", str(self.protocol or "a2a").strip())
        object.__setattr__(self, "endpoint", str(self.endpoint or "").strip())
        object.__setattr__(
            self, "description", str(self.description or "").strip())
        for name in (
            "capabilities",
            "input_modes",
            "output_modes",
            "auth_schemes",
        ):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip()
                    for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        object.__setattr__(
            self, "tenant_scope", str(self.tenant_scope or "").strip())
        object.__setattr__(self, "healthy", bool(self.healthy))
        object.__setattr__(
            self,
            "update_modes",
            tuple(dict.fromkeys(
                RemoteTaskUpdateMode(item)
                for item in (
                    self.update_modes or (RemoteTaskUpdateMode.POLLING,))
                )),
        )
        communication = self.communication_contract
        if isinstance(communication, Mapping):
            communication = CommunicationContract.from_dict(communication)
        if not isinstance(communication, CommunicationContract):
            raise TypeError(
                "RemoteAgentDescriptor.communication_contract 类型无效")
        object.__setattr__(
            self, "communication_contract", communication)
        trust = self.trust_evidence
        if trust is not None and not isinstance(
            trust, RemoteAgentTrustEvidence
        ):
            trust = RemoteAgentTrustEvidence.from_mapping(
                trust if isinstance(trust, Mapping) else None)
        object.__setattr__(self, "trust_evidence", trust)
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "agent_id": self.agent_id,
            "name": self.name,
            "version": self.version,
            "protocol": self.protocol,
            "endpoint": self.endpoint,
            "description": self.description,
            "capabilities": list(self.capabilities),
            "input_modes": list(self.input_modes),
            "output_modes": list(self.output_modes),
            "auth_schemes": list(self.auth_schemes),
            "tenant_scope": self.tenant_scope,
            "healthy": self.healthy,
            "update_modes": [
                RemoteTaskUpdateMode(item).value
                for item in self.update_modes
            ],
            "communication_contract": (
                self.communication_contract.to_dict()),
            "trust_evidence": (
                self.trust_evidence.to_dict()
                if self.trust_evidence is not None else None),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "RemoteAgentDescriptor":
        update_modes_raw = raw.get("update_modes")
        trust_raw = raw.get("trust_evidence")
        return cls(
            agent_id=str(raw.get("agent_id") or ""),
            name=str(raw.get("name") or ""),
            version=str(raw.get("version") or "1"),
            protocol=str(raw.get("protocol") or "a2a"),
            endpoint=str(raw.get("endpoint") or ""),
            description=str(raw.get("description") or ""),
            capabilities=_strings(raw.get("capabilities")),
            input_modes=_strings(raw.get("input_modes")) or ("text",),
            output_modes=(
                _strings(raw.get("output_modes")) or ("text", "artifact")),
            auth_schemes=_strings(raw.get("auth_schemes")),
            tenant_scope=str(raw.get("tenant_scope") or ""),
            healthy=bool(raw.get("healthy", True)),
            update_modes=tuple(
                str(item) for item in (
                    update_modes_raw
                    if isinstance(update_modes_raw, list)
                    else ("polling",))),
            communication_contract=CommunicationContract.from_dict(
                _mapping(raw.get("communication_contract"))),
            trust_evidence=RemoteAgentTrustEvidence.from_mapping(
                trust_raw if isinstance(trust_raw, Mapping) else None),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class RemoteTaskRequest:
    """One bounded remote task submission."""

    local_task_id: str
    agent_id: str
    contract: DelegationContract
    application: Optional[ApplicationRequest] = None
    tenant_id: str = ""
    principal_id: str = ""
    session_id: str = ""
    context_id: str = ""
    trace_id: str = ""
    traceparent: str = ""
    trace_state: Mapping[str, str] = field(default_factory=dict)
    input_refs: tuple[str, ...] = ()
    data_scope: tuple[str, ...] = ()
    deadline_at: Optional[float] = None
    idempotency_key: str = ""
    callback_url: str = ""
    update_mode: RemoteTaskUpdateMode | str = RemoteTaskUpdateMode.POLLING
    communication_contract: CommunicationContract | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "local_task_id",
            "agent_id",
            "tenant_id",
            "principal_id",
            "session_id",
            "context_id",
            "trace_id",
            "idempotency_key",
            "callback_url",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.local_task_id:
            raise ValueError("RemoteTaskRequest.local_task_id 不能为空")
        if not self.agent_id:
            raise ValueError("RemoteTaskRequest.agent_id 不能为空")
        object.__setattr__(self, "input_refs", _strings(self.input_refs))
        object.__setattr__(self, "data_scope", _strings(self.data_scope))
        object.__setattr__(
            self, "update_mode", RemoteTaskUpdateMode(self.update_mode))
        communication = self.communication_contract
        if isinstance(communication, Mapping):
            communication = CommunicationContract.from_dict(communication)
        if communication is not None and not isinstance(
            communication, CommunicationContract
        ):
            raise TypeError(
                "RemoteTaskRequest.communication_contract 类型无效")
        object.__setattr__(
            self, "communication_contract", communication)
        if self.deadline_at is not None:
            object.__setattr__(
                self, "deadline_at", float(self.deadline_at))
        trace_id, traceparent, trace_state = _trace_fields(
            self.trace_id, self.traceparent, self.trace_state)
        object.__setattr__(self, "trace_id", trace_id)
        object.__setattr__(self, "traceparent", traceparent)
        object.__setattr__(
            self, "trace_state", MappingProxyType(trace_state))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "local_task_id": self.local_task_id,
            "agent_id": self.agent_id,
            "contract": self.contract.to_dict(),
            "application": (
                self.application.to_dict()
                if self.application is not None else None),
            "tenant_id": self.tenant_id,
            "principal_id": self.principal_id,
            "session_id": self.session_id,
            "context_id": self.context_id,
            "trace_id": self.trace_id,
            "traceparent": self.traceparent,
            "trace_state": dict(self.trace_state),
            "input_refs": list(self.input_refs),
            "data_scope": list(self.data_scope),
            "deadline_at": self.deadline_at,
            "idempotency_key": self.idempotency_key,
            "callback_url": self.callback_url,
            "update_mode": RemoteTaskUpdateMode(self.update_mode).value,
            "communication_contract": (
                self.communication_contract.to_dict()
                if self.communication_contract is not None else None),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class RemoteTaskBinding:
    """Durable association between the local task and the remote task."""

    local_task_id: str
    remote_task_id: str
    agent_id: str
    protocol: str = "a2a"
    tenant_id: str = ""
    principal_id: str = ""
    session_id: str = ""
    context_id: str = ""
    trace_id: str = ""
    traceparent: str = ""
    trace_state: Mapping[str, str] = field(default_factory=dict)
    idempotency_key: str = ""
    event_cursor: int = 0
    update_mode: RemoteTaskUpdateMode | str = RemoteTaskUpdateMode.POLLING
    communication_contract: CommunicationContract = field(
        default_factory=CommunicationContract)
    communication_negotiation: CommunicationNegotiation | None = None
    admission: RemoteTaskAdmission | None = None
    callback_url: str = ""
    push_registration_id: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "local_task_id",
            "remote_task_id",
            "agent_id",
            "protocol",
            "tenant_id",
            "principal_id",
            "session_id",
            "context_id",
            "trace_id",
            "idempotency_key",
            "callback_url",
            "push_registration_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.local_task_id:
            raise ValueError("RemoteTaskBinding.local_task_id 不能为空")
        if not self.remote_task_id:
            raise ValueError("RemoteTaskBinding.remote_task_id 不能为空")
        if not self.agent_id:
            raise ValueError("RemoteTaskBinding.agent_id 不能为空")
        object.__setattr__(
            self, "event_cursor", max(0, int(self.event_cursor)))
        object.__setattr__(
            self, "update_mode", RemoteTaskUpdateMode(self.update_mode))
        communication = self.communication_contract
        if isinstance(communication, Mapping):
            communication = CommunicationContract.from_dict(communication)
        if not isinstance(communication, CommunicationContract):
            raise TypeError(
                "RemoteTaskBinding.communication_contract 类型无效")
        object.__setattr__(
            self, "communication_contract", communication)
        negotiation = self.communication_negotiation
        if isinstance(negotiation, Mapping):
            negotiation = CommunicationNegotiation.from_dict(negotiation)
        if negotiation is not None and not isinstance(
            negotiation, CommunicationNegotiation
        ):
            raise TypeError(
                "RemoteTaskBinding.communication_negotiation 类型无效")
        object.__setattr__(
            self, "communication_negotiation", negotiation)
        admission = self.admission
        if isinstance(admission, Mapping):
            admission = RemoteTaskAdmission.from_dict(admission)
        if admission is not None and not isinstance(
            admission, RemoteTaskAdmission
        ):
            raise TypeError("RemoteTaskBinding.admission 类型无效")
        object.__setattr__(self, "admission", admission)
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self,
            "updated_at",
            max(self.created_at, float(self.updated_at or self.created_at)),
        )
        trace_id, traceparent, trace_state = _trace_fields(
            self.trace_id, self.traceparent, self.trace_state)
        object.__setattr__(self, "trace_id", trace_id)
        object.__setattr__(self, "traceparent", traceparent)
        object.__setattr__(
            self, "trace_state", MappingProxyType(trace_state))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def advance(
        self,
        event_cursor: int,
        *,
        updated_at: Optional[float] = None,
    ) -> "RemoteTaskBinding":
        return RemoteTaskBinding(
            local_task_id=self.local_task_id,
            remote_task_id=self.remote_task_id,
            agent_id=self.agent_id,
            protocol=self.protocol,
            tenant_id=self.tenant_id,
            principal_id=self.principal_id,
            session_id=self.session_id,
            context_id=self.context_id,
            trace_id=self.trace_id,
            traceparent=self.traceparent,
            trace_state=dict(self.trace_state),
            idempotency_key=self.idempotency_key,
            event_cursor=max(self.event_cursor, int(event_cursor)),
            update_mode=self.update_mode,
            communication_contract=self.communication_contract,
            communication_negotiation=self.communication_negotiation,
            admission=self.admission,
            callback_url=self.callback_url,
            push_registration_id=self.push_registration_id,
            created_at=self.created_at,
            updated_at=updated_at or time.time(),
            metadata=dict(self.metadata),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "local_task_id": self.local_task_id,
            "remote_task_id": self.remote_task_id,
            "agent_id": self.agent_id,
            "protocol": self.protocol,
            "tenant_id": self.tenant_id,
            "principal_id": self.principal_id,
            "session_id": self.session_id,
            "context_id": self.context_id,
            "trace_id": self.trace_id,
            "traceparent": self.traceparent,
            "trace_state": dict(self.trace_state),
            "idempotency_key": self.idempotency_key,
            "event_cursor": self.event_cursor,
            "update_mode": RemoteTaskUpdateMode(self.update_mode).value,
            "communication_contract": (
                self.communication_contract.to_dict()),
            "communication_negotiation": (
                self.communication_negotiation.to_dict()
                if self.communication_negotiation is not None else None),
            "admission": (
                self.admission.to_dict()
                if self.admission is not None else None),
            "callback_url": self.callback_url,
            "push_registration_id": self.push_registration_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "RemoteTaskBinding":
        return cls(
            local_task_id=str(raw.get("local_task_id") or ""),
            remote_task_id=str(raw.get("remote_task_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            protocol=str(raw.get("protocol") or "a2a"),
            tenant_id=str(raw.get("tenant_id") or ""),
            principal_id=str(raw.get("principal_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            context_id=str(raw.get("context_id") or ""),
            trace_id=str(raw.get("trace_id") or ""),
            traceparent=str(raw.get("traceparent") or ""),
            trace_state={
                str(key): str(item)
                for key, item in _mapping(
                    raw.get("trace_state")).items()
            },
            idempotency_key=str(raw.get("idempotency_key") or ""),
            event_cursor=_int(raw.get("event_cursor")),
            update_mode=str(raw.get("update_mode") or "polling"),
            communication_contract=CommunicationContract.from_dict(
                _mapping(raw.get("communication_contract"))),
            communication_negotiation=(
                CommunicationNegotiation.from_dict(
                    _mapping(raw.get("communication_negotiation")))
                if isinstance(
                    raw.get("communication_negotiation"), Mapping)
                else None),
            admission=(
                RemoteTaskAdmission.from_dict(_mapping(raw.get("admission")))
                if isinstance(raw.get("admission"), Mapping) else None),
            callback_url=str(raw.get("callback_url") or ""),
            push_registration_id=str(
                raw.get("push_registration_id") or ""),
            created_at=_float(raw.get("created_at"), time.time()),
            updated_at=_float(raw.get("updated_at")),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class RemoteTaskSubmissionReceipt:
    """One admission decision receipt and its accepted binding, if any."""

    accepted: bool
    admission: RemoteTaskAdmission
    binding: Optional[RemoteTaskBinding] = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "accepted", bool(self.accepted))
        admission = self.admission
        if isinstance(admission, Mapping):
            admission = RemoteTaskAdmission.from_dict(admission)
        if not isinstance(admission, RemoteTaskAdmission):
            raise TypeError(
                "RemoteTaskSubmissionReceipt.admission 类型无效")
        object.__setattr__(self, "admission", admission)
        if self.accepted and self.binding is None:
            raise ValueError(
                "已受理的 RemoteTaskSubmissionReceipt 必须包含 binding")
        if self.accepted != admission.accepted:
            raise ValueError(
                "RemoteTaskSubmissionReceipt.accepted 与 admission 不一致")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "accepted": self.accepted,
            "admission": self.admission.to_dict(),
            "binding": (
                self.binding.to_dict()
                if self.binding is not None else None),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "RemoteTaskSubmissionReceipt":
        binding_raw = raw.get("binding")
        return cls(
            accepted=bool(raw.get("accepted", False)),
            admission=RemoteTaskAdmission.from_dict(
                _mapping(raw.get("admission"))),
            binding=(
                RemoteTaskBinding.from_mapping(binding_raw)
                if isinstance(binding_raw, Mapping) else None),
            metadata=_mapping(raw.get("metadata")),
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
