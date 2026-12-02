"""Durable cross-store transaction records and recovery states."""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence
from uuid import uuid4


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in values if str(item).strip()))


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _map_mapping(
    value: object,
) -> Mapping[str, Mapping[str, object]]:
    if not isinstance(value, Mapping):
        return MappingProxyType({})
    return MappingProxyType({
        str(key): MappingProxyType(dict(item))
        for key, item in value.items()
        if isinstance(item, Mapping)
    })


class DurableCommitStatus(str, Enum):
    PREPARED = "prepared"
    COMMITTING = "committing"
    ADOPTING = "adopting"
    COMMITTED = "committed"
    ABORTED = "aborted"
    NEEDS_ATTENTION = "needs_attention"

    @property
    def pending(self) -> bool:
        return self in {
            DurableCommitStatus.PREPARED,
            DurableCommitStatus.COMMITTING,
            DurableCommitStatus.ADOPTING,
            DurableCommitStatus.NEEDS_ATTENTION,
        }


@dataclass(frozen=True)
class DurableCommitRecord:
    transaction_id: str
    plan_id: str
    session_id: str = ""
    task_ids: tuple[str, ...] = ()
    status: DurableCommitStatus | str = DurableCommitStatus.PREPARED
    atomic_components: tuple[str, ...] = ()
    completed_components: tuple[str, ...] = ()
    compensated_components: tuple[str, ...] = ()
    eventual_components: tuple[str, ...] = ()
    expected_revisions: Mapping[str, str] = field(default_factory=dict)
    component_manifests: Mapping[
        str, Mapping[str, object]
    ] = field(default_factory=dict)
    errors: tuple[str, ...] = ()
    owner: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "transaction_id", "plan_id", "session_id", "owner",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.transaction_id or not self.plan_id:
            raise ValueError(
                "DurableCommitRecord 缺少 transaction_id/plan_id")
        object.__setattr__(
            self, "status", DurableCommitStatus(self.status))
        for name in (
            "task_ids", "atomic_components", "completed_components",
            "compensated_components", "eventual_components", "errors",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(
            self,
            "expected_revisions",
            MappingProxyType({
                str(key): str(value)
                for key, value in self.expected_revisions.items()
            }),
        )
        object.__setattr__(
            self,
            "component_manifests",
            _map_mapping(self.component_manifests),
        )
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def advance(
        self,
        *,
        status: DurableCommitStatus | str,
        completed_components: Sequence[str] | None = None,
        compensated_components: Sequence[str] | None = None,
        errors: Sequence[str] | None = None,
    ) -> "DurableCommitRecord":
        return replace(
            self,
            status=DurableCommitStatus(status),
            completed_components=(
                tuple(completed_components)
                if completed_components is not None
                else self.completed_components
            ),
            compensated_components=(
                tuple(compensated_components)
                if compensated_components is not None
                else self.compensated_components
            ),
            errors=(
                tuple(errors)
                if errors is not None
                else self.errors
            ),
            updated_at=time.time(),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "transaction_id": self.transaction_id,
            "plan_id": self.plan_id,
            "session_id": self.session_id,
            "task_ids": list(self.task_ids),
            "status": DurableCommitStatus(self.status).value,
            "atomic_components": list(self.atomic_components),
            "completed_components": list(self.completed_components),
            "compensated_components": list(self.compensated_components),
            "eventual_components": list(self.eventual_components),
            "expected_revisions": dict(self.expected_revisions),
            "component_manifests": {
                key: dict(value)
                for key, value in self.component_manifests.items()
            },
            "errors": list(self.errors),
            "owner": self.owner,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "DurableCommitRecord":
        return cls(
            transaction_id=str(raw.get("transaction_id") or ""),
            plan_id=str(raw.get("plan_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            task_ids=_strings(raw.get("task_ids")),
            status=str(raw.get("status") or "prepared"),
            atomic_components=_strings(raw.get("atomic_components")),
            completed_components=_strings(
                raw.get("completed_components")),
            compensated_components=_strings(
                raw.get("compensated_components")),
            eventual_components=_strings(
                raw.get("eventual_components")),
            expected_revisions={
                str(key): str(value)
                for key, value in _mapping(
                    raw.get("expected_revisions")).items()
            },
            component_manifests=_map_mapping(
                raw.get("component_manifests")),
            errors=_strings(raw.get("errors")),
            owner=str(raw.get("owner") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
            metadata=_mapping(raw.get("metadata")),
        )


class DurableCommitStorePort(Protocol):
    def put(self, record: DurableCommitRecord) -> DurableCommitRecord: ...

    def get(self, transaction_id: str) -> DurableCommitRecord | None: ...

    def list_pending(self) -> tuple[DurableCommitRecord, ...]: ...


def new_transaction_id() -> str:
    return f"commit-{uuid4().hex[:24]}"


__all__ = [
    "DurableCommitRecord",
    "DurableCommitStatus",
    "DurableCommitStorePort",
    "new_transaction_id",
]
