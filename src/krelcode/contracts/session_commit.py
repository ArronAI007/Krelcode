"""Session-scoped durable changes spanning documents and Tasks."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Callable, ContextManager, Mapping, Protocol, Sequence
from uuid import uuid4

from .business_document import BusinessDocumentPatch
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.state_pointers import CrossStoreCommitResult
from krelcode.contracts.task_lifecycle import TaskEventCursor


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
    #: 与本次 Task 提交相关的副作用 effect_id（恢复时一条链查到底）
    side_effect_ids: tuple[str, ...] = ()
    #: 可选的计划快照（节点进度），供恢复时还原 PlanControl
    plan_control: Mapping[str, object] = field(default_factory=dict)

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
        object.__setattr__(
            self, "side_effect_ids", _strings(self.side_effect_ids))
        object.__setattr__(self, "plan_control", _mapping(self.plan_control))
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
            "side_effect_ids": list(self.side_effect_ids),
            "plan_control": dict(self.plan_control),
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
            side_effect_ids=_strings(raw.get("side_effect_ids")),
            plan_control=_mapping(raw.get("plan_control")),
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


class SessionCommitEnvelopeStatus(str, Enum):
    PREPARED = "prepared"
    COMMITTING = "committing"
    COMMITTED = "committed"
    ADOPTED = "adopted"
    ABORTED = "aborted"
    NEEDS_ATTENTION = "needs_attention"

    @property
    def unfinished(self) -> bool:
        return self in {
            SessionCommitEnvelopeStatus.PREPARED,
            SessionCommitEnvelopeStatus.COMMITTING,
            SessionCommitEnvelopeStatus.COMMITTED,
        }


@dataclass(frozen=True)
class SessionCommitEnvelope:
    """Immutable Session write set and its durable adoption state."""

    envelope_id: str
    session_id: str
    session_sequence: int
    request: SessionCommitRequest
    status: SessionCommitEnvelopeStatus | str = (
        SessionCommitEnvelopeStatus.PREPARED)
    transaction_id: str = ""
    result: Mapping[str, object] = field(default_factory=dict)
    errors: tuple[str, ...] = ()
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    adopted_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "envelope_id", str(self.envelope_id or "").strip())
        object.__setattr__(
            self, "session_id", str(self.session_id or "").strip())
        object.__setattr__(
            self,
            "session_sequence",
            max(1, int(self.session_sequence)),
        )
        object.__setattr__(
            self, "status", SessionCommitEnvelopeStatus(self.status))
        object.__setattr__(
            self,
            "transaction_id",
            str(self.transaction_id or "").strip(),
        )
        object.__setattr__(self, "result", _mapping(self.result))
        object.__setattr__(self, "errors", _strings(self.errors))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))
        object.__setattr__(
            self, "adopted_at", max(0.0, float(self.adopted_at)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        if not self.envelope_id or not self.session_id:
            raise ValueError(
                "SessionCommitEnvelope 缺少 envelope_id/session_id")
        if self.request.session_id != self.session_id:
            raise ValueError(
                "SessionCommitEnvelope 与 request Session 不一致")

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.request.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()

    def advance(
        self,
        *,
        status: SessionCommitEnvelopeStatus | str,
        transaction_id: str | None = None,
        result: Mapping[str, object] | None = None,
        errors: Sequence[str] | None = None,
    ) -> "SessionCommitEnvelope":
        resolved = SessionCommitEnvelopeStatus(status)
        return replace(
            self,
            status=resolved,
            transaction_id=(
                self.transaction_id
                if transaction_id is None else str(transaction_id)),
            result=(
                dict(self.result) if result is None else dict(result)),
            errors=(
                tuple(self.errors) if errors is None else tuple(errors)),
            updated_at=time.time(),
            adopted_at=(
                time.time()
                if resolved is SessionCommitEnvelopeStatus.ADOPTED
                else self.adopted_at),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "envelope_id": self.envelope_id,
            "session_id": self.session_id,
            "session_sequence": self.session_sequence,
            "request": self.request.to_dict(),
            "request_digest": self.digest,
            "status": SessionCommitEnvelopeStatus(self.status).value,
            "transaction_id": self.transaction_id,
            "result": dict(self.result),
            "errors": list(self.errors),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "adopted_at": self.adopted_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "SessionCommitEnvelope":
        request_raw = raw.get("request")
        if not isinstance(request_raw, Mapping):
            raise ValueError("SessionCommitEnvelope.request 缺失")
        result_raw = raw.get("result")
        metadata_raw = raw.get("metadata")
        return cls(
            envelope_id=str(raw.get("envelope_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            session_sequence=int(str(
                raw.get("session_sequence") or 1)),
            request=SessionCommitRequest.from_dict(request_raw),
            status=str(raw.get("status") or "prepared"),
            transaction_id=str(raw.get("transaction_id") or ""),
            result=(
                dict(result_raw)
                if isinstance(result_raw, Mapping) else {}),
            errors=_strings(raw.get("errors")),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
            adopted_at=float(str(raw.get("adopted_at") or 0.0)),
            metadata=(
                dict(metadata_raw)
                if isinstance(metadata_raw, Mapping) else {}),
        )


class SessionCommitEnvelopeStorePort(Protocol):
    def locked(self, session_id: str) -> ContextManager[None]: ...

    def prepare(
        self,
        request: SessionCommitRequest,
    ) -> SessionCommitEnvelope: ...

    def get(self, envelope_id: str) -> SessionCommitEnvelope | None: ...

    def find_request(
        self,
        session_id: str,
        request_id: str,
    ) -> SessionCommitEnvelope | None: ...

    def list_unfinished(
        self,
        session_id: str = "",
    ) -> tuple[SessionCommitEnvelope, ...]: ...

    def put(
        self,
        envelope: SessionCommitEnvelope,
    ) -> SessionCommitEnvelope: ...


class SessionTaskRuntimePort(Protocol):
    """Narrow Task-runtime view required by a Session commit."""

    def inspect(self, task_id: str) -> RuntimeTaskState: ...

    def task(self, task_id: str) -> RuntimeTask: ...

    def record_event(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "",
        event_id: str = "",
        publish_notification: bool = True,
        increment_state_sequence: bool = True,
    ) -> TaskEventCursor: ...

    def read_events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> Sequence[Mapping[str, object]]: ...

    def update_state_pointer(
        self,
        task_id: str,
        **changes: object,
    ) -> object | None: ...

    def publish_task_state(
        self,
        task_id: str,
        *,
        event_type: str = "task_state_adopted",
    ) -> None: ...

    def flush_progress(self, task_id: str = "") -> int: ...


class SessionCommitPort(Protocol):
    """Harness-facing port for one atomic document + Task Session change.

    The harness owns no journal, coordinator or envelope store.  Composition
    injects an implementation that binds those durable concerns, so a Session
    commit stays a single call from the harness point of view.
    """

    def commit(
        self,
        request: SessionCommitRequest,
        *,
        invalidate: Callable[[str], object] | None = None,
    ) -> CrossStoreCommitResult: ...

    def recover_pending(
        self,
        *,
        invalidate: Callable[[str], object] | None = None,
    ) -> tuple[CrossStoreCommitResult, ...]: ...


__all__ = [
    "SessionCommitEnvelope",
    "SessionCommitEnvelopeStatus",
    "SessionCommitEnvelopeStorePort",
    "SessionCommitPort",
    "SessionCommitRequest",
    "SessionTaskRuntimePort",
    "SessionTaskUpdate",
]
