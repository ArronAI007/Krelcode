"""Unified manifests and consistency contracts for layered Agent state."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Iterable, Mapping, Protocol, Sequence

from .architecture import ResourceKind, ResourceRef
from .catalog import MetadataVisibility, PolicyRef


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
    DERIVED_VIEW = "derived_view"
    EXECUTION = "execution"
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


class RebuildCostClass(str, Enum):
    NONE = "none"
    CHEAP = "cheap"
    MODERATE = "moderate"
    EXPENSIVE = "expensive"


class StateObjectStatus(str, Enum):
    DRAFT = "draft"
    ACTIVE = "active"
    STALE = "stale"
    ARCHIVED = "archived"
    SUPERSEDED = "superseded"
    READ_BLOCKED = "read_blocked"
    QUARANTINED = "quarantined"
    DELETED = "deleted"
    LEGAL_HOLD = "legal_hold"

class DeletionMode(str, Enum):
    DECAY = "decay"
    ARCHIVE = "archive"
    SUPERSEDE = "supersede"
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
    workspace_id: str = ""
    agent_id: str = ""
    execution_id: str = ""
    session_id: str = ""
    task_id: str = ""
    owner: str = ""
    source: str = ""
    source_system: str = ""
    version: str = ""
    generation: int = 0
    digest: str = ""
    size_bytes: int = 0
    rebuildable: bool = False
    rebuild_cost_class: RebuildCostClass | str = RebuildCostClass.NONE
    retention_rule_id: str = ""
    status: StateObjectStatus | str = StateObjectStatus.ACTIVE
    sensitivity: str = "internal"
    retention: str = ""
    consistency_class: StateConsistencyClass | str = (
        StateConsistencyClass.OBJECT_VERSIONED)
    physical_backend: str = ""
    derived_from: tuple[str, ...] = ()
    derived_objects: tuple[str, ...] = ()
    access_policy: StateAccessPolicy = field(default_factory=StateAccessPolicy)
    policy_ref: PolicyRef | None = None
    policy_refs: tuple[PolicyRef, ...] = ()
    resource_ref: ResourceRef | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    expires_at: float | None = None
    last_used_at: float = 0.0
    access_count: int = 0
    last_verified_at: float = 0.0
    stale_source: tuple[str, ...] = ()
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
            "workspace_id", "agent_id", "execution_id",
            "session_id", "task_id", "owner", "source", "source_system",
            "version",
            "digest", "sensitivity", "retention", "physical_backend",
            "retention_rule_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.source_system:
            object.__setattr__(
                self,
                "source_system",
                self.physical_backend or "krelcode",
            )
        object.__setattr__(
            self, "generation", max(0, int(self.generation)))
        object.__setattr__(
            self, "size_bytes", max(0, int(self.size_bytes)))
        object.__setattr__(self, "rebuildable", bool(self.rebuildable))
        object.__setattr__(
            self,
            "rebuild_cost_class",
            RebuildCostClass(self.rebuild_cost_class),
        )
        if self.rebuildable and (
            RebuildCostClass(self.rebuild_cost_class)
            is RebuildCostClass.NONE
        ):
            object.__setattr__(
                self,
                "rebuild_cost_class",
                RebuildCostClass.MODERATE,
            )
        if not self.rebuildable:
            object.__setattr__(
                self,
                "rebuild_cost_class",
                RebuildCostClass.NONE,
            )
        object.__setattr__(
            self, "status", StateObjectStatus(self.status))
        object.__setattr__(
            self,
            "consistency_class",
            StateConsistencyClass(self.consistency_class),
        )
        for name in ("derived_from", "derived_objects", "stale_source"):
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
            self, "last_used_at", max(0.0, float(self.last_used_at)))
        object.__setattr__(
            self, "access_count", max(0, int(self.access_count)))
        object.__setattr__(
            self,
            "last_verified_at",
            max(0.0, float(self.last_verified_at)),
        )
        policy_ref = self.policy_ref
        policy_refs = _normalize_policy_refs(self.policy_refs)
        if policy_ref is None:
            policy_ref = (
                policy_refs[0]
                if policy_refs else PolicyRef(
                    policy_id="state-object-default",
                    sensitivity=self.sensitivity or "internal",
                    visibility=_default_metadata_visibility(
                        StateScope(self.scope)),
                    retention=self.retention,
                )
            )
        elif not isinstance(policy_ref, PolicyRef):
            raise ValueError("policy_ref 必须是 PolicyRef")
        policy_refs = _normalize_policy_refs((policy_ref, *policy_refs))
        sensitivity = _maximum_sensitivity(
            self.sensitivity,
            self.access_policy.sensitivity,
            *(item.sensitivity for item in policy_refs),
        )
        if policy_ref.sensitivity != sensitivity:
            policy_ref = replace(policy_ref, sensitivity=sensitivity)
        if self.access_policy.sensitivity != sensitivity:
            object.__setattr__(
                self,
                "access_policy",
                replace(self.access_policy, sensitivity=sensitivity),
            )
        object.__setattr__(self, "policy_ref", policy_ref)
        object.__setattr__(self, "policy_refs", policy_refs)
        object.__setattr__(
            self,
            "sensitivity",
            sensitivity,
        )
        object.__setattr__(
            self,
            "retention",
            self.retention or policy_ref.retention,
        )
        if not self.retention_rule_id:
            object.__setattr__(
                self,
                "retention_rule_id",
                (
                    f"{StateObjectKind(self.object_kind).value}:"
                    f"{self.retention or StateScope(self.scope).value}"
                ),
            )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def manifest_digest(self) -> str:
        return _digest(self.to_dict(include_manifest_digest=False))

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and time.time() >= self.expires_at

    @property
    def metadata_visibility(self) -> MetadataVisibility:
        return _strictest_visibility(
            MetadataVisibility(item.visibility)
            for item in self.policy_refs
        )

    def record_access(self, *, at: float | None = None) -> "StateObjectManifest":
        observed = time.time() if at is None else float(at)
        return replace(
            self,
            last_used_at=max(self.last_used_at, observed),
            access_count=self.access_count + 1,
        )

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
            "workspace_id": self.workspace_id,
            "agent_id": self.agent_id,
            "execution_id": self.execution_id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "owner": self.owner,
            "source": self.source,
            "source_system": self.source_system,
            "version": self.version,
            "generation": self.generation,
            "digest": self.digest,
            "size_bytes": self.size_bytes,
            "rebuildable": self.rebuildable,
            "rebuild_cost_class": RebuildCostClass(
                self.rebuild_cost_class).value,
            "retention_rule_id": self.retention_rule_id,
            "status": StateObjectStatus(self.status).value,
            "sensitivity": self.sensitivity,
            "retention": self.retention,
            "consistency_class": StateConsistencyClass(
                self.consistency_class).value,
            "physical_backend": self.physical_backend,
            "derived_from": list(self.derived_from),
            "derived_objects": list(self.derived_objects),
            "access_policy": self.access_policy.to_dict(),
            "policy_ref": (
                self.policy_ref.to_dict()
                if self.policy_ref is not None else None),
            "policy_refs": [
                item.to_dict() for item in self.policy_refs
            ],
            "resource_ref": (
                self.resource_ref.to_dict()
                if self.resource_ref is not None else None),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "last_used_at": self.last_used_at,
            "access_count": self.access_count,
            "last_verified_at": self.last_verified_at,
            "stale_source": list(self.stale_source),
            "metadata_visibility": self.metadata_visibility.value,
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
class StateConsistencyRequirement:
    object_kind: StateObjectKind | str
    consistency_class: StateConsistencyClass | str
    required_capabilities: tuple[str, ...] = ()
    recovery_guarantee: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "object_kind", StateObjectKind(self.object_kind))
        object.__setattr__(
            self,
            "consistency_class",
            StateConsistencyClass(self.consistency_class),
        )
        object.__setattr__(
            self, "required_capabilities",
            _strings(self.required_capabilities))
        object.__setattr__(
            self, "recovery_guarantee",
            str(self.recovery_guarantee or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def validate(
        self,
        manifest: "StateObjectManifest",
        capabilities: StorageCapabilities,
    ) -> tuple[str, ...]:
        errors: list[str] = []
        if manifest.object_kind is not self.object_kind:
            errors.append(
                f"object kind 不匹配: "
                f"{StateObjectKind(manifest.object_kind).value}")
        if manifest.consistency_class is not self.consistency_class:
            errors.append(
                f"consistency class 不匹配: "
                f"{StateConsistencyClass(manifest.consistency_class).value}")
        for name in self.required_capabilities:
            if not bool(getattr(capabilities, name, False)):
                errors.append(f"backend 缺少能力: {name}")
        return tuple(errors)

    def to_dict(self) -> dict[str, object]:
        return {
            "object_kind": StateObjectKind(self.object_kind).value,
            "consistency_class": StateConsistencyClass(
                self.consistency_class).value,
            "required_capabilities": list(self.required_capabilities),
            "recovery_guarantee": self.recovery_guarantee,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class StatePointer:
    pointer_id: str
    task_id: str
    tenant_id: str = ""
    principal_id: str = ""
    project_id: str = ""
    workspace_id: str = ""
    worker_id: str = ""
    lease_id: str = ""
    execution_epoch: int = 0
    fence_token: str = ""
    state_sequence: int = 0
    event_cursor: int = 0
    commit_id: str = ""
    event_id: str = ""
    event_digest: str = ""
    checkpoint_id: str = ""
    workspace_generation: int = 0
    workspace_snapshot_id: str = ""
    artifact_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    state_object_manifest_digest: str = ""
    committed_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "pointer_id",
            str(
                self.pointer_id or f"pointer-{uuid.uuid4().hex[:16]}"
            ).strip(),
        )
        for name in (
            "pointer_id", "task_id", "tenant_id", "principal_id",
            "project_id", "workspace_id", "fence_token", "checkpoint_id",
            "workspace_snapshot_id", "state_object_manifest_digest",
            "commit_id", "event_id", "event_digest", "worker_id", "lease_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.task_id:
            raise ValueError("StatePointer.task_id 不能为空")
        for name in (
            "execution_epoch", "state_sequence", "event_cursor",
            "workspace_generation",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self, "artifact_refs", _strings(self.artifact_refs))
        object.__setattr__(
            self, "evidence_refs", _strings(self.evidence_refs))
        object.__setattr__(
            self, "committed_at", max(0.0, float(self.committed_at)))
        if self.event_cursor > 0 and (
            not self.event_id or not self.event_digest
        ):
            raise ValueError(
                "StatePointer 非零 event_cursor 必须包含 event_id/event_digest")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "pointer_id": self.pointer_id,
            "task_id": self.task_id,
            "tenant_id": self.tenant_id,
            "principal_id": self.principal_id,
            "project_id": self.project_id,
            "workspace_id": self.workspace_id,
            "worker_id": self.worker_id,
            "lease_id": self.lease_id,
            "execution_epoch": self.execution_epoch,
            "fence_token": self.fence_token,
            "state_sequence": self.state_sequence,
            "event_cursor": self.event_cursor,
            "commit_id": self.commit_id,
            "event_id": self.event_id,
            "event_digest": self.event_digest,
            "checkpoint_id": self.checkpoint_id,
            "workspace_generation": self.workspace_generation,
            "workspace_snapshot_id": self.workspace_snapshot_id,
            "artifact_refs": list(self.artifact_refs),
            "evidence_refs": list(self.evidence_refs),
            "state_object_manifest_digest": (
                self.state_object_manifest_digest),
            "committed_at": self.committed_at,
            "metadata": dict(self.metadata),
        }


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


class TransactionalStateStoragePort(Protocol):
    @property
    def storage_capabilities(self) -> StorageCapabilities: ...

    def compare_and_set(
        self,
        key: str,
        expected_version: str,
        value: Mapping[str, object],
    ) -> bool: ...


class DistributedObjectStoragePort(Protocol):
    @property
    def storage_capabilities(self) -> StorageCapabilities: ...

    def put_if_absent(
        self,
        key: str,
        value: object,
        *,
        digest: str,
    ) -> bool: ...

    def get(self, key: str) -> object | None: ...

    def delete(self, key: str) -> bool: ...


@dataclass(frozen=True)
class CrossStoreCommitPlan:
    plan_id: str
    session_id: str = ""
    task_ids: tuple[str, ...] = ()
    atomic_components: tuple[str, ...] = ()
    eventual_components: tuple[str, ...] = ()
    compensation_components: tuple[str, ...] = ()
    derived_invalidation: tuple[str, ...] = ()
    expected_revisions: Mapping[str, str] = field(default_factory=dict)
    component_manifests: Mapping[
        str, Mapping[str, object]
    ] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "plan_id",
            str(self.plan_id or f"commit-{uuid.uuid4().hex[:16]}").strip(),
        )
        object.__setattr__(
            self, "session_id", str(self.session_id or "").strip())
        for name in (
            "task_ids", "atomic_components", "eventual_components",
            "compensation_components", "derived_invalidation",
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
            MappingProxyType({
                str(key): MappingProxyType(dict(value))
                for key, value in self.component_manifests.items()
                if isinstance(value, Mapping)
            }),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "plan_id": self.plan_id,
            "session_id": self.session_id,
            "task_ids": list(self.task_ids),
            "atomic_components": list(self.atomic_components),
            "eventual_components": list(self.eventual_components),
            "compensation_components": list(self.compensation_components),
            "derived_invalidation": list(self.derived_invalidation),
            "expected_revisions": dict(self.expected_revisions),
            "component_manifests": {
                key: dict(value)
                for key, value in self.component_manifests.items()
            },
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


def default_state_consistency_requirements(
) -> Mapping[StateObjectKind, StateConsistencyRequirement]:
    values = (
        StateConsistencyRequirement(
            StateObjectKind.TASK_STATE,
            StateConsistencyClass.CAS,
            ("transactional", "object_versioning", "snapshot"),
            "exactly_one_authoritative_state_pointer",
        ),
        StateConsistencyRequirement(
            StateObjectKind.EVENT_LOG,
            StateConsistencyClass.APPEND_ONLY,
            ("append_only",),
            "monotonic_event_cursor",
        ),
        StateConsistencyRequirement(
            StateObjectKind.CHECKPOINT,
            StateConsistencyClass.CAS,
            ("object_versioning", "snapshot"),
            "resume_safe_checkpoint",
        ),
        StateConsistencyRequirement(
            StateObjectKind.SNAPSHOT,
            StateConsistencyClass.OBJECT_VERSIONED,
            ("snapshot",),
            "restorable_snapshot",
        ),
        StateConsistencyRequirement(
            StateObjectKind.WORKSPACE,
            StateConsistencyClass.OBJECT_VERSIONED,
            ("object_versioning", "snapshot"),
            "workspace_generation_integrity",
        ),
        StateConsistencyRequirement(
            StateObjectKind.ARTIFACT,
            StateConsistencyClass.OBJECT_VERSIONED,
            ("object_versioning", "atomic_delete"),
            "content_digest_integrity",
        ),
        StateConsistencyRequirement(
            StateObjectKind.EVIDENCE,
            StateConsistencyClass.OBJECT_VERSIONED,
            ("object_versioning",),
            "immutable_evidence_reference",
        ),
        StateConsistencyRequirement(
            StateObjectKind.MEMORY,
            StateConsistencyClass.OBJECT_VERSIONED,
            ("object_versioning", "full_text_search"),
            "scoped_memory_revision",
        ),
        StateConsistencyRequirement(
            StateObjectKind.KNOWLEDGE_DOCUMENT,
            StateConsistencyClass.EVENTUAL_SEARCH,
            ("object_versioning", "full_text_search"),
            "source_version_and_freshness",
        ),
        StateConsistencyRequirement(
            StateObjectKind.KNOWLEDGE_CHUNK,
            StateConsistencyClass.EVENTUAL_SEARCH,
            ("full_text_search",),
            "rebuildable_derived_index",
        ),
        StateConsistencyRequirement(
            StateObjectKind.CONTEXT_SUMMARY,
            StateConsistencyClass.EVENTUAL_SEARCH,
            ("object_versioning",),
            "source_covered_compaction",
        ),
        StateConsistencyRequirement(
            StateObjectKind.REPO_MAP_CACHE,
            StateConsistencyClass.EVENTUAL_SEARCH,
            ("object_versioning",),
            "rebuildable_project_projection",
        ),
        StateConsistencyRequirement(
            StateObjectKind.EVALUATION_DATA,
            StateConsistencyClass.OBJECT_VERSIONED,
            ("object_versioning",),
            "protected_evaluation_evidence",
        ),
        StateConsistencyRequirement(
            StateObjectKind.SEMANTIC_ENTITY,
            StateConsistencyClass.RELATIONAL,
            ("graph_relations", "object_versioning"),
            "graph_identity_integrity",
        ),
        StateConsistencyRequirement(
            StateObjectKind.SEMANTIC_RELATION,
            StateConsistencyClass.RELATIONAL,
            ("graph_relations",),
            "graph_relation_integrity",
        ),
        StateConsistencyRequirement(
            StateObjectKind.SKILL,
            StateConsistencyClass.OBJECT_VERSIONED,
            ("object_versioning",),
            "versioned_capability_asset",
        ),
        StateConsistencyRequirement(
            StateObjectKind.TEMPLATE,
            StateConsistencyClass.OBJECT_VERSIONED,
            ("object_versioning",),
            "immutable_template_version",
        ),
    )
    return MappingProxyType({
        StateObjectKind(item.object_kind): item for item in values
    })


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


def _default_metadata_visibility(scope: StateScope) -> MetadataVisibility:
    return {
        StateScope.GLOBAL: MetadataVisibility.PUBLIC,
        StateScope.TENANT: MetadataVisibility.TENANT,
        StateScope.ORGANIZATION: MetadataVisibility.ORGANIZATION,
        StateScope.PROJECT: MetadataVisibility.PROJECT,
        StateScope.USER: MetadataVisibility.PRIVATE,
        StateScope.SESSION: MetadataVisibility.PRIVATE,
        StateScope.TASK: MetadataVisibility.PRIVATE,
    }[scope]


def _normalize_policy_refs(
    values: Sequence[PolicyRef],
) -> tuple[PolicyRef, ...]:
    output: dict[tuple[str, str], PolicyRef] = {}
    for item in values:
        if not isinstance(item, PolicyRef):
            raise ValueError("policy_refs 只能包含 PolicyRef")
        output.setdefault((item.policy_id, item.version), item)
    return tuple(output.values())


def _strictest_visibility(
    values: Iterable[MetadataVisibility],
) -> MetadataVisibility:
    order = {
        MetadataVisibility.PUBLIC: 0,
        MetadataVisibility.TENANT: 1,
        MetadataVisibility.ORGANIZATION: 2,
        MetadataVisibility.PROJECT: 3,
        MetadataVisibility.PRIVATE: 4,
        MetadataVisibility.SYSTEM: 5,
    }
    candidates = tuple(values)
    return max(
        candidates or (MetadataVisibility.PRIVATE,),
        key=lambda item: order[MetadataVisibility(item)],
    )


def _maximum_sensitivity(*values: str) -> str:
    order = {
        "public": 0,
        "internal": 1,
        "confidential": 2,
        "restricted": 3,
    }
    normalized = tuple(value for value in values if value)
    return max(normalized, key=lambda value: order.get(value, 1))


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
    "DerivedIndexState",
    "DerivedIndexStatus",
    "DeletionMode",
    "DistributedObjectStoragePort",
    "GarbageCollectionResult",
    "GraphStorePort",
    "HybridSearchPort",
    "ObjectReference",
    "ProjectSemanticEntity",
    "ProjectSemanticRelation",
    "RebuildCostClass",
    "SemanticEntityType",
    "SemanticRelationType",
    "StateAccessPolicy",
    "StateConsistencyClass",
    "StateConsistencyRequirement",
    "StateObjectDeletionPlan",
    "StateObjectKind",
    "StateObjectManifest",
    "StateObjectStatus",
    "StatePointer",
    "StateScope",
    "StorageCapabilities",
    "TransactionalStateStoragePort",
    "VectorIndexPort",
    "resource_ref_to_manifest",
    "default_state_consistency_requirements",
]
