"""Explicit authorized Task-to-Session bindings."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol


class TaskSessionBindingStatus(str, Enum):
    ACTIVE = "active"
    REVOKED = "revoked"
    EXPIRED = "expired"


@dataclass(frozen=True)
class TaskSessionBinding:
    binding_id: str
    task_id: str
    session_id: str
    tenant_id: str
    principal_id: str
    authority_ref: str
    authority_verified: bool = False
    task_state_digest: str = ""
    checkpoint_id: str = ""
    allowed_workspace_ids: tuple[str, ...] = ()
    allowed_environment_ids: tuple[str, ...] = ()
    bound_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    revoked_at: float | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "binding_id", "task_id", "session_id", "tenant_id",
            "principal_id", "authority_ref", "task_state_digest",
            "checkpoint_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.binding_id, self.task_id, self.session_id,
            self.tenant_id, self.principal_id, self.authority_ref,
        )):
            raise ValueError("TaskSessionBinding 缺少身份或作用域")
        for name in ("allowed_workspace_ids", "allowed_environment_ids"):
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
            self, "bound_at", max(0.0, float(self.bound_at)))
        object.__setattr__(
            self, "authority_verified", bool(self.authority_verified))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        if self.revoked_at is not None:
            object.__setattr__(
                self, "revoked_at", float(self.revoked_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def status(self, *, now: float | None = None) -> TaskSessionBindingStatus:
        current = time.time() if now is None else float(now)
        if self.revoked_at is not None:
            return TaskSessionBindingStatus.REVOKED
        if self.expires_at > 0 and current >= self.expires_at:
            return TaskSessionBindingStatus.EXPIRED
        return TaskSessionBindingStatus.ACTIVE

    def to_dict(self) -> dict[str, object]:
        return {
            "binding_id": self.binding_id,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "tenant_id": self.tenant_id,
            "principal_id": self.principal_id,
            "authority_ref": self.authority_ref,
            "authority_verified": self.authority_verified,
            "task_state_digest": self.task_state_digest,
            "checkpoint_id": self.checkpoint_id,
            "allowed_workspace_ids": list(self.allowed_workspace_ids),
            "allowed_environment_ids": list(
                self.allowed_environment_ids),
            "bound_at": self.bound_at,
            "expires_at": self.expires_at,
            "revoked_at": self.revoked_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "TaskSessionBinding":
        workspaces = raw.get("allowed_workspace_ids")
        environments = raw.get("allowed_environment_ids")
        metadata = raw.get("metadata")
        revoked_at = raw.get("revoked_at")
        return cls(
            binding_id=str(raw.get("binding_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            principal_id=str(raw.get("principal_id") or ""),
            authority_ref=str(raw.get("authority_ref") or ""),
            authority_verified=bool(
                raw.get("authority_verified", False)),
            task_state_digest=str(
                raw.get("task_state_digest") or ""),
            checkpoint_id=str(raw.get("checkpoint_id") or ""),
            allowed_workspace_ids=(
                tuple(str(item) for item in workspaces)
                if isinstance(workspaces, (list, tuple)) else ()
            ),
            allowed_environment_ids=(
                tuple(str(item) for item in environments)
                if isinstance(environments, (list, tuple)) else ()
            ),
            bound_at=float(str(raw.get("bound_at") or 0.0)),
            expires_at=float(str(raw.get("expires_at") or 0.0)),
            revoked_at=(
                float(str(revoked_at))
                if revoked_at is not None else None
            ),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


@dataclass(frozen=True)
class TaskSessionBindingDecision:
    allowed: bool
    reasons: tuple[str, ...] = ()
    binding: TaskSessionBinding | None = None
    checked_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "reasons",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.reasons
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "checked_at", max(0.0, float(self.checked_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reasons": list(self.reasons),
            "binding": (
                self.binding.to_dict()
                if self.binding is not None else None),
            "checked_at": self.checked_at,
        }


class TaskSessionBindingStorePort(Protocol):
    def bind(self, binding: TaskSessionBinding) -> TaskSessionBinding: ...

    def get(self, binding_id: str) -> TaskSessionBinding | None: ...

    def for_task(self, task_id: str) -> TaskSessionBinding | None: ...

    def revoke(
        self,
        binding_id: str,
        *,
        actor_id: str,
        reason: str,
        revoked_at: float | None = None,
    ) -> TaskSessionBinding: ...

    def verify(
        self,
        *,
        binding_id: str,
        task_id: str,
        session_id: str,
        tenant_id: str,
        principal_id: str,
        task_state_digest: str = "",
        checkpoint_id: str = "",
        workspace_id: str = "",
        environment_id: str = "",
        now: float | None = None,
    ) -> TaskSessionBindingDecision: ...


__all__ = [
    "TaskSessionBinding",
    "TaskSessionBindingDecision",
    "TaskSessionBindingStatus",
    "TaskSessionBindingStorePort",
]
