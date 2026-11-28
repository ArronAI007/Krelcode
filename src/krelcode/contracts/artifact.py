"""Content-addressed deliverable Artifact Store contract."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol, Sequence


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
            "permission_scope",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "expires_at",
            float(self.expires_at) if self.expires_at is not None else None,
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
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ArtifactRef":
        metadata = raw.get("metadata")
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
        metadata: Optional[Mapping[str, object]] = None,
    ) -> ArtifactRef: ...

    def get(self, artifact_id: str) -> bytes: ...

    def stat(self, artifact_id: str) -> ArtifactRef: ...

    def list(self, *, limit: int = 100) -> Sequence[ArtifactRef]: ...

    def transition(
        self,
        artifact_id: str,
        status: ArtifactStatus | str,
        *,
        actor: str = "",
        evidence: Optional[Mapping[str, object]] = None,
    ) -> ArtifactRef: ...

    def delete(self, artifact_id: str) -> bool: ...


__all__ = ["ArtifactRef", "ArtifactStatus", "ArtifactStorePort"]
