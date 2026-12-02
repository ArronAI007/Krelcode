"""Content-addressed deliverable Artifact Store contract."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol, Sequence

from .storage_lifecycle import StorageRetentionClass
from .storage_scope import StorageAccessScope


@dataclass(frozen=True)
class ArtifactProvenance:
    source_task_id: str = ""
    source_workspace_id: str = ""
    workspace_generation: int = 0
    snapshot_id: str = ""
    checkpoint_id: str = ""
    execution_epoch: int = 0
    fence_token: str = ""
    agent_id: str = ""
    input_refs: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "source_task_id", "source_workspace_id", "snapshot_id",
            "checkpoint_id", "fence_token", "agent_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in ("workspace_generation", "execution_epoch"):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self,
            "input_refs",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.input_refs
                if str(item).strip())),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def as_dict(self) -> dict[str, object]:
        return {
            "source_task_id": self.source_task_id,
            "source_workspace_id": self.source_workspace_id,
            "workspace_generation": self.workspace_generation,
            "snapshot_id": self.snapshot_id,
            "checkpoint_id": self.checkpoint_id,
            "execution_epoch": self.execution_epoch,
            "fence_token": self.fence_token,
            "agent_id": self.agent_id,
            "input_refs": list(self.input_refs),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ArtifactProvenance":
        metadata = raw.get("metadata")
        return cls(
            source_task_id=str(raw.get("source_task_id") or ""),
            source_workspace_id=str(
                raw.get("source_workspace_id") or ""),
            workspace_generation=_int_value(
                raw.get("workspace_generation"), 0),
            snapshot_id=str(raw.get("snapshot_id") or ""),
            checkpoint_id=str(raw.get("checkpoint_id") or ""),
            execution_epoch=_int_value(raw.get("execution_epoch"), 0),
            fence_token=str(raw.get("fence_token") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            input_refs=_strings(raw.get("input_refs")),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


class ArtifactStatus(str, Enum):
    DRAFT = "draft"
    VALIDATING = "validating"
    READY = "ready"
    PUBLISHED = "published"
    REJECTED = "rejected"
    ARCHIVED = "archived"
    DELETED = "deleted"


@dataclass(frozen=True)
class ArtifactRef:
    artifact_id: str
    digest: str
    media_type: str = "application/octet-stream"
    size: int = 0
    name: str = ""
    created_at: float = 0.0
    status: ArtifactStatus | str = ArtifactStatus.DRAFT
    version: str = ""
    creator: str = ""
    source: str = ""
    session_id: str = ""
    task_id: str = ""
    permission_scope: str = "task"
    expires_at: float | None = None
    tenant_id: str = ""
    principal_id: str = ""
    project_id: str = ""
    retention_class: StorageRetentionClass | str = (
        StorageRetentionClass.TASK)
    last_accessed_at: float = 0.0
    provenance: ArtifactProvenance | Mapping[str, object] = field(
        default_factory=ArtifactProvenance)
    version_group_id: str = ""
    previous_artifact_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "artifact_id", str(self.artifact_id or "").strip())
        if not self.artifact_id:
            raise ValueError("artifact_id 不能为空")
        object.__setattr__(self, "digest", str(self.digest or "").strip())
        if not self.digest:
            raise ValueError("artifact digest 不能为空")
        object.__setattr__(
            self,
            "media_type",
            str(self.media_type or "application/octet-stream").strip(),
        )
        object.__setattr__(self, "size", max(0, int(self.size)))
        object.__setattr__(self, "name", str(self.name or "").strip())
        object.__setattr__(self, "status", ArtifactStatus(self.status))
        object.__setattr__(
            self, "version", str(self.version or self.digest[:16]))
        for name in (
            "creator", "source", "session_id", "task_id",
            "permission_scope", "version_group_id", "previous_artifact_id",
            "tenant_id", "principal_id", "project_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "expires_at",
            float(self.expires_at) if self.expires_at is not None else None,
        )
        object.__setattr__(
            self,
            "retention_class",
            StorageRetentionClass(self.retention_class),
        )
        object.__setattr__(
            self,
            "last_accessed_at",
            max(0.0, float(self.last_accessed_at)),
        )
        provenance = self.provenance
        object.__setattr__(
            self,
            "provenance",
            provenance
            if isinstance(provenance, ArtifactProvenance)
            else ArtifactProvenance.from_dict(provenance),
        )
        object.__setattr__(
            self,
            "version_group_id",
            self.version_group_id or self.artifact_id,
        )
        object.__setattr__(self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def as_dict(self) -> dict[str, object]:
        return {
            "artifact_id": self.artifact_id,
            "digest": self.digest,
            "media_type": self.media_type,
            "size": self.size,
            "name": self.name,
            "created_at": self.created_at,
            "status": ArtifactStatus(self.status).value,
            "version": self.version,
            "creator": self.creator,
            "source": self.source,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "permission_scope": self.permission_scope,
            "expires_at": self.expires_at,
            "tenant_id": self.tenant_id,
            "principal_id": self.principal_id,
            "project_id": self.project_id,
            "retention_class": StorageRetentionClass(
                self.retention_class).value,
            "last_accessed_at": self.last_accessed_at,
            "provenance": (
                self.provenance.as_dict()
                if isinstance(self.provenance, ArtifactProvenance)
                else dict(self.provenance)
            ),
            "version_group_id": self.version_group_id,
            "previous_artifact_id": self.previous_artifact_id,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ArtifactRef":
        metadata = raw.get("metadata")
        provenance = raw.get("provenance")
        return cls(
            artifact_id=str(raw.get("artifact_id") or ""),
            digest=str(raw.get("digest") or ""),
            media_type=str(
                raw.get("media_type") or "application/octet-stream"),
            size=_int_value(raw.get("size"), 0),
            name=str(raw.get("name") or ""),
            created_at=_float_value(raw.get("created_at"), 0.0),
            status=str(raw.get("status") or ArtifactStatus.DRAFT.value),
            version=str(raw.get("version") or ""),
            creator=str(raw.get("creator") or ""),
            source=str(raw.get("source") or ""),
            session_id=str(raw.get("session_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            permission_scope=str(raw.get("permission_scope") or "task"),
            expires_at=_optional_float(raw.get("expires_at")),
            tenant_id=str(raw.get("tenant_id") or ""),
            principal_id=str(raw.get("principal_id") or ""),
            project_id=str(raw.get("project_id") or ""),
            retention_class=str(
                raw.get("retention_class")
                or StorageRetentionClass.TASK.value),
            last_accessed_at=_float_value(
                raw.get("last_accessed_at"), 0.0),
            provenance=(
                ArtifactProvenance.from_dict(provenance)
                if isinstance(provenance, Mapping)
                else ArtifactProvenance()
            ),
            version_group_id=str(raw.get("version_group_id") or ""),
            previous_artifact_id=str(
                raw.get("previous_artifact_id") or ""),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


def _int_value(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _float_value(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _optional_float(value: object) -> float | None:
    if value in (None, ""):
        return None
    return _float_value(value, 0.0)


def _strings(value: object) -> tuple[str, ...]:
    items: tuple[object, ...]
    if isinstance(value, str):
        items = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = tuple(value)
    else:
        items = ()
    return tuple(dict.fromkeys(
        text for item in items if (text := str(item or "").strip())))


class ArtifactStorePort(Protocol):
    def put(
        self,
        data: bytes,
        *,
        media_type: str = "application/octet-stream",
        name: str = "",
        status: ArtifactStatus | str | None = None,
        creator: str = "",
        source: str = "",
        session_id: str = "",
        task_id: str = "",
        permission_scope: str = "task",
        expires_at: float | None = None,
        tenant_id: str = "",
        principal_id: str = "",
        project_id: str = "",
        retention_class: StorageRetentionClass | str = (
            StorageRetentionClass.TASK),
        provenance: ArtifactProvenance | Mapping[str, object] | None = None,
        version_group_id: str = "",
        previous_artifact_id: str = "",
        metadata: Optional[Mapping[str, object]] = None,
    ) -> ArtifactRef: ...

    def get(
        self,
        artifact_id: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> bytes: ...

    def stat(
        self,
        artifact_id: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> ArtifactRef: ...

    def list(
        self,
        *,
        limit: int = 100,
        tenant_id: str = "",
        principal_id: str = "",
        project_id: str = "",
        task_id: str = "",
        status: ArtifactStatus | str | None = None,
    ) -> Sequence[ArtifactRef]: ...

    def transition(
        self,
        artifact_id: str,
        status: ArtifactStatus | str,
        *,
        actor: str = "",
        evidence: Optional[Mapping[str, object]] = None,
        scope: StorageAccessScope | None = None,
    ) -> ArtifactRef: ...

    def delete(
        self,
        artifact_id: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> bool: ...

    def lineage(
        self,
        artifact_id: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> tuple[ArtifactRef, ...]: ...


__all__ = [
    "ArtifactProvenance",
    "ArtifactRef",
    "ArtifactStatus",
    "ArtifactStorePort",
]
