"""Session-scoped durable changes spanning documents and Tasks."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Mapping, Sequence
from uuid import uuid4

from .business_document import BusinessDocumentPatch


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
class SessionTaskUpdate:
    """One idempotent Task event committed in a Session transaction."""

    task_id: str
    expected_sequence: int
    event_type: str = "session_progress"
    payload: Mapping[str, object] = field(default_factory=dict)
    require_terminal: bool = False
    event_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "task_id", str(self.task_id or "").strip())
        object.__setattr__(
            self,
            "event_type",
            str(self.event_type or "session_progress").strip(),
        )
        object.__setattr__(
            self, "event_id", str(self.event_id or "").strip())
        object.__setattr__(
            self,
            "expected_sequence",
            max(0, int(self.expected_sequence)),
        )
        object.__setattr__(self, "payload", _mapping(self.payload))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        if not self.task_id:
            raise ValueError("SessionTaskUpdate.task_id 不能为空")

    def with_identity(self, request_id: str) -> "SessionTaskUpdate":
        return replace(
            self,
            event_id=self.event_id or f"{request_id}:task:{self.task_id}",
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "expected_sequence": self.expected_sequence,
            "event_type": self.event_type,
            "payload": dict(self.payload),
            "require_terminal": self.require_terminal,
            "event_id": self.event_id,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "SessionTaskUpdate":
        return cls(
            task_id=str(raw.get("task_id") or ""),
            expected_sequence=int(str(
                raw.get("expected_sequence") or 0)),
            event_type=str(raw.get("event_type") or "session_progress"),
            payload=_mapping(raw.get("payload")),
            require_terminal=bool(raw.get("require_terminal", False)),
            event_id=str(raw.get("event_id") or ""),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class SessionCommitRequest:
    """One business-document patch plus ordered Task progress events."""

    request_id: str
    session_id: str
    actor_id: str = ""
    document_patch: BusinessDocumentPatch | None = None
    task_updates: tuple[SessionTaskUpdate, ...] = ()
    derived_invalidation: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "request_id",
            str(self.request_id or f"session-commit-{uuid4().hex[:16]}").strip(),
        )
        object.__setattr__(
            self, "session_id", str(self.session_id or "").strip())
        object.__setattr__(
            self, "actor_id", str(self.actor_id or "").strip())
        task_updates = tuple(
            update.with_identity(self.request_id)
            for update in self.task_updates
        )
        task_ids = tuple(update.task_id for update in task_updates)
        if len(task_ids) != len(set(task_ids)):
            raise ValueError("同一 Session 提交不能重复更新同一 Task")
        object.__setattr__(self, "task_updates", task_updates)
        object.__setattr__(
            self,
            "derived_invalidation",
            _strings(self.derived_invalidation),
        )
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        if not self.session_id:
            raise ValueError("SessionCommitRequest.session_id 不能为空")
        if self.document_patch is not None and not self.actor_id:
            raise ValueError("提交 BusinessDocument 时必须提供 actor_id")

    @property
    def task_ids(self) -> tuple[str, ...]:
        return tuple(update.task_id for update in self.task_updates)

    def to_dict(self) -> dict[str, object]:
        return {
            "request_id": self.request_id,
            "session_id": self.session_id,
            "actor_id": self.actor_id,
            "document_patch": (
                self.document_patch.to_dict()
                if self.document_patch is not None else None),
            "task_updates": [
                update.to_dict() for update in self.task_updates
            ],
            "derived_invalidation": list(self.derived_invalidation),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "SessionCommitRequest":
        patch_raw = raw.get("document_patch")
        updates_raw = raw.get("task_updates")
        return cls(
            request_id=str(raw.get("request_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            actor_id=str(raw.get("actor_id") or ""),
            document_patch=(
                BusinessDocumentPatch.from_dict(patch_raw)
                if isinstance(patch_raw, Mapping) else None
            ),
            task_updates=tuple(
                SessionTaskUpdate.from_dict(item)
                for item in updates_raw
                if isinstance(item, Mapping)
            ) if isinstance(updates_raw, list) else (),
            derived_invalidation=_strings(
                raw.get("derived_invalidation")),
            metadata=_mapping(raw.get("metadata")),
        )


__all__ = [
    "SessionCommitRequest",
    "SessionTaskUpdate",
]
