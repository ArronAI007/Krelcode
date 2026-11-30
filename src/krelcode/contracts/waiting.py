"""Durable wait records and wake contracts."""

from __future__ import annotations

import time
import uuid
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


@dataclass(frozen=True)
class SuspendDecision:
    allowed: bool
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
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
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
    workspace_snapshot_id: str = ""
    environment_snapshot_id: str = ""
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
            "continuation_id", "workspace_snapshot_id",
            "environment_snapshot_id",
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
            self, "timeout_action", WaitTimeoutAction(self.timeout_action))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        if self.deadline_at is not None:
            object.__setattr__(self, "deadline_at", float(self.deadline_at))
        if self.resolved_at is not None:
            object.__setattr__(self, "resolved_at", float(self.resolved_at))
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
            "workspace_snapshot_id": self.workspace_snapshot_id,
            "environment_snapshot_id": self.environment_snapshot_id,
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
            workspace_snapshot_id=str(
                raw.get("workspace_snapshot_id") or ""),
            environment_snapshot_id=str(
                raw.get("environment_snapshot_id") or ""),
            created_at=_float(raw.get("created_at"), time.time()),
            resolved_at=_optional_float(raw.get("resolved_at")),
            metadata=_mapping(raw.get("metadata")),
        )


class WaitRecordStorePort(Protocol):
    def create(self, record: WaitRecord) -> WaitRecord: ...

    def get(self, wait_id: str) -> WaitRecord | None: ...

    def find_by_token(self, resume_token: str) -> WaitRecord | None: ...

    def find_pending(self, *, task_id: str = "") -> tuple[WaitRecord, ...]: ...

    def resolve(self, wait_id: str) -> WaitRecord | None: ...

    def expire(self, wait_id: str) -> WaitRecord | None: ...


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
    "WaitRecord",
    "WaitRecordStatus",
    "WaitRecordStorePort",
    "WaitTimeoutAction",
    "SuspendDecision",
]
