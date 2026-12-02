"""Typed, versioned business documents committed outside model context."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Callable, Mapping, Protocol, Sequence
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


@dataclass(frozen=True)
class BusinessDocumentSchema:
    kind: str
    current_version: int = 1
    owner: str = ""
    write_principals: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", str(self.kind or "").strip())
        object.__setattr__(
            self, "current_version",
            max(1, int(self.current_version)))
        object.__setattr__(self, "owner", str(self.owner or "").strip())
        object.__setattr__(
            self, "write_principals", _strings(self.write_principals))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        if not self.kind:
            raise ValueError("BusinessDocumentSchema.kind 不能为空")

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "current_version": self.current_version,
            "owner": self.owner,
            "write_principals": list(self.write_principals),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class BusinessDocumentRef:
    document_id: str
    kind: str
    schema_version: int
    generation: int
    digest: str
    session_id: str = ""
    task_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "document_id", "kind", "digest", "session_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "schema_version",
            max(1, int(self.schema_version)))
        object.__setattr__(
            self, "generation", max(0, int(self.generation)))
        object.__setattr__(self, "task_ids", _strings(self.task_ids))
        if not self.document_id or not self.kind:
            raise ValueError(
                "BusinessDocumentRef 缺少 document_id/kind")

    def to_dict(self) -> dict[str, object]:
        return {
            "document_id": self.document_id,
            "kind": self.kind,
            "schema_version": self.schema_version,
            "generation": self.generation,
            "digest": self.digest,
            "session_id": self.session_id,
            "task_ids": list(self.task_ids),
        }


@dataclass(frozen=True)
class BusinessDocument:
    document_id: str
    kind: str
    schema_version: int
    generation: int
    data: Mapping[str, object]
    owner: str = ""
    session_id: str = ""
    task_ids: tuple[str, ...] = ()
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "document_id", "kind", "owner", "session_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.document_id or not self.kind:
            raise ValueError(
                "BusinessDocument 缺少 document_id/kind")
        object.__setattr__(
            self, "schema_version",
            max(1, int(self.schema_version)))
        object.__setattr__(
            self, "generation", max(0, int(self.generation)))
        object.__setattr__(self, "task_ids", _strings(self.task_ids))
        object.__setattr__(self, "data", _mapping(self.data))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            {
                "document_id": self.document_id,
                "kind": self.kind,
                "schema_version": self.schema_version,
                "generation": self.generation,
                "data": dict(self.data),
                "session_id": self.session_id,
                "task_ids": list(self.task_ids),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()

    def reference(self) -> BusinessDocumentRef:
        return BusinessDocumentRef(
            document_id=self.document_id,
            kind=self.kind,
            schema_version=self.schema_version,
            generation=self.generation,
            digest=self.digest,
            session_id=self.session_id,
            task_ids=self.task_ids,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "document_id": self.document_id,
            "kind": self.kind,
            "schema_version": self.schema_version,
            "generation": self.generation,
            "data": dict(self.data),
            "owner": self.owner,
            "session_id": self.session_id,
            "task_ids": list(self.task_ids),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
            "digest": self.digest,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "BusinessDocument":
        data = raw.get("data")
        tasks = raw.get("task_ids")
        metadata = raw.get("metadata")
        return cls(
            document_id=str(raw.get("document_id") or ""),
            kind=str(raw.get("kind") or ""),
            schema_version=int(str(raw.get("schema_version") or 1)),
            generation=int(str(raw.get("generation") or 0)),
            data=dict(data) if isinstance(data, Mapping) else {},
            owner=str(raw.get("owner") or ""),
            session_id=str(raw.get("session_id") or ""),
            task_ids=(
                tuple(str(item) for item in tasks)
                if isinstance(tasks, (list, tuple)) else ()
            ),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class BusinessDocumentPatch:
    document_id: str
    expected_generation: int
    schema_version: int
    set_fields: Mapping[str, object] = field(default_factory=dict)
    delete_fields: tuple[str, ...] = ()
    actor_id: str = ""
    task_id: str = ""
    patch_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "document_id", "actor_id", "task_id", "patch_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.document_id:
            raise ValueError("BusinessDocumentPatch.document_id 不能为空")
        object.__setattr__(
            self,
            "expected_generation",
            max(0, int(self.expected_generation)),
        )
        object.__setattr__(
            self, "schema_version", max(1, int(self.schema_version)))
        object.__setattr__(self, "set_fields", _mapping(self.set_fields))
        object.__setattr__(
            self, "delete_fields", _strings(self.delete_fields))
        object.__setattr__(
            self, "patch_id", self.patch_id or f"patch-{uuid4().hex[:16]}")
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def apply(self, data: Mapping[str, object]) -> dict[str, object]:
        updated = dict(data)
        for name in self.delete_fields:
            updated.pop(name, None)
        updated.update(dict(self.set_fields))
        return updated

    def to_dict(self) -> dict[str, object]:
        return {
            "document_id": self.document_id,
            "expected_generation": self.expected_generation,
            "schema_version": self.schema_version,
            "set_fields": dict(self.set_fields),
            "delete_fields": list(self.delete_fields),
            "actor_id": self.actor_id,
            "task_id": self.task_id,
            "patch_id": self.patch_id,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "BusinessDocumentPatch":
        set_fields = raw.get("set_fields")
        return cls(
            document_id=str(raw.get("document_id") or ""),
            expected_generation=int(str(
                raw.get("expected_generation") or 0)),
            schema_version=int(str(
                raw.get("schema_version") or 1)),
            set_fields=(
                dict(set_fields) if isinstance(set_fields, Mapping) else {}),
            delete_fields=_strings(raw.get("delete_fields")),
            actor_id=str(raw.get("actor_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            patch_id=str(raw.get("patch_id") or ""),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class BusinessDocumentMigration:
    kind: str
    from_version: int
    to_version: int
    migrate: Callable[[Mapping[str, object]], Mapping[str, object]]

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", str(self.kind or "").strip())
        object.__setattr__(self, "from_version", int(self.from_version))
        object.__setattr__(self, "to_version", int(self.to_version))
        if (
            not self.kind
            or self.from_version < 1
            or self.to_version != self.from_version + 1
            or not callable(self.migrate)
        ):
            raise ValueError("BusinessDocumentMigration 定义无效")


class BusinessDocumentStorePort(Protocol):
    def get(self, document_id: str) -> BusinessDocument | None: ...

    def commit(self, patch: BusinessDocumentPatch) -> BusinessDocument: ...


__all__ = [
    "BusinessDocument",
    "BusinessDocumentMigration",
    "BusinessDocumentPatch",
    "BusinessDocumentRef",
    "BusinessDocumentSchema",
    "BusinessDocumentStorePort",
]
