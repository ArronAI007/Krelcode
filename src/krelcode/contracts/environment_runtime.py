"""Task-level Environment lifecycle and pool contracts."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol

from .environment import (
    EnvironmentCompatibility,
    EnvironmentInstance,
    EnvironmentSnapshotRef,
)
from .environment_models import EnvironmentContract
from .artifact import ArtifactRef


class EnvironmentDeploymentMode(str, Enum):
    USE_SANDBOX = "agent_use_sandbox"
    AGENT_IN_SANDBOX = "agent_in_sandbox"


class EnvironmentLoadProfile(str, Enum):
    TOOL_EXECUTION = "tool_execution"
    LONG_RUNNING = "long_running"
    EVALUATION_TRIAL = "evaluation_trial"
    # Retained for persisted compatibility. New evaluation paths use
    # EVALUATION_TRIAL so training and evaluation policies cannot drift.
    RL_EVAL = "rl_eval"


class ResetMode(str, Enum):
    RECREATE = "recreate"
    SNAPSHOT_RESTORE = "snapshot_restore"
    SCRIPTED = "scripted"


@dataclass(frozen=True)
class EnvironmentLease:
    lease_id: str
    task_id: str
    session_id: str
    contract: EnvironmentContract
    instance: EnvironmentInstance
    deployment_mode: EnvironmentLoadProfile | str = (
        EnvironmentLoadProfile.TOOL_EXECUTION)
    deployment_strategy: EnvironmentDeploymentMode | str = (
        EnvironmentDeploymentMode.USE_SANDBOX)
    acquired_at: float = field(default_factory=time.time)
    expires_at: float | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "lease_id",
            str(self.lease_id or f"lease-{uuid.uuid4().hex[:16]}"),
        )
        for name in ("task_id", "session_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "deployment_mode", EnvironmentLoadProfile(self.deployment_mode))
        object.__setattr__(
            self,
            "deployment_strategy",
            EnvironmentDeploymentMode(self.deployment_strategy),
        )
        object.__setattr__(
            self, "acquired_at", max(0.0, float(self.acquired_at)))
        if self.expires_at is not None:
            object.__setattr__(self, "expires_at", float(self.expires_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class EnvironmentConformanceReport:
    compatibility: EnvironmentCompatibility
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def allowed(self) -> bool:
        return self.compatibility.allowed and not self.errors

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "compatibility": self.compatibility.to_dict(),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class ArtifactTransferPolicy:
    source_directories: tuple[str, ...] = ("artifacts", "evidence")
    include_workspace_diff: bool = False
    max_file_bytes: int = 100 * 1024 * 1024
    required: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)
    include_manifest: bool = True
    manifest_filename: str = "workspace.manifest.json"

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "source_directories",
            tuple(
                item.strip("/") for item in self.source_directories
                if item.strip("/")),
        )
        object.__setattr__(
            self, "max_file_bytes", max(1, int(self.max_file_bytes)))
        object.__setattr__(
            self, "include_manifest", bool(self.include_manifest))
        manifest_filename = str(self.manifest_filename or "").strip()
        if (
            not manifest_filename
            or "/" in manifest_filename
            or "\\" in manifest_filename
            or manifest_filename in {".", ".."}
        ):
            raise ValueError("Artifact manifest_filename 必须是根目录文件名")
        object.__setattr__(self, "manifest_filename", manifest_filename)
        object.__setattr__(self, "required", bool(self.required))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class EnvironmentLifecycleRecord:
    environment_id: str
    action: str
    state: str
    task_id: str = ""
    session_id: str = ""
    contract_digest: str = ""
    backend: str = ""
    detail: Mapping[str, object] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "environment_id", "action", "state", "task_id", "session_id",
            "contract_digest", "backend",
        ):
            value = getattr(self, name)
            if isinstance(value, Enum):
                value = value.value
            object.__setattr__(
                self, name, str(value or "").strip())
        object.__setattr__(
            self, "detail", MappingProxyType(dict(self.detail)))
        object.__setattr__(
            self, "timestamp", max(0.0, float(self.timestamp)))

    def to_dict(self) -> dict[str, object]:
        return {
            "environment_id": self.environment_id,
            "action": self.action,
            "state": self.state,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "contract_digest": self.contract_digest,
            "backend": self.backend,
            "detail": dict(self.detail),
            "timestamp": self.timestamp,
        }


@dataclass(frozen=True)
class EnvironmentCompletion:
    lease_id: str
    environment_id: str
    success: bool
    disposed: bool
    artifacts: tuple[ArtifactRef, ...] = ()
    snapshot_id: str = ""
    snapshot_ref: EnvironmentSnapshotRef | None = None
    warnings: tuple[str, ...] = ()
    workspace_manifest_id: str = ""
    workspace_manifest_path: str = ""
    workspace_verification: Mapping[str, object] = field(
        default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "workspace_verification",
            MappingProxyType(dict(self.workspace_verification)),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "lease_id": self.lease_id,
            "environment_id": self.environment_id,
            "success": self.success,
            "disposed": self.disposed,
            "artifacts": [item.as_dict() for item in self.artifacts],
            "snapshot_id": self.snapshot_id,
            "snapshot_ref": (
                self.snapshot_ref.to_dict()
                if self.snapshot_ref is not None else None
            ),
            "warnings": list(self.warnings),
            "workspace_manifest_id": self.workspace_manifest_id,
            "workspace_manifest_path": self.workspace_manifest_path,
            "workspace_verification": dict(self.workspace_verification),
        }


@dataclass(frozen=True)
class EnvironmentPoolMetrics:
    acquire_count: int = 0
    reuse_hits: int = 0
    cold_starts: int = 0
    resets: int = 0
    forks: int = 0
    released: int = 0
    disposed: int = 0
    acquire_ms_total: int = 0
    reset_ms_total: int = 0
    release_ms_total: int = 0
    snapshots_created: int = 0
    snapshots_deleted: int = 0
    snapshot_bytes_created: int = 0
    fork_validation_failures: int = 0
    fork_ms_total: int = 0

    def __post_init__(self) -> None:
        for name in (
            "acquire_count", "reuse_hits", "cold_starts", "resets", "forks",
            "released", "disposed", "acquire_ms_total", "reset_ms_total",
            "release_ms_total", "snapshots_created", "snapshots_deleted",
            "snapshot_bytes_created", "fork_validation_failures",
            "fork_ms_total",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))

    @property
    def reuse_hit_rate(self) -> float:
        return (
            self.reuse_hits / self.acquire_count
            if self.acquire_count else 0.0
        )

    @property
    def cold_start_rate(self) -> float:
        return (
            self.cold_starts / self.acquire_count
            if self.acquire_count else 0.0
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "acquire_count": self.acquire_count,
            "reuse_hits": self.reuse_hits,
            "cold_starts": self.cold_starts,
            "resets": self.resets,
            "forks": self.forks,
            "released": self.released,
            "disposed": self.disposed,
            "acquire_ms_total": self.acquire_ms_total,
            "reset_ms_total": self.reset_ms_total,
            "release_ms_total": self.release_ms_total,
            "snapshots_created": self.snapshots_created,
            "snapshots_deleted": self.snapshots_deleted,
            "snapshot_bytes_created": self.snapshot_bytes_created,
            "fork_validation_failures": self.fork_validation_failures,
            "fork_ms_total": self.fork_ms_total,
            "reuse_hit_rate": self.reuse_hit_rate,
            "cold_start_rate": self.cold_start_rate,
            "average_acquire_ms": (
                self.acquire_ms_total / self.acquire_count
                if self.acquire_count else 0.0
            ),
            "average_reset_ms": (
                self.reset_ms_total / self.resets
                if self.resets else 0.0
            ),
            "average_fork_ms": (
                self.fork_ms_total / self.forks
                if self.forks else 0.0
            ),
        }


@dataclass(frozen=True)
class SandboxBranch:
    branch_id: str
    parent_environment_id: str
    parent_snapshot_id: str
    environment_id: str
    contract_digest: str
    workspace_root: str
    rollout_id: str = ""
    trace_id: str = ""
    task_id: str = ""
    session_id: str = ""
    writable: bool = True
    validation_passed: bool = False
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "branch_id", "parent_environment_id", "parent_snapshot_id",
            "environment_id", "contract_digest", "workspace_root",
            "rollout_id", "trace_id", "task_id", "session_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.branch_id:
            object.__setattr__(
                self, "branch_id", f"branch-{uuid.uuid4().hex[:16]}")
        object.__setattr__(self, "writable", bool(self.writable))
        object.__setattr__(
            self, "validation_passed", bool(self.validation_passed))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "branch_id": self.branch_id,
            "parent_environment_id": self.parent_environment_id,
            "parent_snapshot_id": self.parent_snapshot_id,
            "environment_id": self.environment_id,
            "contract_digest": self.contract_digest,
            "workspace_root": self.workspace_root,
            "rollout_id": self.rollout_id,
            "trace_id": self.trace_id,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "writable": self.writable,
            "validation_passed": self.validation_passed,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }


class EnvironmentLifecyclePort(Protocol):
    async def start(
        self,
        contract: EnvironmentContract,
        *,
        task_id: str = "",
        session_id: str = "",
        deployment_mode: "EnvironmentDeploymentMode | str" = ...,
        load_profile: "EnvironmentLoadProfile | str" = ...,
        restore_snapshot: "EnvironmentSnapshotRef | None" = ...,
    ) -> EnvironmentLease: ...

    async def finish(
        self,
        lease: EnvironmentLease,
        *,
        success: bool,
        actor: str = "",
    ) -> EnvironmentCompletion: ...


__all__ = [
    "ArtifactTransferPolicy",
    "EnvironmentCompletion",
    "EnvironmentConformanceReport",
    "EnvironmentDeploymentMode",
    "EnvironmentLease",
    "EnvironmentLifecycleRecord",
    "EnvironmentLifecyclePort",
    "EnvironmentLoadProfile",
    "EnvironmentPoolMetrics",
    "ResetMode",
    "SandboxBranch",
]
