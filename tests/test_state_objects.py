"""Unified state manifests, consistency and project semantic graph tests."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.contracts.asset import AssetEnvelope, AssetScope
from krelcode.contracts.knowledge import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeScope,
    KnowledgeVersion,
)
from krelcode.contracts.knowledge_state_objects import (
    knowledge_chunk_state_object,
    knowledge_document_state_object,
)
from krelcode.contracts.state_objects import (
    CrossStoreCommitPlan,
    DeletionMode,
    SemanticEntityType,
    SemanticRelationType,
    StateConsistencyClass,
    StateObjectKind,
    StateObjectManifest,
    StatePointer,
    StateScope,
    StorageCapabilities,
)
from krelcode.contracts.state_pointers import DerivedIndexStatus, ObjectReference
from krelcode.contracts.state_semantics import ProjectSemanticEntity, ProjectSemanticRelation
from krelcode.state.knowledge.adapters import LocalDeterministicVectorIndex, LocalHybridSearchAdapter
from krelcode.scheduling.runtime.state_consistency import LocalCrossStoreCommitCoordinator
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.state.session.memory_models import MemoryEntry, MemoryKind, MemoryScope, memory_entry_state_object
from krelcode.state.storage.project_semantics import LocalProjectSemanticGraph
from krelcode.state.storage.state_objects import LocalStateObjectCatalog
from krelcode.state.storage.state_objects import StateObjectRequirementError
from krelcode.state.storage.state_pointer_store import LocalStatePointerStore
from krelcode.state.storage.derived_index_store import LocalDerivedIndexStore
from krelcode.state.storage.object_references import LocalObjectReferenceRegistry


def _manifest(
    object_id: str,
    kind: StateObjectKind,
    *,
    derived_from: tuple[str, ...] = (),
) -> StateObjectManifest:
    consistency = (
        StateConsistencyClass.EVENTUAL_SEARCH
        if kind in {
            StateObjectKind.KNOWLEDGE_DOCUMENT,
            StateObjectKind.KNOWLEDGE_CHUNK,
            StateObjectKind.CONTEXT_SUMMARY,
        }
        else StateConsistencyClass.OBJECT_VERSIONED
    )
    return StateObjectManifest(
        object_id=object_id,
        object_kind=kind,
        scope=StateScope.TASK,
        task_id="task-1",
        source="test",
        version="1",
        digest=f"digest-{object_id}",
        consistency_class=consistency,
        physical_backend="test",
        derived_from=derived_from,
    )


def test_state_object_manifest_and_storage_capabilities(tmp_path: Path) -> None:
    manifest = _manifest("workspace-1", StateObjectKind.WORKSPACE)
    capability = StorageCapabilities(
        backend="workspace-store",
        object_versioning=True,
        snapshot=True,
        consistency_model="optimistic_generation",
    )

    assert manifest.manifest_digest
    assert manifest.to_dict()["scope"] == "task"
    assert capability.to_dict()["object_versioning"] is True


def test_state_object_catalog_marks_derived_objects_stale_and_deletes_tree(
    tmp_path: Path,
) -> None:
    catalog = LocalStateObjectCatalog(tmp_path / "objects.json")
    catalog.register_capabilities(StorageCapabilities(
        backend="test",
        transactional=True,
        append_only=True,
        object_versioning=True,
        full_text_search=True,
        vector_search=True,
        graph_relations=True,
        snapshot=True,
        atomic_delete=True,
        consistency_model="cas",
    ))
    catalog.put(_manifest("document", StateObjectKind.KNOWLEDGE_DOCUMENT))
    catalog.put(_manifest(
        "chunk", StateObjectKind.KNOWLEDGE_CHUNK,
        derived_from=("document",),
    ))
    catalog.put(_manifest(
        "summary", StateObjectKind.CONTEXT_SUMMARY,
        derived_from=("chunk",),
    ))
    catalog.add_derivation("document", "chunk")
    catalog.add_derivation("chunk", "summary")

    stale = catalog.mark_derived_stale("document")
    assert stale == ("document", "chunk", "summary")
    assert catalog.get("summary").status.value == "stale"  # type: ignore[union-attr]

    plan = catalog.delete(
        "document",
        mode=DeletionMode.QUARANTINE,
        reason="source revoked",
    )
    assert "chunk" in plan.affected_object_ids
    assert "summary" in plan.derived_indexes
    assert catalog.get("chunk").status.value == "quarantined"  # type: ignore[union-attr]


def test_state_object_catalog_rejects_missing_storage_capability(
    tmp_path: Path,
) -> None:
    catalog = LocalStateObjectCatalog(tmp_path / "objects.json")
    with pytest.raises(StateObjectRequirementError):
        catalog.put(_manifest("task", StateObjectKind.TASK_STATE))


def test_state_pointer_is_monotonic_and_persistent(tmp_path: Path) -> None:
    path = tmp_path / "pointers.json"
    store = LocalStatePointerStore(path)
    pointer = store.commit(StatePointer(
        pointer_id="",
        task_id="task-1",
        state_sequence=2,
        event_cursor=5,
        event_id="event-1",
        event_digest="digest-1",
        workspace_snapshot_id="snap-1",
    ))
    updated = store.update(
        "task-1",
        state_sequence=3,
        event_cursor=6,
        event_id="event-2",
        event_digest="digest-2",
        checkpoint_id="checkpoint-1",
    )
    assert updated.state_sequence == 3
    assert updated.event_cursor == 6
    with pytest.raises(Exception, match="不能回退"):
        store.update("task-1", state_sequence=1)
    reloaded = LocalStatePointerStore(path)
    assert reloaded.get("task-1") == updated


def test_task_runtime_commits_state_pointer_through_coordinator(
    tmp_path: Path,
) -> None:
    catalog = LocalStateObjectCatalog(tmp_path / "objects.json")
    catalog.register_capabilities(StorageCapabilities(
        backend="task_state_store",
        transactional=True,
        append_only=True,
        object_versioning=True,
        snapshot=True,
        consistency_model="cas",
    ))
    pointer_store = LocalStatePointerStore(tmp_path / "pointers.json")

    class Executor(RuntimeTaskExecutorPort):
        async def execute(self, task: RuntimeTask) -> str:
            return task.message

    async def scenario() -> str:
        runtime = LocalTaskRuntime(
            state_object_catalog=catalog,
            state_pointer_store=pointer_store,
            commit_coordinator=LocalCrossStoreCommitCoordinator(),
        )
        handle = runtime.submit(RuntimeTask(
            turn_id="state-pointer",
            message="state-pointer",
            application=ApplicationRequestFactory.from_input_source(
                "headless",
                goal="state-pointer",
            ),
        ), Executor())
        await handle.wait()
        pointer = pointer_store.get(handle.task_id)
        assert pointer is not None
        assert pointer.state_sequence > 1
        task_manifest = catalog.get(handle.task_id)
        execution_manifest = catalog.get(
            f"execution:{handle.task_id}:0")
        assert task_manifest is not None
        assert task_manifest.object_kind is StateObjectKind.TASK_STATE
        assert task_manifest.policy_ref is not None
        assert execution_manifest is not None
        assert execution_manifest.object_kind is StateObjectKind.EXECUTION
        assert execution_manifest.derived_from == (handle.task_id,)
        return handle.task_id

    asyncio.run(scenario())


def test_derived_index_rebuild_and_rollback(tmp_path: Path) -> None:
    catalog = LocalStateObjectCatalog(tmp_path / "objects.json")
    catalog.register_capabilities(StorageCapabilities(
        backend="index",
        object_versioning=True,
        full_text_search=True,
        snapshot=True,
        consistency_model="eventual",
    ))
    catalog.register_capabilities(StorageCapabilities(
        backend="derived_index",
        object_versioning=True,
        full_text_search=True,
        snapshot=True,
        atomic_delete=True,
        consistency_model="eventual",
    ))
    catalog.put(StateObjectManifest(
        object_id="index-1",
        object_kind=StateObjectKind.REPO_MAP_CACHE,
        scope=StateScope.PROJECT,
        project_id="project-1",
        source="test",
        consistency_class=StateConsistencyClass.EVENTUAL_SEARCH,
        physical_backend="index",
    ))
    store = LocalDerivedIndexStore(
        tmp_path / "indexes.json",
        state_object_catalog=catalog,
    )
    store.start_build(
        "repo-map",
        source_manifest_digest="source-1",
        builder_version="1",
    )
    first = store.complete_build("repo-map")
    assert first.status is DerivedIndexStatus.FRESH
    assert first.active_generation == 1
    assert catalog.get("repo-map") is not None

    store.start_build(
        "repo-map",
        source_manifest_digest="source-2",
        builder_version="1",
    )
    second = store.complete_build("repo-map")
    assert second.active_generation == 2
    assert second.previous_generation == 1

    rolled_back = store.rollback("repo-map")
    assert rolled_back.active_generation == 1
    assert rolled_back.previous_generation == 2
    reloaded = LocalDerivedIndexStore(
        tmp_path / "indexes.json",
        state_object_catalog=catalog,
    )
    assert reloaded.get("repo-map") == rolled_back


def test_object_reference_gc_protects_strong_references(
    tmp_path: Path,
) -> None:
    registry = LocalObjectReferenceRegistry(tmp_path / "references.json")
    registry.add(ObjectReference(
        reference_id="",
        source_object_id="task-1",
        target_object_id="artifact-1",
        reference_type="task_artifact",
        strong=True,
    ))
    result = registry.gc(
        ("artifact-1", "artifact-2"),
        collector=lambda object_id: object_id == "artifact-2",
    )

    assert result.protected_ids == ("artifact-1",)
    assert result.collected_ids == ("artifact-2",)
    reloaded = LocalObjectReferenceRegistry(
        tmp_path / "references.json")
    assert reloaded.strong_reference_count("artifact-1") == 1
    assert reloaded.strong_reference_count("artifact-2") == 0


def test_cross_store_commit_compensates_and_invalidates() -> None:
    coordinator = LocalCrossStoreCommitCoordinator()
    events: list[str] = []
    plan = CrossStoreCommitPlan(
        plan_id="",
        atomic_components=("task_state", "workspace"),
        eventual_components=("vector_index",),
        compensation_components=("task_state", "workspace"),
        derived_invalidation=("repo_map",),
    )

    result = coordinator.commit(
        plan,
        atomic_operations={
            "task_state": lambda: events.append("task_state"),
            "workspace": lambda: (_ for _ in ()).throw(
                RuntimeError("workspace write failed")),
        },
        compensations={
            "task_state": lambda: events.append("compensate_task_state"),
            "workspace": lambda: events.append("compensate_workspace"),
        },
        invalidate=lambda object_id: events.append(f"stale:{object_id}"),
    )

    assert not result.committed
    assert result.compensated_components == ("task_state",)
    assert "compensate_task_state" in events


def test_project_semantic_graph_neighbors_and_impact(tmp_path: Path) -> None:
    graph = LocalProjectSemanticGraph(tmp_path / "semantic.json")
    for entity in (
        ProjectSemanticEntity(
            entity_id="service",
            entity_type=SemanticEntityType.SERVICE,
            name="payment-service",
            project_id="project-1",
        ),
        ProjectSemanticEntity(
            entity_id="module",
            entity_type=SemanticEntityType.MODULE,
            name="payment",
            project_id="project-1",
        ),
        ProjectSemanticEntity(
            entity_id="test",
            entity_type=SemanticEntityType.TEST,
            name="payment-test",
            project_id="project-1",
        ),
    ):
        graph.upsert_entity(entity)
    graph.upsert_relation(ProjectSemanticRelation(
        relation_id="rel-1",
        relation_type=SemanticRelationType.AFFECTS,
        source_entity_id="service",
        target_entity_id="module",
    ))
    graph.upsert_relation(ProjectSemanticRelation(
        relation_id="rel-2",
        relation_type=SemanticRelationType.VERIFIES,
        source_entity_id="test",
        target_entity_id="module",
    ))

    assert [item.entity_id for item in graph.neighbors("service")] == [
        "module"
    ]
    assert [item.entity_id for item in graph.impact("module")] == ["service"]


def test_local_vector_and_hybrid_search_adapters() -> None:
    vector = LocalDeterministicVectorIndex()
    vector.upsert(
        "doc-1",
        "payment service timeout retry",
        {"project_id": "p1"},
    )
    vector.upsert(
        "doc-2",
        "unrelated documentation",
        {"project_id": "p1"},
    )
    hybrid = LocalHybridSearchAdapter(
        lexical_search=lambda query, filters, limit: ({
            "object_id": "doc-2",
            "text": "unrelated documentation",
        },),
        vector_index=vector,
    )

    hits = hybrid.search("payment timeout", limit=2)
    assert {item["object_id"] for item in hits} == {"doc-1", "doc-2"}
    assert vector.search("payment", filters={"project_id": "p2"}) == ()


def test_memory_and_knowledge_manifests_share_scope_metadata() -> None:
    memory = MemoryEntry(
        id="memory-1",
        text="Use pytest",
        created_at="2026-01-01T00:00:00+00:00",
        scope=MemoryScope.PROJECT,
        kind=MemoryKind.FACT,
        source="test",
        metadata={
            "tenant_id": "tenant-1",
            "project_id": "project-1",
        },
    )
    document = KnowledgeDocument(
        document_id="doc-1",
        source_id="source-1",
        scope=KnowledgeScope.PROJECT,
        title="Runbook",
        uri="file:///runbook.md",
        content="# Runbook",
        version=KnowledgeVersion(version="1"),
        metadata={
            "tenant_id": "tenant-1",
            "project_id": "project-1",
        },
    )
    chunk = KnowledgeChunk(
        chunk_id="chunk-1",
        document_id="doc-1",
        content="Runbook",
    )

    memory_manifest = memory_entry_state_object(memory)
    document_manifest = knowledge_document_state_object(document)
    chunk_manifest = knowledge_chunk_state_object(chunk, document)

    assert memory_manifest.scope is StateScope.PROJECT
    assert document_manifest.object_kind is StateObjectKind.KNOWLEDGE_DOCUMENT
    assert chunk_manifest.derived_from == ("doc-1",)
