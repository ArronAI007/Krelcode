"""Cross-tenant storage boundaries and explicit enterprise scope."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.contracts.catalog import MetadataVisibility, PolicyRef
from krelcode.contracts.knowledge import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeFreshness,
    KnowledgeScope,
)
from krelcode.contracts.knowledge_query import KnowledgeAccessScope
from krelcode.contracts.state_objects import (
    StateAccessPolicy,
    StateConsistencyClass,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StateScope,
    StorageCapabilities,
)
from krelcode.contracts.storage_scope import (
    StorageAccessScope,
    StorageScopeError,
    require_enterprise_access_scope,
)
from krelcode.contracts.workspace_layers import WorkspaceLayerRef, WorkspaceLayerType
from krelcode.contracts.workspace_storage import WorkspaceView
from krelcode.enterprise.audit import ComplianceAuditor
from krelcode.knowledge.index_state import KnowledgeCandidate
from krelcode.knowledge.semantic_search import semantic_scores
from krelcode.runtime.environment.shared_cache import LocalWorkspaceSharedCache
from krelcode.runtime.environment.workspace_storage import (
    LocalWorkspaceMaterializer,
    WorkspaceMaterializationError,
)
from krelcode.session.memory import MemoryStore
from krelcode.storage.artifact_store import ArtifactNotFound, LocalArtifactStore
from krelcode.storage.state_objects import LocalStateObjectCatalog


def _scope(
    tenant_id: str,
    principal_id: str,
    *,
    project_id: str = "project-a",
    workspace_id: str = "workspace-a",
) -> StorageAccessScope:
    return StorageAccessScope(
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
        workspace_id=workspace_id,
        strict=True,
    )


def test_scoped_artifact_reads_and_mutations_hide_cross_tenant_content(
    tmp_path: Path,
) -> None:
    store = LocalArtifactStore(tmp_path / "artifacts")
    ref = store.put(
        b"tenant-a-only",
        tenant_id="tenant-a",
        principal_id="alice",
        project_id="project-a",
        task_id="task-a",
        metadata={"workspace_id": "workspace-a"},
    )

    assert store.get(ref.artifact_id, scope=_scope("tenant-a", "alice")) == (
        b"tenant-a-only")
    accesses: list[str] = []

    class _Catalog:
        def record_access(self, artifact_id: str, **_kwargs: object) -> None:
            accesses.append(artifact_id)

    store.state_object_catalog = _Catalog()
    store.require_scope = True
    assert store.get(
        ref.artifact_id,
        scope=_scope("tenant-a", "alice"),
    ) == b"tenant-a-only"
    assert accesses == [ref.artifact_id]
    with pytest.raises(StorageScopeError):
        store.get(ref.artifact_id)
    cross_tenant = _scope(
        "tenant-b", "bob",
        project_id="project-b",
        workspace_id="workspace-b",
    )
    for operation in (
        lambda: store.get(ref.artifact_id, scope=cross_tenant),
        lambda: store.stat(ref.artifact_id, scope=cross_tenant),
        lambda: store.lineage(ref.artifact_id, scope=cross_tenant),
        lambda: store.transition(
            ref.artifact_id, "validating", scope=cross_tenant),
        lambda: store.delete(ref.artifact_id, scope=cross_tenant),
    ):
        with pytest.raises(ArtifactNotFound):
            operation()

    with pytest.raises(StorageScopeError):
        store.get(ref.artifact_id, scope=StorageAccessScope(strict=True))


def test_scoped_catalog_exact_id_hides_cross_tenant_metadata(
    tmp_path: Path,
) -> None:
    catalog = LocalStateObjectCatalog(tmp_path / "catalog.json")
    catalog.register_capabilities(StorageCapabilities(
        backend="artifact_store",
        object_versioning=True,
        atomic_delete=True,
    ))
    manifest = StateObjectManifest(
        object_id="artifact:tenant-a",
        object_kind=StateObjectKind.ARTIFACT,
        scope=StateScope.PROJECT,
        tenant_id="tenant-a",
        principal_id="alice",
        project_id="project-a",
        workspace_id="workspace-a",
        owner="alice",
        source="artifact://tenant-a",
        digest="a" * 64,
        status=StateObjectStatus.ACTIVE,
        consistency_class=StateConsistencyClass.OBJECT_VERSIONED,
        physical_backend="artifact_store",
        access_policy=StateAccessPolicy(
            allowed_principal_ids=("alice",),
        ),
        policy_ref=PolicyRef(
            policy_id="private",
            visibility=MetadataVisibility.PRIVATE,
        ),
    )
    catalog.put(manifest)

    assert catalog.get(
        manifest.object_id,
        scope=_scope("tenant-a", "alice"),
    ) == manifest
    catalog.require_scope = True
    with pytest.raises(StorageScopeError):
        catalog.get(manifest.object_id)
    assert catalog.get(
        manifest.object_id,
        scope=_scope(
            "tenant-b", "bob",
            project_id="project-b",
            workspace_id="workspace-b",
        ),
    ) is None

    with pytest.raises(StorageScopeError):
        catalog.get(
            manifest.object_id,
            scope=StorageAccessScope(strict=True),
        )


def test_memory_search_pushes_identity_to_metadata_index(
    tmp_path: Path,
) -> None:
    store = MemoryStore(
        tmp_path,
        path=tmp_path / ".krelcode" / "memory" / "entries.jsonl",
        user_path=tmp_path / "home" / ".krelcode" / "memory" / "entries.jsonl",
    )
    calls: list[dict[str, object]] = []

    class _CaptureIndex:
        def list(self, **kwargs: object) -> tuple[object, ...]:
            calls.append(dict(kwargs))
            return ()

    store.metadata_index = _CaptureIndex()  # type: ignore[assignment]
    store.search_explained(
        "release",
        scopes=("project",),
        principal_id="alice",
        tenant_id="tenant-a",
        organization_id="org-a",
        project_id="project-a",
        session_id="session-a",
    )

    assert calls
    assert calls[0]["tenant_id"] == "tenant-a"
    assert calls[0]["principal_id"] == "alice"
    assert calls[0]["organization_id"] == "org-a"
    assert calls[0]["project_id"] == "project-a"
    assert calls[0]["session_id"] == "session-a"


def test_shared_cache_digest_and_workspace_recovery_reject_cross_tenant(
    tmp_path: Path,
) -> None:
    cache = LocalWorkspaceSharedCache(tmp_path / "cache")
    entry = cache.put(
        tool="workspace-object",
        version="1",
        platform="test",
        architecture="arm64",
        data=b"tenant-a-layer",
        tenant_id="tenant-a",
        project_id="project-a",
    )
    scope_a = StorageAccessScope(
        tenant_id="tenant-a",
        project_id="project-a",
        strict=True,
        required_fields=("tenant_id", "project_id"),
    )
    scope_b = StorageAccessScope(
        tenant_id="tenant-b",
        project_id="project-b",
        strict=True,
        required_fields=("tenant_id", "project_id"),
    )
    assert cache.get_by_digest(entry.digest, scope=scope_a) is not None
    assert cache.get_by_digest(entry.digest, scope=scope_b) is None
    cache.require_scope = True
    with pytest.raises(StorageScopeError):
        cache.get_by_digest(entry.digest)

    materializer = LocalWorkspaceMaterializer(shared_cache=cache)
    view = WorkspaceView(
        workspace_id="workspace-b",
        generation=1,
        root_uri="workspace://workspace-b",
        writable_layer=WorkspaceLayerRef(
            layer_id="shared",
            layer_type=WorkspaceLayerType.SHARED,
            backend="shared_filesystem",
            uri="shared-fs://layer.bin",
            digest=entry.digest,
            metadata={"filename": "layer.bin"},
        ),
        metadata={
            "tenant_id": "tenant-b",
            "project_id": "project-b",
            "strict_storage_scope": True,
        },
    )
    with pytest.raises(WorkspaceMaterializationError):
        asyncio.run(materializer.materialize(
            view, str(tmp_path / "materialized-b")))


def test_audit_query_filters_tenant_and_requires_scope(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    first = ComplianceAuditor(
        path,
        organization="org-a",
        tenant_id="tenant-a",
        principal="alice",
        required=True,
    )
    first.initialize()
    first.record("one", {})
    second = ComplianceAuditor(
        path,
        organization="org-b",
        tenant_id="tenant-b",
        principal="bob",
        required=True,
    )
    second.initialize()
    second.record("two", {})

    records = second.query(
        scope=StorageAccessScope(
            tenant_id="tenant-a",
            principal_id="alice",
            strict=True,
            required_fields=("tenant_id", "principal_id"),
        ),
    )
    assert [record["tenant_id"] for record in records] == ["tenant-a"]
    assert all(record["principal"] == "alice" for record in records)
    with pytest.raises(StorageScopeError):
        second.query()


def test_enterprise_scope_rejects_local_defaults() -> None:
    with pytest.raises(StorageScopeError, match="tenant_id"):
        require_enterprise_access_scope(
            tenant_id="",
            principal_id="alice",
            workspace_id="workspace-a",
        )
    with pytest.raises(StorageScopeError, match="principal_id"):
        require_enterprise_access_scope(
            tenant_id="tenant-a",
            principal_id="",
            workspace_id="workspace-a",
        )
    with pytest.raises(StorageScopeError, match="workspace_id"):
        require_enterprise_access_scope(
            tenant_id="tenant-a",
            principal_id="alice",
            workspace_id="",
        )
    scope = require_enterprise_access_scope(
        tenant_id="tenant-a",
        principal_id="alice",
        workspace_id="workspace-a",
    )
    assert scope.strict is True


def test_knowledge_semantic_boundary_filters_before_embedding() -> None:
    document = KnowledgeDocument(
        document_id="doc-tenant-a",
        source_id="runbook",
        scope=KnowledgeScope.PROJECT,
        title="Tenant A runbook",
        uri="runbook.md",
        content="rollback instructions",
        metadata={
            "tenant_id": "tenant-a",
            "project_id": "project-a",
        },
    )
    chunk = KnowledgeChunk(
        chunk_id="chunk-tenant-a",
        document_id=document.document_id,
        content=document.content,
    )
    candidate = KnowledgeCandidate(
        document=document,
        chunk=chunk,
        freshness=KnowledgeFreshness.FRESH,
        access_reason="fixture",
        lexical_score=1.0,
        matched_terms=("rollback",),
        instruction_risk=False,
        query_trace="",
    )

    class _Embedding:
        model_version = "test"

        def __init__(self) -> None:
            self.calls = 0

        def embed_texts(
            self, texts: tuple[str, ...],
        ) -> tuple[tuple[float, ...], ...]:
            self.calls += 1
            return tuple((1.0, 0.0) for _text in texts)

    embedding = _Embedding()
    scores, issue = semantic_scores(
        model=embedding,
        query="rollback",
        candidates=(candidate,),
        vectors_by_chunk_id={chunk.chunk_id: (1.0, 0.0)},
        access_scope=KnowledgeAccessScope(
            principal_id="bob",
            tenant_id="tenant-b",
            project_id="project-b",
        ),
    )

    assert scores == {}
    assert issue == ""
    assert embedding.calls == 0
