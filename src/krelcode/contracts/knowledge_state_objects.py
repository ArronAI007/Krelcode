"""Derivations from knowledge shapes to storage state objects.

Split out of ``contracts.knowledge``: functions that *produce* state-object shapes
live away from the DTOs they build."""

from __future__ import annotations

from .architecture import ResourceKind, ResourceRef
from .catalog import MetadataVisibility, PolicyRef
from krelcode.contracts.state_objects import (
    RebuildCostClass,
    StateAccessPolicy,
    StateConsistencyClass,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StateScope,
    StorageCapabilities,
)

from krelcode.contracts.knowledge import KnowledgeChunk, KnowledgeDocument, KnowledgeScope

__all__ = [
    "_knowledge_state_scope",
    "knowledge_chunk_state_object",
    "knowledge_document_state_object",
    "knowledge_index_storage_capabilities",
    "knowledge_storage_capabilities",
]


def knowledge_document_state_object(
    document: KnowledgeDocument,
) -> StateObjectManifest:
    asset = document.asset
    return StateObjectManifest(
        object_id=document.document_id,
        object_kind=StateObjectKind.KNOWLEDGE_DOCUMENT,
        scope=_knowledge_state_scope(document.scope),
        tenant_id=str(asset.tenant_id if asset is not None else ""),
        principal_id=str(asset.user_id if asset is not None else ""),
        project_id=str(asset.project_id if asset is not None else ""),
        workspace_id=str(asset.project_id if asset is not None else ""),
        session_id=str(asset.session_id if asset is not None else ""),
        owner=document.owner,
        source=document.uri,
        source_system="knowledge-runtime",
        version=document.version.version,
        digest=document.digest,
        size_bytes=len(document.content.encode("utf-8")),
        rebuildable=False,
        rebuild_cost_class=RebuildCostClass.NONE,
        retention_rule_id=(
            "knowledge-document:"
            f"{asset.retention if asset is not None else document.metadata.get('retention', 'project')}"
        ),
        status=StateObjectStatus.ACTIVE,
        retention=str(
            asset.retention if asset is not None else document.metadata.get(
                "retention", "")),
        consistency_class=StateConsistencyClass.EVENTUAL_SEARCH,
        physical_backend="knowledge_store",
        access_policy=StateAccessPolicy(
            allowed_principal_ids=document.access.allowed_principals,
            sensitivity=str(
                document.metadata.get("sensitivity") or "internal"),
        ),
        policy_ref=PolicyRef(
            policy_id="knowledge-document-default",
            version=document.access.policy_version or "1",
            sensitivity=str(
                document.metadata.get("sensitivity") or "internal"),
            visibility=(
                MetadataVisibility.PROJECT
                if KnowledgeScope(document.scope) is not KnowledgeScope.USER
                else MetadataVisibility.PRIVATE
            ),
            retention=(
                asset.retention if asset is not None else "project"),
        ),
        resource_ref=ResourceRef(
            ref_id="",
            kind=ResourceKind.KNOWLEDGE,
            stable_id=document.document_id,
            version=document.version.version,
            digest=document.digest,
            uri=document.uri,
            tenant_id=str(asset.tenant_id if asset is not None else ""),
            owner_principal_id=str(
                asset.user_id if asset is not None else ""),
            storage_backend="knowledge_store",
            content_type=document.media_type,
        ),
        metadata={"source_id": document.source_id},
    )

def knowledge_chunk_state_object(
    chunk: KnowledgeChunk,
    document: KnowledgeDocument,
) -> StateObjectManifest:
    document_manifest = knowledge_document_state_object(document)
    return StateObjectManifest(
        object_id=chunk.chunk_id,
        object_kind=StateObjectKind.KNOWLEDGE_CHUNK,
        scope=document_manifest.scope,
        tenant_id=document_manifest.tenant_id,
        principal_id=document_manifest.principal_id,
        project_id=document_manifest.project_id,
        workspace_id=document_manifest.workspace_id,
        session_id=document_manifest.session_id,
        owner=document_manifest.owner,
        source=document.uri,
        source_system="knowledge-runtime",
        version=str(chunk.ordinal),
        digest=chunk.digest,
        size_bytes=len(chunk.content.encode("utf-8")),
        rebuildable=True,
        rebuild_cost_class=RebuildCostClass.CHEAP,
        retention_rule_id=(
            f"knowledge-chunk:{document.access.policy_version or '1'}"
        ),
        status=StateObjectStatus.ACTIVE,
        retention=document_manifest.retention,
        consistency_class=StateConsistencyClass.EVENTUAL_SEARCH,
        physical_backend="knowledge_index",
        access_policy=document_manifest.access_policy,
        policy_ref=document_manifest.policy_ref,
        resource_ref=ResourceRef(
            ref_id="",
            kind=ResourceKind.KNOWLEDGE,
            stable_id=chunk.chunk_id,
            version=str(chunk.ordinal),
            digest=chunk.digest,
            uri=f"knowledge:{document.document_id}#chunk-{chunk.ordinal}",
            storage_backend="knowledge_index",
        ),
        derived_from=(document.document_id,),
        metadata={
            **dict(chunk.metadata),
            "code_entities": [
                item.to_dict() for item in chunk.anchors
            ],
        },
    )

def knowledge_storage_capabilities() -> StorageCapabilities:
    return StorageCapabilities(
        backend="knowledge_store",
        append_only=False,
        object_versioning=True,
        full_text_search=True,
        vector_search=False,
        graph_relations=False,
        snapshot=True,
        atomic_delete=True,
        consistency_model="eventual_search",
    )

def knowledge_index_storage_capabilities() -> StorageCapabilities:
    return StorageCapabilities(
        backend="knowledge_index",
        append_only=False,
        object_versioning=True,
        full_text_search=True,
        vector_search=True,
        graph_relations=False,
        snapshot=True,
        atomic_delete=True,
        consistency_model="eventual_search",
    )

def _knowledge_state_scope(scope: KnowledgeScope | str) -> StateScope:
    return {
        KnowledgeScope.SESSION: StateScope.SESSION,
        KnowledgeScope.USER: StateScope.USER,
        KnowledgeScope.PROJECT: StateScope.PROJECT,
        KnowledgeScope.ORGANIZATION: StateScope.ORGANIZATION,
    }.get(KnowledgeScope(scope), StateScope.TENANT)
