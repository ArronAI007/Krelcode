"""Remote Agent descriptor, request and durable task binding."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Optional, Sequence
from .application import ApplicationRequest
from .communication import CommunicationContract, CommunicationNegotiation
from .delegation import DelegationContract
from .remote_update import RemoteAgentTrustEvidence, RemoteTaskUpdateMode
from .trace import TraceContext
from .remote_wire import RemoteTaskAdmission as RemoteTaskAdmission



def _float(value: object, default: float = 0.0) -> float:
    try:
        return float(value) if isinstance(value, (int, float, str)) else default
    except (TypeError, ValueError):
        return default


def _int(value: object, default: int = 0) -> int:
    try:
        return int(value) if isinstance(value, (int, float, str)) else 0
    except (TypeError, ValueError):
        return 0


def _mapping(value: object) -> Mapping[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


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
