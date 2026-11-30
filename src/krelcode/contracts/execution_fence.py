"""Monotonic execution fences preventing stale workers from writing."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol


class ExecutionFenceStatus(str, Enum):
    ACTIVE = "active"
    REVOKED = "revoked"
    EXPIRED = "expired"


class ExecutionFenceAcquireMode(str, Enum):
    INITIAL = "initial"
    TAKEOVER_EXPIRED = "takeover_expired"
    HANDOFF = "handoff"
    FORCE_PREEMPT = "force_preempt"


class FenceConflictError(RuntimeError):
    """The requested execution ownership transition is not allowed."""


@dataclass(frozen=True)
class ExecutionFence:
    task_id: str
    workspace_id: str
    execution_epoch: int
    fence_token: str
    owner_id: str
    lease_id: str
    issued_at: float = field(default_factory=time.time)
    heartbeat_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    status: ExecutionFenceStatus | str = ExecutionFenceStatus.ACTIVE
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "task_id", "workspace_id", "fence_token", "owner_id", "lease_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.task_id or not self.fence_token:
            raise ValueError("ExecutionFence 缺少 task/fence token")
        object.__setattr__(
            self, "execution_epoch", max(1, int(self.execution_epoch)))
        object.__setattr__(
            self, "issued_at", max(0.0, float(self.issued_at)))
        object.__setattr__(
            self, "heartbeat_at", max(0.0, float(self.heartbeat_at)))
        object.__setattr__(self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(self, "status", ExecutionFenceStatus(self.status))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def expired(self) -> bool:
        return (
            self.status is ExecutionFenceStatus.ACTIVE
            and self.expires_at > 0
            and time.time() >= self.expires_at
        )

    @property
    def active(self) -> bool:
        return (
            self.status is ExecutionFenceStatus.ACTIVE
            and not self.expired
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "workspace_id": self.workspace_id,
            "execution_epoch": self.execution_epoch,
            "fence_token": self.fence_token,
            "owner_id": self.owner_id,
            "lease_id": self.lease_id,
            "issued_at": self.issued_at,
            "heartbeat_at": self.heartbeat_at,
            "expires_at": self.expires_at,
            "status": ExecutionFenceStatus(self.status).value,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ExecutionFence":
        raw_metadata = raw.get("metadata")
        return cls(
            task_id=str(raw.get("task_id") or ""),
            workspace_id=str(raw.get("workspace_id") or ""),
            execution_epoch=int(str(raw.get("execution_epoch") or 0)),
            fence_token=str(raw.get("fence_token") or ""),
            owner_id=str(raw.get("owner_id") or ""),
            lease_id=str(raw.get("lease_id") or ""),
            issued_at=_float(raw.get("issued_at"), time.time()),
            heartbeat_at=_float(raw.get("heartbeat_at"), time.time()),
            expires_at=_float(raw.get("expires_at"), 0.0),
            status=str(
                raw.get("status") or ExecutionFenceStatus.ACTIVE.value),
            metadata=(
                dict(raw_metadata)
                if isinstance(raw_metadata, Mapping) else {}
            ),
        )


class ExecutionFencePort(Protocol):
    def acquire(
        self,
        *,
        task_id: str,
        workspace_id: str,
        owner_id: str,
        lease_id: str,
        ttl_seconds: float,
        mode: ExecutionFenceAcquireMode | str = (
            ExecutionFenceAcquireMode.INITIAL),
        expected_execution_epoch: int = 0,
        expected_owner_id: str = "",
        reason: str = "",
    ) -> ExecutionFence: ...

    def get(self, task_id: str) -> ExecutionFence | None: ...

    def validate(
        self,
        task_id: str,
        *,
        fence_token: str,
        execution_epoch: int = 0,
        workspace_id: str = "",
        allow_expired: bool = False,
    ) -> bool: ...

    def heartbeat(
        self,
        task_id: str,
        *,
        fence_token: str,
        ttl_seconds: float,
    ) -> ExecutionFence: ...

    def revoke(self, task_id: str, *, fence_token: str = "") -> bool: ...


class FencedStateCommitPort(Protocol):
    """Compare-and-swap state commit guarded by the current execution fence."""

    def commit(
        self,
        *,
        task_id: str,
        expected_sequence: int,
        execution_epoch: int,
        fence_token: str,
        state: Mapping[str, object],
    ) -> bool: ...


def new_fence_token() -> str:
    return f"fence-{uuid.uuid4().hex}"


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


__all__ = [
    "ExecutionFence",
    "ExecutionFenceAcquireMode",
    "ExecutionFencePort",
    "ExecutionFenceStatus",
    "FenceConflictError",
    "new_fence_token",
]
