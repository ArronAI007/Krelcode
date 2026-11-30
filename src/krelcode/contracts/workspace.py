"""Workspace object model and logical storage interface.

Workspace is the task's explicit external working memory.  It is separate from
Memory, Event Log, state snapshots and the Artifact Store even when a local
deployment maps all of them onto the same filesystem.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, Optional, Protocol, Sequence


class WorkspaceArea(str, Enum):
    INPUTS = "inputs"
    SCRATCH = "scratch"
    STATE = "state"
    SCRIPTS = "scripts"
    ARTIFACTS = "artifacts"
    EVIDENCE = "evidence"
    LOGS = "logs"


class WorkspaceObjectStatus(str, Enum):
    DRAFT = "draft"
    READY = "ready"
    ARCHIVED = "archived"
    DELETED = "deleted"


class WorkspaceRetention(str, Enum):
    TASK = "task"
    SESSION = "session"
    PROJECT = "project"
    PERMANENT = "permanent"


@dataclass(frozen=True)
class WorkspaceObject:
    object_id: str
    area: WorkspaceArea | str
    path: str
    content_type: str
    creator: str
    source: str
    version: int = 1
    permission_scope: str = "task"
    session_id: str = ""
    task_id: str = ""
    status: WorkspaceObjectStatus | str = WorkspaceObjectStatus.DRAFT
    retention: WorkspaceRetention | str = WorkspaceRetention.TASK
    digest: str = ""
    size: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0
    expires_at: float | None = None
    artifact_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "object_id", "path", "content_type", "creator", "source",
            "permission_scope", "session_id", "task_id", "digest",
            "artifact_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.object_id:
            raise ValueError("WorkspaceObject.object_id 不能为空")
        if not self.path:
            raise ValueError("WorkspaceObject.path 不能为空")
        object.__setattr__(self, "area", WorkspaceArea(self.area))
        object.__setattr__(self, "status", WorkspaceObjectStatus(self.status))
        object.__setattr__(
            self, "retention", WorkspaceRetention(self.retention))
        object.__setattr__(self, "version", max(1, int(self.version)))
        object.__setattr__(self, "size", max(0, int(self.size)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at or 0.0)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at or 0.0)))
        object.__setattr__(
            self,
            "expires_at",
            float(self.expires_at) if self.expires_at is not None else None,
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "object_id": self.object_id,
            "area": WorkspaceArea(self.area).value,
            "path": self.path,
            "content_type": self.content_type,
            "creator": self.creator,
            "source": self.source,
            "version": self.version,
            "permission_scope": self.permission_scope,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "status": WorkspaceObjectStatus(self.status).value,
            "retention": WorkspaceRetention(self.retention).value,
            "digest": self.digest,
            "size": self.size,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "artifact_id": self.artifact_id,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "WorkspaceObject":
        metadata = raw.get("metadata")
        return cls(
            object_id=str(raw.get("object_id") or ""),
            area=str(raw.get("area") or WorkspaceArea.SCRATCH.value),
            path=str(raw.get("path") or ""),
            content_type=str(
                raw.get("content_type") or "application/octet-stream"),
            creator=str(raw.get("creator") or ""),
            source=str(raw.get("source") or ""),
            version=_int_value(raw.get("version"), 1),
            permission_scope=str(raw.get("permission_scope") or "task"),
            session_id=str(raw.get("session_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            status=str(
                raw.get("status") or WorkspaceObjectStatus.DRAFT.value),
            retention=str(
                raw.get("retention") or WorkspaceRetention.TASK.value),
            digest=str(raw.get("digest") or ""),
            size=_int_value(raw.get("size"), 0),
            created_at=_float_value(raw.get("created_at"), 0.0),
            updated_at=_float_value(raw.get("updated_at"), 0.0),
            expires_at=_optional_float(raw.get("expires_at")),
            artifact_id=str(raw.get("artifact_id") or ""),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class WorkspaceManifest:
    workspace_id: str
    objects: tuple[WorkspaceObject, ...] = ()
    generated_at: float = 0.0
    version: int = 1
    task_id: str = ""
    session_id: str = ""
    standard_directories: tuple[str, ...] = ()
    schema_version: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "workspace_id", str(self.workspace_id or ""))
        object.__setattr__(self, "objects", tuple(self.objects))
        object.__setattr__(
            self, "generated_at", max(0.0, float(self.generated_at or 0.0)))
        object.__setattr__(self, "version", max(1, int(self.version)))
        object.__setattr__(self, "task_id", str(self.task_id or "").strip())
        object.__setattr__(
            self, "session_id", str(self.session_id or "").strip())
        object.__setattr__(
            self,
            "standard_directories",
            tuple(
                dict.fromkeys(
                    str(item).strip("/")
                    for item in self.standard_directories
                    if str(item).strip("/")
                )
            ),
        )
        object.__setattr__(
            self, "schema_version", max(1, int(self.schema_version)))

    def counts_by_area(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.objects:
            area = WorkspaceArea(item.area).value
            counts[area] = counts.get(area, 0) + 1
        return counts

    def to_dict(self) -> dict[str, object]:
        record: dict[str, object] = {
            "workspace_id": self.workspace_id,
            "version": self.version,
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "standard_directories": list(self.standard_directories),
            "counts_by_area": self.counts_by_area(),
            "objects": [item.to_dict() for item in self.objects],
        }
        record["manifest_digest"] = hashlib.sha256(json.dumps(
            record,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()
        return record

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "WorkspaceManifest":
        objects = raw.get("objects")
        directories = raw.get("standard_directories")
        return cls(
            workspace_id=str(raw.get("workspace_id") or ""),
            objects=tuple(
                WorkspaceObject.from_dict(item)
                for item in objects
                if isinstance(item, Mapping)
            ) if isinstance(objects, list) else (),
            generated_at=_float_value(raw.get("generated_at"), 0.0),
            version=_int_value(raw.get("version"), 1),
            task_id=str(raw.get("task_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            standard_directories=tuple(
                str(item) for item in directories
            ) if isinstance(directories, list) else (),
            schema_version=_int_value(raw.get("schema_version"), 1),
        )


class WorkspaceStorePort(Protocol):
    @property
    def root(self) -> Path: ...

    def put(
        self,
        area: WorkspaceArea | str,
        path: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        creator: str = "",
        source: str = "",
        session_id: str = "",
        task_id: str = "",
        permission_scope: str = "task",
        status: WorkspaceObjectStatus | str = WorkspaceObjectStatus.DRAFT,
        retention: WorkspaceRetention | str = WorkspaceRetention.TASK,
        expires_at: float | None = None,
        artifact_id: str = "",
        metadata: Optional[Mapping[str, object]] = None,
    ) -> WorkspaceObject: ...

    def read(self, object_id: str) -> bytes: ...

    def read_range(
        self,
        object_id: str,
        *,
        offset: int = 0,
        length: int = 65_536,
    ) -> bytes: ...

    def stat(self, object_id: str) -> WorkspaceObject: ...

    def list_objects(
        self,
        *,
        area: WorkspaceArea | str | None = None,
        task_id: str = "",
        session_id: str = "",
        include_archived: bool = False,
        limit: int = 1_000,
    ) -> Sequence[WorkspaceObject]: ...

    def search(
        self,
        query: str,
        *,
        area: WorkspaceArea | str | None = None,
        task_id: str = "",
        session_id: str = "",
        limit: int = 50,
    ) -> Sequence[WorkspaceObject]: ...

    def archive(self, object_id: str) -> WorkspaceObject: ...

    def delete(self, object_id: str) -> bool: ...

    def manifest(
        self,
        *,
        task_id: str = "",
        session_id: str = "",
    ) -> WorkspaceManifest: ...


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


__all__ = [
    "WorkspaceArea",
    "WorkspaceManifest",
    "WorkspaceObject",
    "WorkspaceObjectStatus",
    "WorkspaceRetention",
    "WorkspaceStorePort",
]
