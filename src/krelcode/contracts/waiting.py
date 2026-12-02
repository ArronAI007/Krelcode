"""Durable wait records and wake contracts."""

from __future__ import annotations

import time
import uuid
import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol


class WaitRecordStatus(str, Enum):
    PENDING = "pending"
    RESOLVED = "resolved"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class WaitTimeoutAction(str, Enum):
    KEEP_WAITING = "keep_waiting"
    RESUME = "resume"
    ESCALATE = "escalate"
    FAIL = "fail"


class WaitExecutionStrategy(str, Enum):
    RUNNING = "running"
    SHALLOW_SUSPEND = "shallow_suspend"
    DEEP_SUSPEND = "deep_suspend"
    WORKSPACE_ONLY = "workspace_only"


class WakeSource(str, Enum):
    EXTERNAL_MESSAGE = "external_message"
    TIMER = "timer"
    BUSINESS_EVENT = "business_event"
    SYSTEM = "system"


class WakeStatus(str, Enum):
    PENDING = "pending"
    DELIVERED = "delivered"
    REJECTED = "rejected"


@dataclass(frozen=True)
class WaitExecutionPolicy:
    short_wait_seconds: float = 30.0
    medium_wait_seconds: float = 10 * 60.0
    active_cost_per_second: float = 0.001
    snapshot_base_cost: float = 0.02
    snapshot_cost_per_mb: float = 0.0001
    cleanup_cost: float = 0.01
    restore_cost: float = 0.03
    failure_risk_cost: float = 0.05
    estimated_snapshot_mb: float = 64.0
    timeout_extension_seconds: float = 5 * 60.0
    default_wait_seconds_by_kind: Mapping[str, float] = field(
        default_factory=lambda: {
            "approval": 60 * 60.0,
            "user_input": 15 * 60.0,
            "subagent": 5 * 60.0,
            "job": 5 * 60.0,
            "external_event": 30 * 60.0,
            "review": 20 * 60.0,
            "budget_decision": 5 * 60.0,
        })
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "short_wait_seconds",
            max(0.0, float(self.short_wait_seconds)))
        object.__setattr__(
            self, "medium_wait_seconds",
            max(self.short_wait_seconds, float(self.medium_wait_seconds)))
        for name in (
            "active_cost_per_second", "snapshot_base_cost",
            "snapshot_cost_per_mb", "cleanup_cost", "restore_cost",
            "failure_risk_cost", "estimated_snapshot_mb",
            "timeout_extension_seconds",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self,
            "default_wait_seconds_by_kind",
            MappingProxyType({
                str(key): max(0.0, float(value))
                for key, value in self.default_wait_seconds_by_kind.items()
            }),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def default_wait_seconds(self, kind: str) -> float:
        return self.default_wait_seconds_by_kind.get(
            str(kind), self.medium_wait_seconds)

    def to_dict(self) -> dict[str, object]:
        return {
            "short_wait_seconds": self.short_wait_seconds,
            "medium_wait_seconds": self.medium_wait_seconds,
            "active_cost_per_second": self.active_cost_per_second,
            "snapshot_base_cost": self.snapshot_base_cost,
            "snapshot_cost_per_mb": self.snapshot_cost_per_mb,
            "cleanup_cost": self.cleanup_cost,
            "restore_cost": self.restore_cost,
            "failure_risk_cost": self.failure_risk_cost,
            "estimated_snapshot_mb": self.estimated_snapshot_mb,
            "timeout_extension_seconds": self.timeout_extension_seconds,
            "default_wait_seconds_by_kind": dict(
                self.default_wait_seconds_by_kind),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "WaitExecutionPolicy":
        defaults = cls()
        values = raw.get("default_wait_seconds_by_kind")
        return cls(
            short_wait_seconds=_float(
                raw.get("short_wait_seconds"),
                defaults.short_wait_seconds),
            medium_wait_seconds=_float(
                raw.get("medium_wait_seconds"),
                defaults.medium_wait_seconds),
            active_cost_per_second=_float(
                raw.get("active_cost_per_second"),
                defaults.active_cost_per_second),
            snapshot_base_cost=_float(
                raw.get("snapshot_base_cost"),
                defaults.snapshot_base_cost),
            snapshot_cost_per_mb=_float(
                raw.get("snapshot_cost_per_mb"),
                defaults.snapshot_cost_per_mb),
            cleanup_cost=_float(
                raw.get("cleanup_cost"), defaults.cleanup_cost),
            restore_cost=_float(
                raw.get("restore_cost"), defaults.restore_cost),
            failure_risk_cost=_float(
                raw.get("failure_risk_cost"),
                defaults.failure_risk_cost),
            estimated_snapshot_mb=_float(
                raw.get("estimated_snapshot_mb"),
                defaults.estimated_snapshot_mb),
            timeout_extension_seconds=_float(
                raw.get("timeout_extension_seconds"),
                defaults.timeout_extension_seconds),
            default_wait_seconds_by_kind=(
                {
                    str(key): float(value)
                    for key, value in values.items()
                }
                if isinstance(values, Mapping)
                else dict(defaults.default_wait_seconds_by_kind)
            ),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class WaitExecutionDecision:
    strategy: WaitExecutionStrategy | str
    allowed_to_suspend: bool
    reason: str = ""
    expected_wait_seconds: float = 0.0
    keep_cost: float = 0.0
    suspend_cost: float = 0.0
    blocking_resources: tuple[str, ...] = ()
    unconfirmed_side_effects: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "strategy", WaitExecutionStrategy(self.strategy))
        object.__setattr__(
            self, "allowed_to_suspend", bool(self.allowed_to_suspend))
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        for name in (
            "expected_wait_seconds", "keep_cost", "suspend_cost",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self, "blocking_resources",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.blocking_resources
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "unconfirmed_side_effects",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.unconfirmed_side_effects
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "strategy": WaitExecutionStrategy(self.strategy).value,
            "allowed_to_suspend": self.allowed_to_suspend,
            "reason": self.reason,
            "expected_wait_seconds": self.expected_wait_seconds,
            "keep_cost": self.keep_cost,
            "suspend_cost": self.suspend_cost,
            "blocking_resources": list(self.blocking_resources),
            "unconfirmed_side_effects": list(
                self.unconfirmed_side_effects),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class WaitSuspendResult:
    decision: WaitExecutionDecision
    suspended: bool
    snapshot_id: str = ""
    snapshot_digest: str = ""
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.decision, WaitExecutionDecision):
            raise TypeError("WaitSuspendResult.decision 类型错误")
        object.__setattr__(self, "suspended", bool(self.suspended))
        object.__setattr__(
            self, "snapshot_id", str(self.snapshot_id or "").strip())
        object.__setattr__(
            self,
            "snapshot_digest",
            str(self.snapshot_digest or "").strip(),
        )
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    def to_dict(self) -> dict[str, object]:
        return {
            "decision": self.decision.to_dict(),
            "suspended": self.suspended,
            "snapshot_id": self.snapshot_id,
            "snapshot_digest": self.snapshot_digest,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class SuspendDecision:
    allowed: bool
    strategy: WaitExecutionStrategy | str = WaitExecutionStrategy.RUNNING
    blocking_resources: tuple[str, ...] = ()
    reason: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "blocking_resources",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.blocking_resources
                if str(item).strip()
            )),
        )
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(
            self, "strategy", WaitExecutionStrategy(self.strategy))
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "strategy": WaitExecutionStrategy(self.strategy).value,
            "blocking_resources": list(self.blocking_resources),
            "reason": self.reason,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class WaitRecord:
    wait_id: str
    task_id: str
    session_id: str = ""
    kind: str = ""
    reason: str = ""
    resume_token: str = ""
    accepted_event_types: tuple[str, ...] = ()
    status: WaitRecordStatus | str = WaitRecordStatus.PENDING
    deadline_at: float | None = None
    timeout_action: WaitTimeoutAction | str = WaitTimeoutAction.ESCALATE
    continuation_id: str = ""
    approval_case_id: str = ""
    workspace_snapshot_id: str = ""
    environment_snapshot_id: str = ""
    environment_snapshot_digest: str = ""
    strategy: WaitExecutionStrategy | str = WaitExecutionStrategy.RUNNING
    expected_wait_seconds: float = 0.0
    keep_cost: float = 0.0
    suspend_cost: float = 0.0
    suspend_reason: str = ""
    environment_evidence: Mapping[str, object] = field(default_factory=dict)
    timeout_attempts: int = 0
    last_timeout_action_at: float | None = None
    wake_event_id: str = ""
    created_at: float = field(default_factory=time.time)
    resolved_at: float | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "wait_id",
            str(self.wait_id or f"wait-{uuid.uuid4().hex[:16]}"),
        )
        for name in (
            "task_id", "session_id", "kind", "reason", "resume_token",
            "continuation_id", "approval_case_id", "workspace_snapshot_id",
            "environment_snapshot_id", "environment_snapshot_digest",
            "suspend_reason", "wake_event_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.task_id:
            raise ValueError("WaitRecord.task_id 不能为空")
        object.__setattr__(
            self,
            "accepted_event_types",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.accepted_event_types
                if str(item).strip()
            )),
        )
        object.__setattr__(self, "status", WaitRecordStatus(self.status))
        object.__setattr__(
            self, "strategy", WaitExecutionStrategy(self.strategy))
        object.__setattr__(
            self, "timeout_action", WaitTimeoutAction(self.timeout_action))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        if self.deadline_at is not None:
            object.__setattr__(self, "deadline_at", float(self.deadline_at))
        if self.resolved_at is not None:
            object.__setattr__(self, "resolved_at", float(self.resolved_at))
        for name in (
            "expected_wait_seconds", "keep_cost", "suspend_cost",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self, "timeout_attempts",
            max(0, int(self.timeout_attempts)))
        if self.last_timeout_action_at is not None:
            object.__setattr__(
                self,
                "last_timeout_action_at",
                float(self.last_timeout_action_at),
            )
        object.__setattr__(
            self,
            "environment_evidence",
            MappingProxyType(dict(self.environment_evidence)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def expired(self) -> bool:
        return (
            self.deadline_at is not None
            and time.time() >= self.deadline_at
            and self.status is WaitRecordStatus.PENDING
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "wait_id": self.wait_id,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "kind": self.kind,
            "reason": self.reason,
            "resume_token": self.resume_token,
            "accepted_event_types": list(self.accepted_event_types),
            "status": WaitRecordStatus(self.status).value,
            "deadline_at": self.deadline_at,
            "timeout_action": WaitTimeoutAction(self.timeout_action).value,
            "continuation_id": self.continuation_id,
            "approval_case_id": self.approval_case_id,
            "workspace_snapshot_id": self.workspace_snapshot_id,
            "environment_snapshot_id": self.environment_snapshot_id,
            "environment_snapshot_digest": self.environment_snapshot_digest,
            "strategy": WaitExecutionStrategy(self.strategy).value,
            "expected_wait_seconds": self.expected_wait_seconds,
            "keep_cost": self.keep_cost,
            "suspend_cost": self.suspend_cost,
            "suspend_reason": self.suspend_reason,
            "environment_evidence": dict(self.environment_evidence),
            "timeout_attempts": self.timeout_attempts,
            "last_timeout_action_at": self.last_timeout_action_at,
            "wake_event_id": self.wake_event_id,
            "created_at": self.created_at,
            "resolved_at": self.resolved_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "WaitRecord":
        accepted = raw.get("accepted_event_types")
        return cls(
            wait_id=str(raw.get("wait_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            kind=str(raw.get("kind") or ""),
            reason=str(raw.get("reason") or ""),
            resume_token=str(raw.get("resume_token") or ""),
            accepted_event_types=(
                tuple(str(item) for item in accepted)
                if isinstance(accepted, list) else ()
            ),
            status=str(raw.get("status") or WaitRecordStatus.PENDING.value),
            deadline_at=_optional_float(raw.get("deadline_at")),
            timeout_action=str(
                raw.get("timeout_action") or WaitTimeoutAction.ESCALATE.value),
            continuation_id=str(raw.get("continuation_id") or ""),
            approval_case_id=str(raw.get("approval_case_id") or ""),
            workspace_snapshot_id=str(
                raw.get("workspace_snapshot_id") or ""),
            environment_snapshot_id=str(
                raw.get("environment_snapshot_id") or ""),
            environment_snapshot_digest=str(
                raw.get("environment_snapshot_digest") or ""),
            strategy=str(
                raw.get("strategy") or WaitExecutionStrategy.RUNNING.value),
            expected_wait_seconds=_float(
                raw.get("expected_wait_seconds"), 0.0),
            keep_cost=_float(raw.get("keep_cost"), 0.0),
            suspend_cost=_float(raw.get("suspend_cost"), 0.0),
            suspend_reason=str(raw.get("suspend_reason") or ""),
            environment_evidence=_mapping(
                raw.get("environment_evidence")),
            timeout_attempts=int(str(
                raw.get("timeout_attempts") or 0)),
            last_timeout_action_at=_optional_float(
                raw.get("last_timeout_action_at")),
            wake_event_id=str(raw.get("wake_event_id") or ""),
            created_at=_float(raw.get("created_at"), time.time()),
            resolved_at=_optional_float(raw.get("resolved_at")),
            metadata=_mapping(raw.get("metadata")),
        )


class WaitRecordStorePort(Protocol):
    def create(self, record: WaitRecord) -> WaitRecord: ...

    def get(self, wait_id: str) -> WaitRecord | None: ...

    def find_by_token(self, resume_token: str) -> WaitRecord | None: ...

    def find_pending(
        self,
        *,
        task_id: str = "",
        session_id: str = "",
    ) -> tuple[WaitRecord, ...]: ...

    def list_all(self) -> tuple[WaitRecord, ...]: ...

    def resolve(self, wait_id: str) -> WaitRecord | None: ...

    def expire(self, wait_id: str) -> WaitRecord | None: ...

    def update(self, record: WaitRecord) -> WaitRecord: ...

    def cancel_for_session(self, session_id: str) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class WakeEvent:
    event_id: str
    task_id: str
    source: WakeSource | str
    wait_id: str = ""
    resume_token: str = ""
    session_id: str = ""
    event_type: str = ""
    payload: Mapping[str, object] = field(default_factory=dict)
    status: WakeStatus | str = WakeStatus.PENDING
    created_at: float = field(default_factory=time.time)
    delivered_at: float | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "event_id",
            str(self.event_id or f"wake-{uuid.uuid4().hex[:16]}").strip(),
        )
        for name in (
            "event_id", "task_id", "wait_id", "resume_token",
            "session_id", "event_type",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.task_id:
            raise ValueError("WakeEvent.task_id 不能为空")
        object.__setattr__(self, "source", WakeSource(self.source))
        object.__setattr__(self, "status", WakeStatus(self.status))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        if self.delivered_at is not None:
            object.__setattr__(
                self, "delivered_at", float(self.delivered_at))
        object.__setattr__(
            self, "payload", MappingProxyType(dict(self.payload)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "event_id": self.event_id,
            "task_id": self.task_id,
            "source": WakeSource(self.source).value,
            "wait_id": self.wait_id,
            "resume_token": self.resume_token,
            "session_id": self.session_id,
            "event_type": self.event_type,
            "payload": dict(self.payload),
            "status": WakeStatus(self.status).value,
            "created_at": self.created_at,
            "delivered_at": self.delivered_at,
            "metadata": dict(self.metadata),
        }

    @property
    def content_digest(self) -> str:
        return hashlib.sha256(json.dumps(
            {
                "task_id": self.task_id,
                "source": WakeSource(self.source).value,
                "wait_id": self.wait_id,
                "resume_token": self.resume_token,
                "session_id": self.session_id,
                "event_type": self.event_type,
                "payload": dict(self.payload),
                "metadata": dict(self.metadata),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "WakeEvent":
        return cls(
            event_id=str(raw.get("event_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            source=str(raw.get("source") or WakeSource.SYSTEM.value),
            wait_id=str(raw.get("wait_id") or ""),
            resume_token=str(raw.get("resume_token") or ""),
            session_id=str(raw.get("session_id") or ""),
            event_type=str(raw.get("event_type") or ""),
            payload=_mapping(raw.get("payload")),
            status=str(raw.get("status") or WakeStatus.PENDING.value),
            created_at=_float(raw.get("created_at"), time.time()),
            delivered_at=_optional_float(raw.get("delivered_at")),
            metadata=_mapping(raw.get("metadata")),
        )


class WakeInboxPort(Protocol):
    def enqueue(self, event: WakeEvent) -> WakeEvent: ...

    def find_pending(self) -> tuple[WakeEvent, ...]: ...

    def mark_delivered(self, event_id: str) -> WakeEvent | None: ...

    def mark_rejected(self, event_id: str) -> WakeEvent | None: ...

    def cancel_for_session(self, session_id: str) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class WaitResumeCheck:
    name: str
    passed: bool
    required: bool = True
    detail: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", str(self.name or "").strip())
        if not self.name:
            raise ValueError("WaitResumeCheck.name 不能为空")
        object.__setattr__(self, "passed", bool(self.passed))
        object.__setattr__(self, "required", bool(self.required))
        object.__setattr__(self, "detail", str(self.detail or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "passed": self.passed,
            "required": self.required,
            "detail": self.detail,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class WaitResumeProbeResult:
    allowed: bool
    checks: tuple[WaitResumeCheck, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(self, "checks", tuple(self.checks))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "checks": [item.to_dict() for item in self.checks],
            "metadata": dict(self.metadata),
        }


class WaitExecutionHandlerPort(Protocol):
    async def poll_wait(self, record: WaitRecord) -> bool: ...

    async def resume_wait(self, record: WaitRecord) -> bool: ...

    async def escalate_wait(self, record: WaitRecord) -> bool: ...

    async def fail_wait(self, record: WaitRecord) -> bool: ...

    async def deliver_wake(
        self,
        event: WakeEvent,
        record: WaitRecord,
    ) -> bool: ...


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _optional_float(value: object) -> float | None:
    if value in (None, ""):
        return None
    return _float(value, 0.0)


def _mapping(value: object) -> Mapping[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


__all__ = [
    "SuspendDecision",
    "WaitExecutionDecision",
    "WaitExecutionHandlerPort",
    "WaitExecutionPolicy",
    "WaitExecutionStrategy",
    "WaitRecord",
    "WaitRecordStatus",
    "WaitRecordStorePort",
    "WaitResumeCheck",
    "WaitResumeProbeResult",
    "WaitSuspendResult",
    "WaitTimeoutAction",
    "WakeEvent",
    "WakeInboxPort",
    "WakeSource",
    "WakeStatus",
]
