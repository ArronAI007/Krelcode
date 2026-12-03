"""Team member, role, adapter and runtime binding contracts."""
from __future__ import annotations
import time
from uuid import uuid4
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Sequence
from .communication import (
    CommunicationContract,
    CommunicationNegotiation,
)

from .team_governance import (
    AuthorityBoundaryRef,
    AuthorityIntersection,
    TeamObservabilityPolicy,
    TeamTraceContext,
    WorkItemAuthoritySnapshot,
)
from .team_primitives import (
    _mapping,
    _strings,
)
from .team_enums import (
    MemberAdapterOperation,
    MemberAvailability,
    TeamArtifactStatus,
    TeamMemberKind,
    TeamMembershipStatus,
)


@dataclass(frozen=True)
class TeamMember:
    agent_id: str
    role: str
    definition: str = "general-purpose"
    capabilities: tuple[str, ...] = ()
    role_ids: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    permission_mode: str = ""
    mcp_servers: tuple[str, ...] = ()
    model: str = ""
    kind: TeamMemberKind | str = TeamMemberKind.LOCAL
    endpoint: str = ""
    protocol: str = "a2a"
    adapter_id: str = ""
    max_concurrency: int = 1
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "agent_id", "role", "definition", "permission_mode", "model",
            "endpoint", "protocol",
            "adapter_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.agent_id or not self.role:
            raise ValueError("TeamMember 缺少 agent_id/role")
        object.__setattr__(self, "kind", TeamMemberKind(self.kind))
        for name in ("capabilities", "allowed_tools", "mcp_servers"):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(self, "role_ids", _strings(self.role_ids))
        object.__setattr__(
            self, "max_concurrency",
            max(1, int(self.max_concurrency)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def accepts(
        self,
        *,
        role: str,
        capabilities: Sequence[str],
    ) -> bool:
        required_role = str(role or "").strip()
        available = set(self.capabilities)
        roles = set(self.role_ids) | {self.role}
        return (
            self.kind is not TeamMemberKind.HUMAN
            and (not required_role or required_role in roles)
            and set(capabilities).issubset(available)
        )

    @property
    def all_role_ids(self) -> tuple[str, ...]:
        return _strings((self.role, *self.role_ids))

    def to_dict(self) -> dict[str, object]:
        return {
            "agent_id": self.agent_id,
            "role": self.role,
            "definition": self.definition,
            "capabilities": list(self.capabilities),
            "role_ids": list(self.role_ids),
            "allowed_tools": list(self.allowed_tools),
            "permission_mode": self.permission_mode,
            "mcp_servers": list(self.mcp_servers),
            "model": self.model,
            "kind": TeamMemberKind(self.kind).value,
            "endpoint": self.endpoint,
            "protocol": self.protocol,
            "adapter_id": self.adapter_id,
            "max_concurrency": self.max_concurrency,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamMember":
        return cls(
            agent_id=str(raw.get("agent_id") or ""),
            role=str(raw.get("role") or ""),
            definition=str(raw.get("definition") or "general-purpose"),
            capabilities=_strings(raw.get("capabilities")),
            role_ids=_strings(raw.get("role_ids")),
            allowed_tools=_strings(raw.get("allowed_tools")),
            permission_mode=str(raw.get("permission_mode") or ""),
            mcp_servers=_strings(raw.get("mcp_servers")),
            model=str(raw.get("model") or ""),
            kind=str(raw.get("kind") or "local"),
            endpoint=str(raw.get("endpoint") or ""),
            protocol=str(raw.get("protocol") or "a2a"),
            adapter_id=str(raw.get("adapter_id") or ""),
            max_concurrency=int(str(raw.get("max_concurrency") or 1)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class TeamRoleDefinition:
    role_id: str
    responsibilities: tuple[str, ...] = ()
    deliverables: tuple[str, ...] = ()
    required_capabilities: tuple[str, ...] = ()
    decision_scope: tuple[str, ...] = ()
    escalation_triggers: tuple[str, ...] = ()
    can_execute: bool = True
    can_review: bool = False
    can_accept: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "role_id", str(self.role_id or "").strip())
        if not self.role_id:
            raise ValueError("TeamRoleDefinition.role_id 不能为空")
        for name in (
            "responsibilities", "deliverables", "required_capabilities",
            "decision_scope", "escalation_triggers",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        for name in ("can_execute", "can_review", "can_accept"):
            object.__setattr__(
                self, name, bool(getattr(self, name)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def to_dict(self) -> dict[str, object]:
        return {
            "role_id": self.role_id,
            "responsibilities": list(self.responsibilities),
            "deliverables": list(self.deliverables),
            "required_capabilities": list(self.required_capabilities),
            "decision_scope": list(self.decision_scope),
            "escalation_triggers": list(self.escalation_triggers),
            "can_execute": self.can_execute,
            "can_review": self.can_review,
            "can_accept": self.can_accept,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamRoleDefinition":
        return cls(
            role_id=str(raw.get("role_id") or ""),
            responsibilities=_strings(raw.get("responsibilities")),
            deliverables=_strings(raw.get("deliverables")),
            required_capabilities=_strings(
                raw.get("required_capabilities")),
            decision_scope=_strings(raw.get("decision_scope")),
            escalation_triggers=_strings(
                raw.get("escalation_triggers")),
            can_execute=bool(raw.get("can_execute", True)),
            can_review=bool(raw.get("can_review", False)),
            can_accept=bool(raw.get("can_accept", False)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class MemberAdapterManifest:
    adapter_id: str
    protocol: str
    operations: tuple[MemberAdapterOperation | str, ...]
    workspace_modes: tuple[str, ...] = ()
    input_modes: tuple[str, ...] = ("text",)
    output_modes: tuple[str, ...] = ("text",)
    auth_schemes: tuple[str, ...] = ()
    supports_session_continuation: bool = False
    supports_remote_task_binding: bool = False
    communication_contract: CommunicationContract = field(
        default_factory=CommunicationContract)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("adapter_id", "protocol"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.adapter_id or not self.protocol:
            raise ValueError("MemberAdapterManifest 缺少 adapter/protocol")
        object.__setattr__(
            self,
            "operations",
            tuple(MemberAdapterOperation(item) for item in self.operations),
        )
        for name in (
            "workspace_modes", "input_modes", "output_modes",
            "auth_schemes",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(
            self, "supports_session_continuation",
            bool(self.supports_session_continuation))
        object.__setattr__(
            self, "supports_remote_task_binding",
            bool(self.supports_remote_task_binding))
        communication = self.communication_contract
        if isinstance(communication, Mapping):
            communication = CommunicationContract.from_dict(communication)
        if not isinstance(communication, CommunicationContract):
            raise TypeError(
                "MemberAdapterManifest.communication_contract 类型无效")
        object.__setattr__(
            self, "communication_contract", communication)
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def supports(self, operation: MemberAdapterOperation | str) -> bool:
        return MemberAdapterOperation(operation) in self.operations

    def supports_workspace(self, mode: str) -> bool:
        return not mode or mode in self.workspace_modes

    def to_dict(self) -> dict[str, object]:
        return {
            "adapter_id": self.adapter_id,
            "protocol": self.protocol,
            "operations": [
                MemberAdapterOperation(item).value
                for item in self.operations
            ],
            "workspace_modes": list(self.workspace_modes),
            "input_modes": list(self.input_modes),
            "output_modes": list(self.output_modes),
            "auth_schemes": list(self.auth_schemes),
            "supports_session_continuation": (
                self.supports_session_continuation),
            "supports_remote_task_binding": (
                self.supports_remote_task_binding),
            "communication_contract": (
                self.communication_contract.to_dict()),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "MemberAdapterManifest":
        operations = raw.get("operations")
        return cls(
            adapter_id=str(raw.get("adapter_id") or ""),
            protocol=str(raw.get("protocol") or ""),
            operations=tuple(
                str(item) for item in (
                    operations if isinstance(operations, list) else ())),
            workspace_modes=_strings(raw.get("workspace_modes")),
            input_modes=_strings(raw.get("input_modes")) or ("text",),
            output_modes=_strings(raw.get("output_modes")) or ("text",),
            auth_schemes=_strings(raw.get("auth_schemes")),
            supports_session_continuation=bool(
                raw.get("supports_session_continuation", False)),
            supports_remote_task_binding=bool(
                raw.get("supports_remote_task_binding", False)),
            communication_contract=CommunicationContract.from_dict(
                _mapping(raw.get("communication_contract"))),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class MemberAdapterProbe:
    probe_id: str
    adapter_id: str
    member_id: str
    observed_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    checks: Mapping[str, bool] = field(default_factory=dict)
    availability: MemberAvailability | str = MemberAvailability.ONLINE
    details: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "probe_id",
            str(self.probe_id or f"adapter-probe-{uuid4().hex[:16]}"),
        )
        for name in (
            "probe_id", "adapter_id", "member_id", "details",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.adapter_id or not self.member_id:
            raise ValueError("MemberAdapterProbe 缺少 adapter/member")
        object.__setattr__(
            self, "observed_at", max(0.0, float(self.observed_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(
            self,
            "checks",
            MappingProxyType({
                str(key): bool(value)
                for key, value in self.checks.items()
            }),
        )
        object.__setattr__(
            self, "availability", MemberAvailability(self.availability))

    def healthy(self, *, now: float | None = None) -> bool:
        current = time.time() if now is None else float(now)
        return (
            MemberAvailability(self.availability)
            is MemberAvailability.ONLINE
            and (not self.expires_at or current < self.expires_at)
            and all(self.checks.values())
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "probe_id": self.probe_id,
            "adapter_id": self.adapter_id,
            "member_id": self.member_id,
            "observed_at": self.observed_at,
            "expires_at": self.expires_at,
            "checks": dict(self.checks),
            "availability": MemberAvailability(self.availability).value,
            "details": self.details,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "MemberAdapterProbe":
        checks = raw.get("checks")
        return cls(
            probe_id=str(raw.get("probe_id") or ""),
            adapter_id=str(raw.get("adapter_id") or ""),
            member_id=str(raw.get("member_id") or ""),
            observed_at=float(str(raw.get("observed_at") or 0.0)),
            expires_at=float(str(raw.get("expires_at") or 0.0)),
            checks=(
                {str(key): bool(value) for key, value in checks.items()}
                if isinstance(checks, Mapping) else {}),
            availability=str(raw.get("availability") or "unknown"),
            details=str(raw.get("details") or ""),
        )


@dataclass(frozen=True)
class TeamMemberRuntimeBinding:
    binding_id: str
    team_id: str
    work_item_id: str
    member_id: str
    adapter_id: str
    local_task_id: str = ""
    remote_task_id: str = ""
    session_id: str = ""
    workspace_ref: str = ""
    environment_ref: str = ""
    event_cursor: int = 0
    last_seen_at: float = field(default_factory=time.time)
    availability: MemberAvailability | str = MemberAvailability.ONLINE
    communication_contract: CommunicationContract = field(
        default_factory=CommunicationContract)
    communication_negotiation: CommunicationNegotiation | None = None
    artifact_refs: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "binding_id",
            str(self.binding_id or f"member-binding-{uuid4().hex[:16]}"),
        )
        for name in (
            "binding_id", "team_id", "work_item_id", "member_id",
            "adapter_id", "local_task_id", "remote_task_id", "session_id",
            "workspace_ref", "environment_ref",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.team_id, self.work_item_id, self.member_id,
            self.adapter_id,
        )):
            raise ValueError("TeamMemberRuntimeBinding 缺少身份")
        object.__setattr__(
            self, "event_cursor", max(0, int(self.event_cursor)))
        object.__setattr__(
            self, "last_seen_at", max(0.0, float(self.last_seen_at)))
        object.__setattr__(
            self, "availability", MemberAvailability(self.availability))
        communication = self.communication_contract
        if isinstance(communication, Mapping):
            communication = CommunicationContract.from_dict(communication)
        if not isinstance(communication, CommunicationContract):
            raise TypeError(
                "TeamMemberRuntimeBinding.communication_contract 类型无效")
        object.__setattr__(
            self, "communication_contract", communication)
        negotiation = self.communication_negotiation
        if isinstance(negotiation, Mapping):
            negotiation = CommunicationNegotiation.from_dict(negotiation)
        if negotiation is not None and not isinstance(
            negotiation, CommunicationNegotiation
        ):
            raise TypeError(
                "TeamMemberRuntimeBinding.communication_negotiation 类型无效")
        object.__setattr__(
            self, "communication_negotiation", negotiation)
        object.__setattr__(
            self, "artifact_refs", _strings(self.artifact_refs))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def available(
        self,
        *,
        stale_after_seconds: float,
        now: float | None = None,
    ) -> bool:
        current = time.time() if now is None else float(now)
        return (
            self.availability is MemberAvailability.ONLINE
            and current - self.last_seen_at <= stale_after_seconds
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "binding_id": self.binding_id,
            "team_id": self.team_id,
            "work_item_id": self.work_item_id,
            "member_id": self.member_id,
            "adapter_id": self.adapter_id,
            "local_task_id": self.local_task_id,
            "remote_task_id": self.remote_task_id,
            "session_id": self.session_id,
            "workspace_ref": self.workspace_ref,
            "environment_ref": self.environment_ref,
            "event_cursor": self.event_cursor,
            "last_seen_at": self.last_seen_at,
            "availability": MemberAvailability(self.availability).value,
            "communication_contract": (
                self.communication_contract.to_dict()),
            "communication_negotiation": (
                self.communication_negotiation.to_dict()
                if self.communication_negotiation is not None else None),
            "artifact_refs": list(self.artifact_refs),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "TeamMemberRuntimeBinding":
        return cls(
            binding_id=str(raw.get("binding_id") or ""),
            team_id=str(raw.get("team_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            member_id=str(raw.get("member_id") or ""),
            adapter_id=str(raw.get("adapter_id") or ""),
            local_task_id=str(raw.get("local_task_id") or ""),
            remote_task_id=str(raw.get("remote_task_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            workspace_ref=str(raw.get("workspace_ref") or ""),
            environment_ref=str(raw.get("environment_ref") or ""),
            event_cursor=int(str(raw.get("event_cursor") or 0)),
            last_seen_at=float(str(raw.get("last_seen_at") or 0.0)),
            availability=str(raw.get("availability") or "unknown"),
            communication_contract=CommunicationContract.from_dict(
                _mapping(raw.get("communication_contract"))),
            communication_negotiation=(
                CommunicationNegotiation.from_dict(
                    _mapping(raw.get("communication_negotiation")))
                if isinstance(
                    raw.get("communication_negotiation"), Mapping)
                else None),
            artifact_refs=_strings(raw.get("artifact_refs")),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class TeamArtifactDelivery:
    delivery_id: str
    team_id: str
    work_item_id: str
    member_id: str
    artifact_id: str
    digest: str
    uri: str
    media_type: str = "application/octet-stream"
    name: str = ""
    size_bytes: int = 0
    status: TeamArtifactStatus | str = TeamArtifactStatus.READY
    source_scope: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "delivery_id",
            str(self.delivery_id or f"team-artifact-{uuid4().hex[:16]}"),
        )
        for name in (
            "delivery_id", "team_id", "work_item_id", "member_id",
            "artifact_id", "digest", "uri", "media_type", "name",
            "source_scope",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.team_id, self.work_item_id, self.member_id,
            self.artifact_id, self.digest,
        )):
            raise ValueError("TeamArtifactDelivery 缺少身份或 digest")
        object.__setattr__(
            self, "status", TeamArtifactStatus(self.status))
        object.__setattr__(
            self, "size_bytes", max(0, int(self.size_bytes)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "delivery_id": self.delivery_id,
            "team_id": self.team_id,
            "work_item_id": self.work_item_id,
            "member_id": self.member_id,
            "artifact_id": self.artifact_id,
            "digest": self.digest,
            "uri": self.uri,
            "media_type": self.media_type,
            "name": self.name,
            "size_bytes": self.size_bytes,
            "status": TeamArtifactStatus(self.status).value,
            "source_scope": self.source_scope,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamArtifactDelivery":
        return cls(
            delivery_id=str(raw.get("delivery_id") or ""),
            team_id=str(raw.get("team_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            member_id=str(raw.get("member_id") or ""),
            artifact_id=str(raw.get("artifact_id") or ""),
            digest=str(raw.get("digest") or ""),
            uri=str(raw.get("uri") or ""),
            media_type=str(
                raw.get("media_type") or "application/octet-stream"),
            name=str(raw.get("name") or ""),
            size_bytes=int(str(raw.get("size_bytes") or 0)),
            status=str(raw.get("status") or "ready"),
            source_scope=str(raw.get("source_scope") or ""),
            metadata=_mapping(raw.get("metadata")),
            created_at=float(str(raw.get("created_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamMembershipRevision:
    revision_id: str
    team_id: str
    member_id: str
    role_ids: tuple[str, ...]
    status: TeamMembershipStatus | str = TeamMembershipStatus.ACTIVE
    actor_id: str = ""
    reason: str = ""
    previous_revision_id: str = ""
    changed_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "revision_id",
            str(self.revision_id or f"membership-{uuid4().hex[:16]}"),
        )
        for name in (
            "revision_id", "team_id", "member_id", "actor_id", "reason",
            "previous_revision_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.team_id or not self.member_id:
            raise ValueError("TeamMembershipRevision 缺少 team/member")
        object.__setattr__(self, "role_ids", _strings(self.role_ids))
        object.__setattr__(
            self, "status", TeamMembershipStatus(self.status))
        object.__setattr__(
            self, "changed_at", max(0.0, float(self.changed_at)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def to_dict(self) -> dict[str, object]:
        return {
            "revision_id": self.revision_id,
            "team_id": self.team_id,
            "member_id": self.member_id,
            "role_ids": list(self.role_ids),
            "status": TeamMembershipStatus(self.status).value,
            "actor_id": self.actor_id,
            "reason": self.reason,
            "previous_revision_id": self.previous_revision_id,
            "changed_at": self.changed_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "TeamMembershipRevision":
        return cls(
            revision_id=str(raw.get("revision_id") or ""),
            team_id=str(raw.get("team_id") or ""),
            member_id=str(raw.get("member_id") or ""),
            role_ids=_strings(raw.get("role_ids")),
            status=str(raw.get("status") or "active"),
            actor_id=str(raw.get("actor_id") or ""),
            reason=str(raw.get("reason") or ""),
            previous_revision_id=str(
                raw.get("previous_revision_id") or ""),
            changed_at=float(str(raw.get("changed_at") or 0.0)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class TeamInterface:
    interface_id: str
    team_id: str
    name: str
    provider_member_ids: tuple[str, ...] = ()
    consumer_member_ids: tuple[str, ...] = ()
    work_item_ids: tuple[str, ...] = ()
    can_message: bool = True
    can_share_artifacts: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "interface_id",
            str(self.interface_id or f"team-interface-{uuid4().hex[:16]}"),
        )
        for name in ("interface_id", "team_id", "name"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.team_id or not self.name:
            raise ValueError("TeamInterface 缺少 team/name")
        for name in (
            "provider_member_ids", "consumer_member_ids", "work_item_ids",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(self, "can_message", bool(self.can_message))
        object.__setattr__(
            self, "can_share_artifacts",
            bool(self.can_share_artifacts))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def includes(self, member_id: str) -> bool:
        return member_id in {
            *self.provider_member_ids, *self.consumer_member_ids}

    def to_dict(self) -> dict[str, object]:
        return {
            "interface_id": self.interface_id,
            "team_id": self.team_id,
            "name": self.name,
            "provider_member_ids": list(self.provider_member_ids),
            "consumer_member_ids": list(self.consumer_member_ids),
            "work_item_ids": list(self.work_item_ids),
            "can_message": self.can_message,
            "can_share_artifacts": self.can_share_artifacts,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamInterface":
        return cls(
            interface_id=str(raw.get("interface_id") or ""),
            team_id=str(raw.get("team_id") or ""),
            name=str(raw.get("name") or ""),
            provider_member_ids=_strings(
                raw.get("provider_member_ids")),
            consumer_member_ids=_strings(
                raw.get("consumer_member_ids")),
            work_item_ids=_strings(raw.get("work_item_ids")),
            can_message=bool(raw.get("can_message", True)),
            can_share_artifacts=bool(
                raw.get("can_share_artifacts", True)),
            metadata=_mapping(raw.get("metadata")),
        )


__all__ = [
    "MemberAdapterManifest",
    "MemberAdapterProbe",
    "TeamArtifactDelivery",
    "TeamInterface",
    "TeamMember",
    "TeamMemberRuntimeBinding",
    "TeamMembershipRevision",
    "TeamRoleDefinition",
]
