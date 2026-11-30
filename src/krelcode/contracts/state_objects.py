"""Unified manifests and consistency contracts for layered Agent state."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence

from .architecture import ResourceKind, ResourceRef


class StateObjectKind(str, Enum):
    TASK_STATE = "task_state"
    EVENT_LOG = "event_log"
    CHECKPOINT = "checkpoint"
    SNAPSHOT = "snapshot"
    WORKSPACE = "workspace"
    ARTIFACT = "artifact"
    EVIDENCE = "evidence"
    MEMORY = "memory"
    KNOWLEDGE_DOCUMENT = "knowledge_document"
    KNOWLEDGE_CHUNK = "knowledge_chunk"
    CONTEXT_SUMMARY = "context_summary"
    REPO_MAP_CACHE = "repo_map_cache"
    EVALUATION_DATA = "evaluation_data"
    SEMANTIC_ENTITY = "semantic_entity"
    SEMANTIC_RELATION = "semantic_relation"
    SKILL = "skill"
    TEMPLATE = "template"


class StateScope(str, Enum):
    GLOBAL = "global"
    TENANT = "tenant"
    ORGANIZATION = "organization"
    PROJECT = "project"
    USER = "user"
    SESSION = "session"
    TASK = "task"


class StateConsistencyClass(str, Enum):
    TRANSACTIONAL = "transactional"
    CAS = "cas"
    APPEND_ONLY = "append_only"
    OBJECT_VERSIONED = "object_versioned"
    EVENTUAL_SEARCH = "eventual_search"
    RELATIONAL = "relational"


class StateObjectStatus(str, Enum):
    DRAFT = "draft"
    ACTIVE = "active"
    STALE = "stale"
    READ_BLOCKED = "read_blocked"
    QUARANTINED = "quarantined"
    DELETED = "deleted"
    LEGAL_HOLD = "legal_hold"


class DeletionMode(str, Enum):
    DECAY = "decay"
    BLOCK_READS = "block_reads"
    QUARANTINE = "quarantine"
    PURGE = "purge"
    TOMBSTONE = "tombstone"
    LEGAL_HOLD = "legal_hold"


class SemanticEntityType(str, Enum):
    REPOSITORY = "repository"
    MODULE = "module"
    PACKAGE = "package"
    SERVICE = "service"
    API = "api"
    SYMBOL = "symbol"
    TEST = "test"
    DEPENDENCY = "dependency"
    ISSUE = "issue"
    OWNERSHIP = "ownership"
    CHANGE = "change"


class SemanticRelationType(str, Enum):
    IMPORTS = "imports"
    EXPOSES = "exposes"
    VERIFIES = "verifies"
    AFFECTS = "affects"
    OWNS = "owns"
    DEPENDS_ON = "depends_on"
    CONTAINS = "contains"
    REFERENCES = "references"


@dataclass(frozen=True)
class StateAccessPolicy:
    read_scopes: tuple[StateScope, ...] = ()
    write_scopes: tuple[StateScope, ...] = ()
    allowed_principal_ids: tuple[str, ...] = ()
    sensitivity: str = "internal"
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "read_scopes",
            tuple(StateScope(item) for item in self.read_scopes),
        )
        object.__setattr__(
            self,
            "write_scopes",
            tuple(StateScope(item) for item in self.write_scopes),
        )
        object.__setattr__(
            self,
            "allowed_principal_ids",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.allowed_principal_ids
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "sensitivity", str(self.sensitivity or "internal").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "read_scopes": [item.value for item in self.read_scopes],
            "write_scopes": [item.value for item in self.write_scopes],
            "allowed_principal_ids": list(self.allowed_principal_ids),
            "sensitivity": self.sensitivity,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class StateObjectManifest:
    object_id: str
    object_kind: StateObjectKind | str
    scope: StateScope | str
    tenant_id: str = ""
    principal_id: str = ""
    project_id: str = ""
    session_id: str = ""
    task_id: str = ""
    owner: str = ""
    source: str = ""
    version: str = ""
    generation: int = 0
    digest: str = ""
    status: StateObjectStatus | str = StateObjectStatus.ACTIVE
    sensitivity: str = "internal"
    retention: str = ""
    consistency_class: StateConsistencyClass | str = (
        StateConsistencyClass.OBJECT_VERSIONED)
    physical_backend: str = ""
    derived_from: tuple[str, ...] = ()
    derived_objects: tuple[str, ...] = ()
    access_policy: StateAccessPolicy = field(default_factory=StateAccessPolicy)
    resource_ref: ResourceRef | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    expires_at: float | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "object_id",
            str(self.object_id or f"state-{uuid.uuid4().hex[:16]}").strip(),
        )
        object.__setattr__(self, "object_kind", StateObjectKind(self.object_kind))
        object.__setattr__(self, "scope", StateScope(self.scope))
        for name in (
            "object_id", "tenant_id", "principal_id", "project_id",
            "session_id", "task_id", "owner", "source", "version",
            "digest", "sensitivity", "retention", "physical_backend",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "generation", max(0, int(self.generation)))
        object.__setattr__(
            self, "status", StateObjectStatus(self.status))
        object.__setattr__(
            self,
            "consistency_class",
            StateConsistencyClass(self.consistency_class),
        )
        for name in ("derived_from", "derived_objects"):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip()
                    for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self,
            "updated_at",
            max(self.created_at, float(self.updated_at)),
        )
        if self.expires_at is not None:
            object.__setattr__(
                self, "expires_at", float(self.expires_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def manifest_digest(self) -> str:
        return _digest(self.to_dict(include_manifest_digest=False))

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and time.time() >= self.expires_at

    def to_dict(
        self,
        *,
        include_manifest_digest: bool = True,
    ) -> dict[str, object]:
        record: dict[str, object] = {
            "object_id": self.object_id,
            "object_kind": StateObjectKind(self.object_kind).value,
            "scope": StateScope(self.scope).value,
            "tenant_id": self.tenant_id,
            "principal_id": self.principal_id,
            "project_id": self.project_id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "owner": self.owner,
            "source": self.source,
            "version": self.version,
            "generation": self.generation,
            "digest": self.digest,
            "status": StateObjectStatus(self.status).value,
            "sensitivity": self.sensitivity,
            "retention": self.retention,
            "consistency_class": StateConsistencyClass(
                self.consistency_class).value,
            "physical_backend": self.physical_backend,
            "derived_from": list(self.derived_from),
            "derived_objects": list(self.derived_objects),
            "access_policy": self.access_policy.to_dict(),
            "resource_ref": (
                self.resource_ref.to_dict()
                if self.resource_ref is not None else None),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "metadata": dict(self.metadata),
        }
        if include_manifest_digest:
            record["manifest_digest"] = self.manifest_digest
        return record


@dataclass(frozen=True)
class StorageCapabilities:
    backend: str
    transactional: bool = False
    append_only: bool = False
    object_versioning: bool = False
    full_text_search: bool = False
    vector_search: bool = False
    graph_relations: bool = False
    snapshot: bool = False
    atomic_delete: bool = False
    consistency_model: str = "eventual"
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("backend", "consistency_model"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.backend:
            raise ValueError("StorageCapabilities.backend 不能为空")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "backend": self.backend,
            "transactional": self.transactional,
            "append_only": self.append_only,
            "object_versioning": self.object_versioning,
            "full_text_search": self.full_text_search,
            "vector_search": self.vector_search,
            "graph_relations": self.graph_relations,
            "snapshot": self.snapshot,
            "atomic_delete": self.atomic_delete,
            "consistency_model": self.consistency_model,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class CrossStoreCommitPlan:
    plan_id: str
    atomic_components: tuple[str, ...] = ()
    eventual_components: tuple[str, ...] = ()
    compensation_components: tuple[str, ...] = ()
    derived_invalidation: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "plan_id",
            str(self.plan_id or f"commit-{uuid.uuid4().hex[:16]}").strip(),
        )
        for name in (
            "atomic_components", "eventual_components",
            "compensation_components", "derived_invalidation",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "plan_id": self.plan_id,
            "atomic_components": list(self.atomic_components),
            "eventual_components": list(self.eventual_components),
            "compensation_components": list(self.compensation_components),
            "derived_invalidation": list(self.derived_invalidation),
            "metadata": dict(self.metadata),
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


@dataclass(frozen=True)
class ProjectSemanticEntity:
    entity_id: str
    entity_type: SemanticEntityType | str
    name: str
    scope: StateScope | str = StateScope.PROJECT
    tenant_id: str = ""
    project_id: str = ""
    source: str = ""
    version: str = ""
    digest: str = ""
    status: str = "active"
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "entity_id", "name", "tenant_id", "project_id",
            "source", "version", "digest", "status",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.entity_id or not self.name:
            raise ValueError("ProjectSemanticEntity 缺少 id/name")
        object.__setattr__(
            self, "entity_type", SemanticEntityType(self.entity_type))
        object.__setattr__(self, "scope", StateScope(self.scope))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "entity_id": self.entity_id,
            "entity_type": SemanticEntityType(self.entity_type).value,
            "name": self.name,
            "scope": StateScope(self.scope).value,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "source": self.source,
            "version": self.version,
            "digest": self.digest,
            "status": self.status,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ProjectSemanticRelation:
    relation_id: str
    relation_type: SemanticRelationType | str
    source_entity_id: str
    target_entity_id: str
    confidence: float = 1.0
    source: str = ""
    digest: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "relation_id", "source_entity_id", "target_entity_id",
            "source", "digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.relation_id,
            self.source_entity_id,
            self.target_entity_id,
        )):
            raise ValueError("ProjectSemanticRelation 缺少 id/endpoint")
        object.__setattr__(
            self, "relation_type", SemanticRelationType(self.relation_type))
        object.__setattr__(
            self,
            "confidence",
            min(1.0, max(0.0, float(self.confidence))),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "relation_id": self.relation_id,
            "relation_type": SemanticRelationType(
                self.relation_type).value,
            "source_entity_id": self.source_entity_id,
            "target_entity_id": self.target_entity_id,
            "confidence": self.confidence,
            "source": self.source,
            "digest": self.digest,
            "metadata": dict(self.metadata),
        }


class VectorIndexPort(Protocol):
    def upsert(
        self,
        object_id: str,
        text: str,
        metadata: Mapping[str, object],
    ) -> None: ...

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        filters: Mapping[str, object] | None = None,
    ) -> tuple[Mapping[str, object], ...]: ...

    def delete(self, object_id: str) -> bool: ...


class GraphStorePort(Protocol):
    def upsert_entity(self, entity: ProjectSemanticEntity) -> None: ...

    def upsert_relation(self, relation: ProjectSemanticRelation) -> None: ...

    def neighbors(
        self,
        entity_id: str,
        *,
        relation_types: Sequence[SemanticRelationType | str] = (),
        depth: int = 1,
    ) -> tuple[ProjectSemanticEntity, ...]: ...

    def impact(
        self,
        entity_id: str,
        *,
        max_depth: int = 3,
    ) -> tuple[ProjectSemanticEntity, ...]: ...


class HybridSearchPort(Protocol):
    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        filters: Mapping[str, object] | None = None,
    ) -> tuple[Mapping[str, object], ...]: ...


def resource_ref_to_manifest(
    resource: ResourceRef,
    *,
    object_kind: StateObjectKind | str,
    consistency_class: StateConsistencyClass | str,
    source: str = "",
    owner: str = "",
    retention: str = "",
) -> StateObjectManifest:
    return StateObjectManifest(
        object_id=resource.stable_id,
        object_kind=object_kind,
        scope=_resource_scope(resource),
        tenant_id=resource.tenant_id,
        principal_id=resource.owner_principal_id,
        project_id=str(resource.metadata.get("project_id") or ""),
        session_id=str(resource.metadata.get("session_id") or ""),
        task_id=resource.task_id,
        owner=owner,
        source=source or resource.uri,
        version=resource.version,
        generation=resource.generation,
        digest=resource.digest,
        retention=retention or resource.retention,
        consistency_class=consistency_class,
        physical_backend=resource.storage_backend,
        resource_ref=resource,
        metadata=dict(resource.metadata),
    )


def _resource_scope(resource: ResourceRef) -> StateScope:
    if resource.task_id:
        return StateScope.TASK
    if resource.metadata.get("session_id"):
        return StateScope.SESSION
    if resource.metadata.get("project_id"):
        return StateScope.PROJECT
    if resource.owner_principal_id:
        return StateScope.USER
    if resource.tenant_id:
        return StateScope.TENANT
    return StateScope.GLOBAL


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, Sequence) and not isinstance(
        value, (bytes, bytearray)
    ):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        text for item in values if (text := str(item).strip())))


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


__all__ = [
    "CrossStoreCommitPlan",
    "CrossStoreCommitResult",
    "DeletionMode",
    "GraphStorePort",
    "HybridSearchPort",
    "ProjectSemanticEntity",
    "ProjectSemanticRelation",
    "SemanticEntityType",
    "SemanticRelationType",
    "StateAccessPolicy",
    "StateConsistencyClass",
    "StateObjectDeletionPlan",
    "StateObjectKind",
    "StateObjectManifest",
    "StateObjectStatus",
    "StateScope",
    "StorageCapabilities",
    "VectorIndexPort",
    "resource_ref_to_manifest",
]
