"""Derived indexes, object references and cross-store cleanup plans.

Split out of ``contracts.state_objects``; depends on ``state_objects`` for the
enums it describes, never the reverse."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from krelcode.contracts.state_objects import DeletionMode

__all__ = [
    "CrossStoreCommitResult",
    "DerivedIndexState",
    "DerivedIndexStatus",
    "GarbageCollectionResult",
    "ObjectReference",
    "StateObjectDeletionPlan",
]


class DerivedIndexStatus(str, Enum):
    FRESH = "fresh"
    BUILDING = "building"
    STALE = "stale"
    FAILED = "failed"

@dataclass(frozen=True)
class DerivedIndexState:
    index_id: str
    source_manifest_digest: str
    builder_version: str
    status: DerivedIndexStatus | str = DerivedIndexStatus.STALE
    active_generation: int = 0
    previous_generation: int = 0
    embedding_model_version: str = ""
    rebuild_error: str = ""
    updated_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "index_id", "source_manifest_digest", "builder_version",
            "embedding_model_version", "rebuild_error",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.index_id:
            raise ValueError("DerivedIndexState.index_id 不能为空")
        object.__setattr__(
            self, "status", DerivedIndexStatus(self.status))
        object.__setattr__(
            self, "active_generation",
            max(0, int(self.active_generation)))
        object.__setattr__(
            self, "previous_generation",
            max(0, int(self.previous_generation)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "index_id": self.index_id,
            "source_manifest_digest": self.source_manifest_digest,
            "builder_version": self.builder_version,
            "status": DerivedIndexStatus(self.status).value,
            "active_generation": self.active_generation,
            "previous_generation": self.previous_generation,
            "embedding_model_version": self.embedding_model_version,
            "rebuild_error": self.rebuild_error,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }

@dataclass(frozen=True)
class ObjectReference:
    reference_id: str
    source_object_id: str
    target_object_id: str
    reference_type: str
    strong: bool = True
    created_by_task: str = ""
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "reference_id", "source_object_id", "target_object_id",
            "reference_type", "created_by_task",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.source_object_id or not self.target_object_id:
            raise ValueError("ObjectReference 缺少 source/target")
        object.__setattr__(self, "strong", bool(self.strong))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "reference_id": self.reference_id,
            "source_object_id": self.source_object_id,
            "target_object_id": self.target_object_id,
            "reference_type": self.reference_type,
            "strong": self.strong,
            "created_by_task": self.created_by_task,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

@dataclass(frozen=True)
class GarbageCollectionResult:
    candidate_ids: tuple[str, ...] = ()
    collected_ids: tuple[str, ...] = ()
    protected_ids: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "candidate_ids": list(self.candidate_ids),
            "collected_ids": list(self.collected_ids),
            "protected_ids": list(self.protected_ids),
            "errors": list(self.errors),
        }

@dataclass(frozen=True)
class CrossStoreCommitResult:
    plan_id: str
    committed: bool
    atomic_components: tuple[str, ...] = ()
    eventual_components: tuple[str, ...] = ()
    compensated_components: tuple[str, ...] = ()
    stale_objects: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "plan_id": self.plan_id,
            "committed": self.committed,
            "atomic_components": list(self.atomic_components),
            "eventual_components": list(self.eventual_components),
            "compensated_components": list(self.compensated_components),
            "stale_objects": list(self.stale_objects),
            "errors": list(self.errors),
            "metadata": dict(self.metadata),
        }

@dataclass(frozen=True)
class StateObjectDeletionPlan:
    root_object_id: str
    mode: DeletionMode | str
    affected_object_ids: tuple[str, ...] = ()
    blocked_object_ids: tuple[str, ...] = ()
    purge_object_ids: tuple[str, ...] = ()
    derived_indexes: tuple[str, ...] = ()
    reason: str = ""
    policy_version: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "root_object_id": self.root_object_id,
            "mode": DeletionMode(self.mode).value,
            "affected_object_ids": list(self.affected_object_ids),
            "blocked_object_ids": list(self.blocked_object_ids),
            "purge_object_ids": list(self.purge_object_ids),
            "derived_indexes": list(self.derived_indexes),
            "reason": self.reason,
            "policy_version": self.policy_version,
            "metadata": dict(self.metadata),
        }
