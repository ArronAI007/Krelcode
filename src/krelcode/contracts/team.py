"""Durable team manifests, work ownership, findings and A2A messages."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Sequence
from uuid import uuid4


def _mapping(value: object) -> Mapping[str, object]:
    return MappingProxyType(
        dict(value) if isinstance(value, Mapping) else {})


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in values if str(item).strip()))


class TeamStatus(str, Enum):
    FORMING = "forming"
    ACTIVE = "active"
    WAITING = "waiting"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    FAILED = "failed"


class TeamMemberKind(str, Enum):
    LOCAL = "local"
    REMOTE = "remote"
    HUMAN = "human"


class TeamWorkItemStatus(str, Enum):
    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    WAITING = "waiting"
    COMPLETED = "completed"
    FAILED = "failed"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in {
            TeamWorkItemStatus.COMPLETED,
            TeamWorkItemStatus.FAILED,
            TeamWorkItemStatus.ESCALATED,
            TeamWorkItemStatus.CANCELLED,
        }


class TeamFindingSeverity(str, Enum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class TeamFindingStatus(str, Enum):
    OPEN = "open"
    RESOLVED = "resolved"
    ACCEPTED = "accepted"
    ESCALATED = "escalated"


class TeamConflictStatus(str, Enum):
    OPEN = "open"
    RESOLVED = "resolved"
    ESCALATED = "escalated"


class TeamMessageKind(str, Enum):
    TASK_ASSIGNMENT = "task_assignment"
    STATUS = "status"
    HANDOFF = "handoff"
    FINDING = "finding"
    CONFLICT = "conflict"
    ESCALATION = "escalation"
    RESULT = "result"


@dataclass(frozen=True)
class TeamMember:
    agent_id: str
    role: str
    definition: str = "general-purpose"
    capabilities: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    permission_mode: str = ""
    mcp_servers: tuple[str, ...] = ()
    model: str = ""
    kind: TeamMemberKind | str = TeamMemberKind.LOCAL
    endpoint: str = ""
    protocol: str = "a2a"
    max_concurrency: int = 1
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "agent_id", "role", "definition", "permission_mode", "model",
            "endpoint", "protocol",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.agent_id or not self.role:
            raise ValueError("TeamMember 缺少 agent_id/role")
        object.__setattr__(self, "kind", TeamMemberKind(self.kind))
        for name in ("capabilities", "allowed_tools", "mcp_servers"):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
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
        return (
            self.kind is not TeamMemberKind.HUMAN
            and (not required_role or self.role == required_role)
            and set(capabilities).issubset(available)
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "agent_id": self.agent_id,
            "role": self.role,
            "definition": self.definition,
            "capabilities": list(self.capabilities),
            "allowed_tools": list(self.allowed_tools),
            "permission_mode": self.permission_mode,
            "mcp_servers": list(self.mcp_servers),
            "model": self.model,
            "kind": TeamMemberKind(self.kind).value,
            "endpoint": self.endpoint,
            "protocol": self.protocol,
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
            allowed_tools=_strings(raw.get("allowed_tools")),
            permission_mode=str(raw.get("permission_mode") or ""),
            mcp_servers=_strings(raw.get("mcp_servers")),
            model=str(raw.get("model") or ""),
            kind=str(raw.get("kind") or "local"),
            endpoint=str(raw.get("endpoint") or ""),
            protocol=str(raw.get("protocol") or "a2a"),
            max_concurrency=int(str(raw.get("max_concurrency") or 1)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class TeamHandoff:
    handoff_id: str
    work_item_id: str
    from_member_id: str
    to_member_id: str
    reason: str = ""
    known_state: Mapping[str, object] = field(default_factory=dict)
    artifact_refs: tuple[str, ...] = ()
    recovery_checkpoint_id: str = ""
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "handoff_id",
            str(self.handoff_id or f"team-handoff-{uuid4().hex[:16]}"),
        )
        for name in (
            "work_item_id", "from_member_id", "to_member_id", "reason",
            "recovery_checkpoint_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.work_item_id or not self.to_member_id:
            raise ValueError("TeamHandoff 缺少 work_item/to_member")
        object.__setattr__(self, "known_state", _mapping(self.known_state))
        object.__setattr__(
            self, "artifact_refs", _strings(self.artifact_refs))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "handoff_id": self.handoff_id,
            "work_item_id": self.work_item_id,
            "from_member_id": self.from_member_id,
            "to_member_id": self.to_member_id,
            "reason": self.reason,
            "known_state": dict(self.known_state),
            "artifact_refs": list(self.artifact_refs),
            "recovery_checkpoint_id": self.recovery_checkpoint_id,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamHandoff":
        return cls(
            handoff_id=str(raw.get("handoff_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            from_member_id=str(raw.get("from_member_id") or ""),
            to_member_id=str(raw.get("to_member_id") or ""),
            reason=str(raw.get("reason") or ""),
            known_state=_mapping(raw.get("known_state")),
            artifact_refs=_strings(raw.get("artifact_refs")),
            recovery_checkpoint_id=str(
                raw.get("recovery_checkpoint_id") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamWorkItem:
    work_item_id: str
    objective: str
    role: str = ""
    required_capabilities: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    owner_member_id: str = ""
    status: TeamWorkItemStatus | str = TeamWorkItemStatus.PENDING
    runtime_task_id: str = ""
    acceptance_criteria: tuple[str, ...] = ()
    required_evidence: tuple[str, ...] = ()
    attempts: int = 0
    artifact_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    result_ref: str = ""
    handoffs: tuple[TeamHandoff, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "work_item_id", "objective", "role", "owner_member_id",
            "runtime_task_id", "result_ref",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.work_item_id or not self.objective:
            raise ValueError("TeamWorkItem 缺少 work_item_id/objective")
        object.__setattr__(
            self,
            "required_capabilities",
            _strings(self.required_capabilities),
        )
        for name in (
            "depends_on", "acceptance_criteria", "required_evidence",
            "artifact_refs", "evidence_refs",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        if self.work_item_id in self.depends_on:
            raise ValueError("TeamWorkItem 不能依赖自己")
        object.__setattr__(self, "status", TeamWorkItemStatus(self.status))
        object.__setattr__(
            self, "attempts", max(0, int(self.attempts)))
        object.__setattr__(
            self, "handoffs", tuple(self.handoffs or ()))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    def advance(
        self,
        *,
        status: TeamWorkItemStatus | str,
        owner_member_id: str | None = None,
        runtime_task_id: str | None = None,
        result_ref: str | None = None,
        artifact_refs: Sequence[str] | None = None,
        evidence_refs: Sequence[str] | None = None,
        handoff: TeamHandoff | None = None,
        increment_attempt: bool = False,
    ) -> "TeamWorkItem":
        return replace(
            self,
            status=TeamWorkItemStatus(status),
            owner_member_id=(
                self.owner_member_id
                if owner_member_id is None else owner_member_id),
            runtime_task_id=(
                self.runtime_task_id
                if runtime_task_id is None else runtime_task_id),
            result_ref=(
                self.result_ref if result_ref is None else result_ref),
            artifact_refs=(
                self.artifact_refs
                if artifact_refs is None else _strings(artifact_refs)),
            evidence_refs=(
                self.evidence_refs
                if evidence_refs is None else _strings(evidence_refs)),
            handoffs=(
                self.handoffs + (handoff,) if handoff is not None
                else self.handoffs),
            attempts=self.attempts + (1 if increment_attempt else 0),
            updated_at=time.time(),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "work_item_id": self.work_item_id,
            "objective": self.objective,
            "role": self.role,
            "required_capabilities": list(self.required_capabilities),
            "depends_on": list(self.depends_on),
            "owner_member_id": self.owner_member_id,
            "status": TeamWorkItemStatus(self.status).value,
            "runtime_task_id": self.runtime_task_id,
            "acceptance_criteria": list(self.acceptance_criteria),
            "required_evidence": list(self.required_evidence),
            "attempts": self.attempts,
            "artifact_refs": list(self.artifact_refs),
            "evidence_refs": list(self.evidence_refs),
            "result_ref": self.result_ref,
            "handoffs": [item.to_dict() for item in self.handoffs],
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamWorkItem":
        handoffs_raw = raw.get("handoffs")
        return cls(
            work_item_id=str(raw.get("work_item_id") or ""),
            objective=str(raw.get("objective") or ""),
            role=str(raw.get("role") or ""),
            required_capabilities=_strings(
                raw.get("required_capabilities")),
            depends_on=_strings(raw.get("depends_on")),
            owner_member_id=str(raw.get("owner_member_id") or ""),
            status=str(raw.get("status") or "pending"),
            runtime_task_id=str(raw.get("runtime_task_id") or ""),
            acceptance_criteria=_strings(
                raw.get("acceptance_criteria")),
            required_evidence=_strings(raw.get("required_evidence")),
            attempts=int(str(raw.get("attempts") or 0)),
            artifact_refs=_strings(raw.get("artifact_refs")),
            evidence_refs=_strings(raw.get("evidence_refs")),
            result_ref=str(raw.get("result_ref") or ""),
            handoffs=tuple(
                TeamHandoff.from_dict(item)
                for item in (
                    handoffs_raw if isinstance(handoffs_raw, list) else ())
                if isinstance(item, Mapping)
            ),
            metadata=_mapping(raw.get("metadata")),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamFinding:
    finding_id: str
    work_item_id: str
    author_member_id: str
    severity: TeamFindingSeverity | str
    claim: str
    evidence_refs: tuple[str, ...] = ()
    status: TeamFindingStatus | str = TeamFindingStatus.OPEN
    blocking: bool = False
    resolution: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "finding_id",
            str(self.finding_id or f"finding-{uuid4().hex[:16]}"),
        )
        for name in (
            "finding_id", "work_item_id", "author_member_id", "claim",
            "resolution",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.work_item_id or not self.claim:
            raise ValueError("TeamFinding 缺少 work_item/claim")
        object.__setattr__(
            self, "severity", TeamFindingSeverity(self.severity))
        object.__setattr__(
            self, "status", TeamFindingStatus(self.status))
        object.__setattr__(
            self, "evidence_refs", _strings(self.evidence_refs))
        object.__setattr__(self, "blocking", bool(self.blocking))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    @property
    def blocks_completion(self) -> bool:
        return (
            self.status is TeamFindingStatus.OPEN
            and (
                self.blocking
                or self.severity in {
                    TeamFindingSeverity.HIGH,
                    TeamFindingSeverity.CRITICAL,
                }
            )
        )

    def resolve(self, resolution: str) -> "TeamFinding":
        return replace(
            self,
            status=TeamFindingStatus.RESOLVED,
            resolution=str(resolution),
            updated_at=time.time(),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "finding_id": self.finding_id,
            "work_item_id": self.work_item_id,
            "author_member_id": self.author_member_id,
            "severity": TeamFindingSeverity(self.severity).value,
            "claim": self.claim,
            "evidence_refs": list(self.evidence_refs),
            "status": TeamFindingStatus(self.status).value,
            "blocking": self.blocking,
            "resolution": self.resolution,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamFinding":
        return cls(
            finding_id=str(raw.get("finding_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            author_member_id=str(raw.get("author_member_id") or ""),
            severity=str(raw.get("severity") or "medium"),
            claim=str(raw.get("claim") or ""),
            evidence_refs=_strings(raw.get("evidence_refs")),
            status=str(raw.get("status") or "open"),
            blocking=bool(raw.get("blocking", False)),
            resolution=str(raw.get("resolution") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamConflict:
    conflict_id: str
    statement: str
    work_item_ids: tuple[str, ...] = ()
    finding_ids: tuple[str, ...] = ()
    severity: TeamFindingSeverity | str = TeamFindingSeverity.HIGH
    status: TeamConflictStatus | str = TeamConflictStatus.OPEN
    owner_member_id: str = ""
    escalation_target: str = ""
    resolution: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "conflict_id",
            str(self.conflict_id or f"conflict-{uuid4().hex[:16]}"),
        )
        for name in (
            "conflict_id", "statement", "owner_member_id",
            "escalation_target", "resolution",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.statement:
            raise ValueError("TeamConflict.statement 不能为空")
        object.__setattr__(
            self, "work_item_ids", _strings(self.work_item_ids))
        object.__setattr__(
            self, "finding_ids", _strings(self.finding_ids))
        object.__setattr__(
            self, "severity", TeamFindingSeverity(self.severity))
        object.__setattr__(
            self, "status", TeamConflictStatus(self.status))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    def resolve(self, resolution: str) -> "TeamConflict":
        return replace(
            self,
            status=TeamConflictStatus.RESOLVED,
            resolution=str(resolution),
            updated_at=time.time(),
        )

    def escalate(self, target: str) -> "TeamConflict":
        return replace(
            self,
            status=TeamConflictStatus.ESCALATED,
            escalation_target=str(target),
            updated_at=time.time(),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "conflict_id": self.conflict_id,
            "statement": self.statement,
            "work_item_ids": list(self.work_item_ids),
            "finding_ids": list(self.finding_ids),
            "severity": TeamFindingSeverity(self.severity).value,
            "status": TeamConflictStatus(self.status).value,
            "owner_member_id": self.owner_member_id,
            "escalation_target": self.escalation_target,
            "resolution": self.resolution,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamConflict":
        return cls(
            conflict_id=str(raw.get("conflict_id") or ""),
            statement=str(raw.get("statement") or ""),
            work_item_ids=_strings(raw.get("work_item_ids")),
            finding_ids=_strings(raw.get("finding_ids")),
            severity=str(raw.get("severity") or "high"),
            status=str(raw.get("status") or "open"),
            owner_member_id=str(raw.get("owner_member_id") or ""),
            escalation_target=str(raw.get("escalation_target") or ""),
            resolution=str(raw.get("resolution") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamMessage:
    message_id: str
    team_id: str
    sender_member_id: str
    recipient_member_id: str
    kind: TeamMessageKind | str
    payload: Mapping[str, object] = field(default_factory=dict)
    deduplication_key: str = ""
    delivered_at: float = 0.0
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "message_id",
            str(self.message_id or f"team-message-{uuid4().hex[:18]}"),
        )
        for name in (
            "message_id", "team_id", "sender_member_id",
            "recipient_member_id", "deduplication_key",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "kind", TeamMessageKind(self.kind))
        if not self.team_id or not self.recipient_member_id:
            raise ValueError("TeamMessage 缺少 team/recipient")
        object.__setattr__(self, "payload", _mapping(self.payload))
        object.__setattr__(
            self, "delivered_at", max(0.0, float(self.delivered_at)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    @property
    def pending(self) -> bool:
        return self.delivered_at <= 0.0

    def mark_delivered(self) -> "TeamMessage":
        return replace(self, delivered_at=time.time())

    def to_dict(self) -> dict[str, object]:
        return {
            "message_id": self.message_id,
            "team_id": self.team_id,
            "sender_member_id": self.sender_member_id,
            "recipient_member_id": self.recipient_member_id,
            "kind": TeamMessageKind(self.kind).value,
            "payload": dict(self.payload),
            "deduplication_key": self.deduplication_key,
            "delivered_at": self.delivered_at,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamMessage":
        return cls(
            message_id=str(raw.get("message_id") or ""),
            team_id=str(raw.get("team_id") or ""),
            sender_member_id=str(raw.get("sender_member_id") or ""),
            recipient_member_id=str(raw.get("recipient_member_id") or ""),
            kind=str(raw.get("kind") or "status"),
            payload=_mapping(raw.get("payload")),
            deduplication_key=str(raw.get("deduplication_key") or ""),
            delivered_at=float(str(raw.get("delivered_at") or 0.0)),
            created_at=float(str(raw.get("created_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamManifest:
    team_id: str
    objective: str
    members: tuple[TeamMember, ...]
    owner_member_id: str = ""
    final_approver: str = ""
    acceptance_criteria: tuple[str, ...] = ()
    required_evidence: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()
    stop_conditions: tuple[str, ...] = ()
    version: int = 1
    metadata: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "team_id", "objective", "owner_member_id", "final_approver",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.team_id or not self.objective:
            raise ValueError("TeamManifest 缺少 team_id/objective")
        members = tuple(self.members or ())
        if not members:
            raise ValueError("TeamManifest.members 不能为空")
        member_ids = tuple(item.agent_id for item in members)
        if len(member_ids) != len(set(member_ids)):
            raise ValueError("TeamManifest 成员 ID 必须唯一")
        object.__setattr__(self, "members", members)
        for name in (
            "acceptance_criteria", "required_evidence", "constraints",
            "stop_conditions",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(self, "version", max(1, int(self.version)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        if self.owner_member_id and self.owner_member_id not in member_ids:
            raise ValueError("Team owner 不在成员列表中")

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.to_dict(include_digest=False),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()

    def member(self, member_id: str) -> TeamMember | None:
        return next((
            item for item in self.members
            if item.agent_id == member_id
        ), None)

    def eligible_members(
        self,
        *,
        role: str,
        capabilities: Sequence[str],
    ) -> tuple[TeamMember, ...]:
        return tuple(sorted(
            (
                item for item in self.members
                if item.accepts(
                    role=role, capabilities=capabilities)
            ),
            key=lambda item: item.agent_id,
        ))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "team_id": self.team_id,
            "objective": self.objective,
            "members": [item.to_dict() for item in self.members],
            "owner_member_id": self.owner_member_id,
            "final_approver": self.final_approver,
            "acceptance_criteria": list(self.acceptance_criteria),
            "required_evidence": list(self.required_evidence),
            "constraints": list(self.constraints),
            "stop_conditions": list(self.stop_conditions),
            "version": self.version,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }
        if include_digest:
            payload["digest"] = self.digest
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamManifest":
        members_raw = raw.get("members")
        return cls(
            team_id=str(raw.get("team_id") or ""),
            objective=str(raw.get("objective") or ""),
            members=tuple(
                TeamMember.from_dict(item)
                for item in (
                    members_raw if isinstance(members_raw, list) else ())
                if isinstance(item, Mapping)
            ),
            owner_member_id=str(raw.get("owner_member_id") or ""),
            final_approver=str(raw.get("final_approver") or ""),
            acceptance_criteria=_strings(
                raw.get("acceptance_criteria")),
            required_evidence=_strings(raw.get("required_evidence")),
            constraints=_strings(raw.get("constraints")),
            stop_conditions=_strings(raw.get("stop_conditions")),
            version=int(str(raw.get("version") or 1)),
            metadata=_mapping(raw.get("metadata")),
            created_at=float(str(raw.get("created_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamState:
    manifest: TeamManifest
    work_items: tuple[TeamWorkItem, ...] = ()
    findings: tuple[TeamFinding, ...] = ()
    conflicts: tuple[TeamConflict, ...] = ()
    messages: tuple[TeamMessage, ...] = ()
    status: TeamStatus | str = TeamStatus.ACTIVE
    accepted_by: str = ""
    accepted_at: float = 0.0
    acceptance_evidence: tuple[str, ...] = ()
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", TeamStatus(self.status))
        item_ids = tuple(item.work_item_id for item in self.work_items)
        if len(item_ids) != len(set(item_ids)):
            raise ValueError("TeamState WorkItem ID 必须唯一")
        for item in self.work_items:
            missing = set(item.depends_on) - set(item_ids)
            if missing:
                raise ValueError(
                    f"WorkItem {item.work_item_id} 依赖不存在: {missing}")
            if (
                item.owner_member_id
                and self.manifest.member(item.owner_member_id) is None
            ):
                raise ValueError(
                    f"WorkItem owner 不在团队中: {item.owner_member_id}")
        object.__setattr__(self, "accepted_by", str(
            self.accepted_by or "").strip())
        object.__setattr__(self, "accepted_at", max(
            0.0, float(self.accepted_at)))
        object.__setattr__(
            self,
            "acceptance_evidence",
            _strings(self.acceptance_evidence),
        )
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    def work_item(self, work_item_id: str) -> TeamWorkItem | None:
        return next((
            item for item in self.work_items
            if item.work_item_id == work_item_id
        ), None)

    def replace_work_item(self, item: TeamWorkItem) -> "TeamState":
        return replace(
            self,
            work_items=tuple(
                item if current.work_item_id == item.work_item_id else current
                for current in self.work_items
            ),
            updated_at=time.time(),
        )

    def add_finding(self, finding: TeamFinding) -> "TeamState":
        return replace(
            self,
            findings=(*self.findings, finding),
            updated_at=time.time(),
        )

    def add_conflict(self, conflict: TeamConflict) -> "TeamState":
        return replace(
            self,
            conflicts=(*self.conflicts, conflict),
            updated_at=time.time(),
        )

    @property
    def open_conflicts(self) -> tuple[TeamConflict, ...]:
        return tuple(
            item for item in self.conflicts
            if item.status is TeamConflictStatus.OPEN
        )

    @property
    def blocking_findings(self) -> tuple[TeamFinding, ...]:
        return tuple(
            item for item in self.findings if item.blocks_completion)

    def to_dict(self) -> dict[str, object]:
        return {
            "manifest": self.manifest.to_dict(),
            "work_items": [item.to_dict() for item in self.work_items],
            "findings": [item.to_dict() for item in self.findings],
            "conflicts": [item.to_dict() for item in self.conflicts],
            "messages": [item.to_dict() for item in self.messages],
            "status": TeamStatus(self.status).value,
            "accepted_by": self.accepted_by,
            "accepted_at": self.accepted_at,
            "acceptance_evidence": list(self.acceptance_evidence),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamState":
        manifest_raw = raw.get("manifest")
        if not isinstance(manifest_raw, Mapping):
            raise ValueError("TeamState.manifest 缺失")

        def records(name: str) -> list[Mapping[str, object]]:
            value = raw.get(name)
            return [
                item for item in value
                if isinstance(item, Mapping)
            ] if isinstance(value, list) else []

        return cls(
            manifest=TeamManifest.from_dict(manifest_raw),
            work_items=tuple(
                TeamWorkItem.from_dict(item)
                for item in records("work_items")),
            findings=tuple(
                TeamFinding.from_dict(item)
                for item in records("findings")),
            conflicts=tuple(
                TeamConflict.from_dict(item)
                for item in records("conflicts")),
            messages=tuple(
                TeamMessage.from_dict(item)
                for item in records("messages")),
            status=str(raw.get("status") or "active"),
            accepted_by=str(raw.get("accepted_by") or ""),
            accepted_at=float(str(raw.get("accepted_at") or 0.0)),
            acceptance_evidence=_strings(
                raw.get("acceptance_evidence")),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamCompletionProjection:
    team_id: str
    can_complete: bool
    blockers: tuple[str, ...] = ()
    pending_work_item_ids: tuple[str, ...] = ()
    open_conflict_ids: tuple[str, ...] = ()
    blocking_finding_ids: tuple[str, ...] = ()
    requires_acceptance: bool = True
    accepted_by: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "team_id": self.team_id,
            "can_complete": self.can_complete,
            "blockers": list(self.blockers),
            "pending_work_item_ids": list(self.pending_work_item_ids),
            "open_conflict_ids": list(self.open_conflict_ids),
            "blocking_finding_ids": list(self.blocking_finding_ids),
            "requires_acceptance": self.requires_acceptance,
            "accepted_by": self.accepted_by,
        }


__all__ = [
    "TeamCompletionProjection",
    "TeamConflict",
    "TeamConflictStatus",
    "TeamFinding",
    "TeamFindingSeverity",
    "TeamFindingStatus",
    "TeamHandoff",
    "TeamManifest",
    "TeamMember",
    "TeamMemberKind",
    "TeamMessage",
    "TeamMessageKind",
    "TeamState",
    "TeamStatus",
    "TeamWorkItem",
    "TeamWorkItemStatus",
]
