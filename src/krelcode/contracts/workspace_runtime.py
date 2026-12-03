"""Workspace runtime values: mount policy, access decisions and normalization.

Split out of ``contracts.workspace_runtime``; the lifecycle shapes and ports moved to
``workspace_lifecycle`` / ``workspace_ports``."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping

__all__ = [
    "ProjectWorkspaceStatus",
    "WorkspaceAccessDecision",
    "WorkspaceLeaseAcquireMode",
    "WorkspaceLeaseConflict",
    "WorkspaceLeaseMode",
    "WorkspaceMountMode",
    "WorkspaceMountPolicy",
    "WorkspaceMountResult",
    "WorkspaceMountStrategy",
    "WorkspacePublishConflict",
    "_float",
    "_int",
    "_mapping",
    "_strings",
]


class ProjectWorkspaceStatus(str, Enum):
    ACTIVE = "active"
    IDLE = "idle"
    ARCHIVED = "archived"

class WorkspaceLeaseMode(str, Enum):
    EXCLUSIVE = "exclusive"
    SHARED_READ = "shared_read"
    BRANCH = "branch"

class WorkspaceLeaseAcquireMode(str, Enum):
    INITIAL = "initial"
    RENEW = "renew"
    TAKEOVER_EXPIRED = "takeover_expired"
    HANDOFF = "handoff"
    FORCE_PREEMPT = "force_preempt"

class WorkspaceLeaseConflict(RuntimeError):
    """The requested Workspace ownership transition is not allowed."""

class WorkspacePublishConflict(RuntimeError):
    """A stale lease or generation attempted to publish a Workspace."""

class WorkspaceMountStrategy(str, Enum):
    COPY = "copy"
    BIND = "bind"
    SOURCE_LINK = "source_link"
    REFLINK = "reflink"
    OVERLAY = "overlay"
    GIT_WORKTREE = "git_worktree"

class WorkspaceMountMode(str, Enum):
    READ_ONLY = "ro"
    READ_WRITE = "rw"

@dataclass(frozen=True)
class WorkspaceMountPolicy:
    mount_id: str
    source: str
    target: str
    mode: WorkspaceMountMode | str = WorkspaceMountMode.READ_ONLY
    strategy: WorkspaceMountStrategy | str = WorkspaceMountStrategy.COPY
    required: bool = True
    tenant_id: str = ""
    project_id: str = ""
    owner_principal_id: str = ""
    allowed_principal_ids: tuple[str, ...] = ()
    source_version: str = ""
    source_digest: str = ""
    require_cow: bool = False
    allow_copy_fallback: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "mount_id", "source", "target", "tenant_id", "project_id",
            "owner_principal_id", "source_version", "source_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.mount_id or not self.source or not self.target:
            raise ValueError("WorkspaceMountPolicy 缺少 mount/source/target")
        object.__setattr__(self, "mode", WorkspaceMountMode(self.mode))
        object.__setattr__(
            self, "strategy", WorkspaceMountStrategy(self.strategy))
        object.__setattr__(self, "required", bool(self.required))
        object.__setattr__(self, "require_cow", bool(self.require_cow))
        object.__setattr__(
            self, "allow_copy_fallback",
            bool(self.allow_copy_fallback),
        )
        object.__setattr__(
            self,
            "allowed_principal_ids",
            _strings(self.allowed_principal_ids),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "mount_id": self.mount_id,
            "source": self.source,
            "target": self.target,
            "mode": WorkspaceMountMode(self.mode).value,
            "strategy": WorkspaceMountStrategy(self.strategy).value,
            "required": self.required,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "owner_principal_id": self.owner_principal_id,
            "allowed_principal_ids": list(self.allowed_principal_ids),
            "source_version": self.source_version,
            "source_digest": self.source_digest,
            "require_cow": self.require_cow,
            "allow_copy_fallback": self.allow_copy_fallback,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "WorkspaceMountPolicy":
        return cls(
            mount_id=str(raw.get("mount_id") or ""),
            source=str(raw.get("source") or ""),
            target=str(raw.get("target") or ""),
            mode=str(raw.get("mode") or WorkspaceMountMode.READ_ONLY.value),
            strategy=str(
                raw.get("strategy") or WorkspaceMountStrategy.COPY.value),
            required=bool(raw.get("required", True)),
            tenant_id=str(raw.get("tenant_id") or ""),
            project_id=str(raw.get("project_id") or ""),
            owner_principal_id=str(
                raw.get("owner_principal_id") or ""),
            allowed_principal_ids=_strings(
                raw.get("allowed_principal_ids")),
            source_version=str(raw.get("source_version") or ""),
            source_digest=str(raw.get("source_digest") or ""),
            require_cow=bool(raw.get("require_cow", False)),
            allow_copy_fallback=bool(
                raw.get("allow_copy_fallback", True)),
            metadata=_mapping(raw.get("metadata")),
        )

@dataclass(frozen=True)
class WorkspaceMountResult:
    mount_id: str
    source: str
    target: str
    mode: WorkspaceMountMode | str
    strategy: WorkspaceMountStrategy | str
    source_version: str = ""
    source_digest: str = ""
    target_digest: str = ""
    mounted: bool = False
    duration_ms: float = 0.0
    copied_bytes: int = 0
    cow_reused_bytes: int = 0
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", WorkspaceMountMode(self.mode))
        object.__setattr__(
            self, "strategy", WorkspaceMountStrategy(self.strategy))
        object.__setattr__(
            self, "duration_ms", max(0.0, float(self.duration_ms)))
        object.__setattr__(
            self, "copied_bytes", max(0, int(self.copied_bytes)))
        object.__setattr__(
            self, "cow_reused_bytes", max(0, int(self.cow_reused_bytes)))
        object.__setattr__(self, "warnings", _strings(self.warnings))

    def to_dict(self) -> dict[str, object]:
        return {
            "mount_id": self.mount_id,
            "source": self.source,
            "target": self.target,
            "mode": WorkspaceMountMode(self.mode).value,
            "strategy": WorkspaceMountStrategy(self.strategy).value,
            "source_version": self.source_version,
            "source_digest": self.source_digest,
            "target_digest": self.target_digest,
            "mounted": self.mounted,
            "duration_ms": self.duration_ms,
            "copied_bytes": self.copied_bytes,
            "cow_reused_bytes": self.cow_reused_bytes,
            "warnings": list(self.warnings),
        }

@dataclass(frozen=True)
class WorkspaceAccessDecision:
    allowed: bool
    workspace_id: str
    principal_id: str = ""
    tenant_id: str = ""
    project_id: str = ""
    basis: str = ""
    reason: str = ""
    policy_version: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "workspace_id", "principal_id", "tenant_id", "project_id",
            "basis", "reason", "policy_version",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "workspace_id": self.workspace_id,
            "principal_id": self.principal_id,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "basis": self.basis,
            "reason": self.reason,
            "policy_version": self.policy_version,
            "metadata": dict(self.metadata),
        }

def _strings(value: object) -> tuple[str, ...]:
    values: tuple[object, ...]
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = tuple(value)
    else:
        values = ()
    return tuple(dict.fromkeys(
        text for item in values if (text := str(item).strip())))

def _mapping(value: object) -> Mapping[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}

def _int(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default

def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default
