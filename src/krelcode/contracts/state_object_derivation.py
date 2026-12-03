"""Derivations over state-object contracts.

Split out of ``contracts.state_objects``: these are functions that *produce* shapes
(default consistency requirements, resource → manifest) rather than shapes, so they
belong away from the DTOs they build."""

from __future__ import annotations

from .architecture import ResourceRef
from types import MappingProxyType
from typing import Mapping

from krelcode.contracts.state_objects import (
    StateConsistencyClass,
    StateConsistencyRequirement,
    StateObjectKind,
    StateObjectManifest,
    StateScope,
)

__all__ = [
    "_resource_scope",
    "default_state_consistency_requirements",
    "resource_ref_to_manifest",
]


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
