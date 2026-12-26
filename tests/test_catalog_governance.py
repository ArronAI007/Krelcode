"""Unified catalog registration, visibility, usage and lineage tests."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

from krelcode.contracts.catalog import (
    CatalogInvalidationStatus,
    CatalogLineageAction,
    CatalogLineageEvent,
    CatalogQuery,
    MetadataVisibility,
    PolicyRef,
)
from krelcode.contracts.json import JsonObject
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
from krelcode.contracts.tool import ToolContext
from krelcode.state.session.memory import MemoryStore
from krelcode.scheduling.runtime.environment.shared_cache import LocalWorkspaceSharedCache
from krelcode.state.storage.artifact_store import LocalArtifactStore
from krelcode.state.storage.evidence_store import LocalEvidenceStore
from krelcode.state.storage.runtime_catalog import register_workspace
from krelcode.state.storage.state_objects import LocalStateObjectCatalog
from krelcode.state.storage.catalog_lifecycle import LocalCatalogLifecyclePlanner
from krelcode.execution.tools.catalog_tool import AssetCatalogTool


def _catalog(path: Path) -> LocalStateObjectCatalog:
    catalog = LocalStateObjectCatalog(path)
    for backend in (
        "artifact_store",
        "workspace_store",
        "memory_store",
        "shared_cache",
    ):
        catalog.register_capabilities(StorageCapabilities(
            backend=backend,
            transactional=backend == "memory_store",
            append_only=backend == "memory_store",
            object_versioning=True,
            full_text_search=backend in {"memory_store", "shared_cache"},
            snapshot=backend != "artifact_store",
            atomic_delete=backend in {"artifact_store", "shared_cache"},
        ))
    return catalog


def test_catalog_query_filters_private_metadata_and_records_usage(
    tmp_path: Path,
) -> None:
    catalog = _catalog(tmp_path / "catalog.json")
    private = StateObjectManifest(
        object_id="artifact:private",
        object_kind=StateObjectKind.ARTIFACT,
        scope=StateScope.PROJECT,
        tenant_id="tenant-a",
        principal_id="alice",
        project_id="project-a",
        workspace_id="workspace-a",
        owner="alice",
        source="artifact://private",
        digest="a" * 64,
        status=StateObjectStatus.ACTIVE,
        sensitivity="confidential",
        consistency_class=StateConsistencyClass.OBJECT_VERSIONED,
        physical_backend="artifact_store",
        access_policy=StateAccessPolicy(
            allowed_principal_ids=("alice",),
            sensitivity="confidential",
        ),
        policy_ref=PolicyRef(
            policy_id="private-artifact",
            visibility=MetadataVisibility.PRIVATE,
            sensitivity="confidential",
        ),
        metadata={"tags": ["architecture"]},
    )
    catalog.put(private)

    hidden = catalog.query(CatalogQuery(
        tenant_id="tenant-a",
        project_id="project-a",
        workspace_id="workspace-a",
        principal_id="bob",
    ))
    visible = catalog.query(CatalogQuery(
        tenant_id="tenant-a",
        project_id="project-a",
        workspace_id="workspace-a",
        principal_id="alice",
        tags=("architecture",),
    ))
    assert hidden == ()
    assert visible == (private,)

    used = catalog.record_access(
        private.object_id,
        principal_id="alice",
        workspace_id="workspace-a",
        task_id="task-1",
        execution_id="execution-1",
    )
    assert used.access_count == 1
    assert used.last_used_at > 0
    trace = catalog.trace(private.object_id, usage_only=True)
    assert trace
    last = cast(CatalogLineageEvent, trace[-1])
    assert CatalogLineageAction(last.action).value == "used_by"
    assert cast(CatalogLineageEvent, trace[-1]).related_ids == ("task-1",)
    assert catalog.used_by(private.object_id) == trace[-1:]


def test_derivation_staleness_and_legal_hold_remain_auditable(
    tmp_path: Path,
) -> None:
    catalog = _catalog(tmp_path / "catalog.json")
    parent = StateObjectManifest(
        object_id="parent",
        object_kind=StateObjectKind.ARTIFACT,
        scope=StateScope.PROJECT,
        project_id="p",
        physical_backend="artifact_store",
        consistency_class=StateConsistencyClass.OBJECT_VERSIONED,
    )
    child = StateObjectManifest(
        object_id="child",
        object_kind=StateObjectKind.ARTIFACT,
        scope=StateScope.PROJECT,
        project_id="p",
        physical_backend="artifact_store",
        consistency_class=StateConsistencyClass.OBJECT_VERSIONED,
        status=StateObjectStatus.LEGAL_HOLD,
    )
    catalog.put(parent)
    catalog.put(child)
    catalog.add_derivation(parent.object_id, child.object_id)
    report = catalog.propagate_staleness(parent.object_id)
    stale = report.affected_object_ids

    assert stale == (parent.object_id, child.object_id)
    assert report.status is CatalogInvalidationStatus.COMPLETED
    assert report.invalidated_object_ids == stale
    assert catalog.invalidation_report(report.report_id) == report
    assert not catalog.incomplete_invalidations()
    child_manifest = catalog.get(child.object_id)
    assert child_manifest is not None
    assert child_manifest.status is StateObjectStatus.STALE
    assert child_manifest.stale_source == (parent.object_id,)
    trace = catalog.trace(child.object_id)
    events = tuple(cast(CatalogLineageEvent, item) for item in trace)
    assert any(
        CatalogLineageAction(item.action) is CatalogLineageAction.DERIVED_FROM
        for item in events
    )
    assert any(
        CatalogLineageAction(item.action) is CatalogLineageAction.INVALIDATED
        for item in events
    )
    assert catalog.derived_from(child.object_id)


def test_incomplete_invalidation_and_multi_policy_metadata_are_auditable(
    tmp_path: Path,
) -> None:
    catalog = _catalog(tmp_path / "catalog.json")
    primary = PolicyRef(
        policy_id="visibility",
        visibility=MetadataVisibility.PUBLIC,
    )
    private = PolicyRef(
        policy_id="project-private",
        sensitivity="restricted",
        visibility=MetadataVisibility.PRIVATE,
    )
    parent = StateObjectManifest(
        object_id="parent",
        object_kind=StateObjectKind.ARTIFACT,
        scope=StateScope.PROJECT,
        principal_id="alice",
        project_id="project-a",
        workspace_id="workspace-a",
        owner="alice",
        physical_backend="artifact_store",
        source_system="test-runtime",
        size_bytes=4_096,
        rebuildable=True,
        rebuild_cost_class=RebuildCostClass.CHEAP,
        retention_rule_id="test-retention",
        policy_ref=primary,
        policy_refs=(primary, private),
        derived_objects=("missing-child",),
    )
    catalog.put(parent)

    assert parent.source_system == "test-runtime"
    assert len(parent.policy_refs) == 2
    assert parent.sensitivity == "restricted"
    assert parent.metadata_visibility is MetadataVisibility.PRIVATE
    assert catalog.query(CatalogQuery(
        project_id="project-a",
        workspace_id="workspace-a",
        principal_id="alice",
        source_systems=("test-runtime",),
        policy_ids=("project-private",),
    )) == (parent,)
    assert catalog.query(CatalogQuery(
        project_id="project-a",
        workspace_id="workspace-a",
        principal_id="bob",
        policy_ids=("project-private",),
    )) == ()

    report = catalog.propagate_staleness(parent.object_id)

    assert report.status is CatalogInvalidationStatus.INCOMPLETE
    assert report.missing_object_ids == ("missing-child",)
    assert report.skip_reasons["missing-child"] == "missing-manifest"
    assert catalog.incomplete_invalidations() == (report,)
    reloaded = LocalStateObjectCatalog(catalog.path)
    assert reloaded.incomplete_invalidations() == (report,)
    reloaded_parent = reloaded.get(parent.object_id)
    assert reloaded_parent is not None
    assert reloaded_parent.source_system == "test-runtime"
    assert len(reloaded_parent.policy_refs) == 2
    assert reloaded_parent.size_bytes == 4_096
    assert reloaded_parent.rebuildable is True
    assert reloaded_parent.rebuild_cost_class is RebuildCostClass.CHEAP
    assert reloaded_parent.retention_rule_id == "test-retention"


def test_lineage_append_failure_is_left_as_incomplete_report(
    tmp_path: Path,
) -> None:
    catalog = _catalog(tmp_path / "catalog.json")
    parent = StateObjectManifest(
        object_id="parent",
        object_kind=StateObjectKind.ARTIFACT,
        scope=StateScope.PROJECT,
        project_id="project-a",
        physical_backend="artifact_store",
    )
    catalog.put(parent)

    class BrokenLineage:
        def append(self, *_args: object, **_kwargs: object) -> None:
            raise OSError("audit unavailable")

    catalog.lineage_store = BrokenLineage()
    failed = catalog.propagate_staleness(parent.object_id)

    assert failed.status is CatalogInvalidationStatus.INCOMPLETE
    assert failed.failed_object_ids == (parent.object_id,)
    assert failed.skip_reasons[parent.object_id] == "lineage-append-failed"
    assert catalog.incomplete_invalidations() == (failed,)


def test_artifact_and_memory_writes_register_automatically(
    tmp_path: Path,
) -> None:
    catalog = _catalog(tmp_path / "catalog.json")
    artifacts = LocalArtifactStore(
        tmp_path / "artifacts",
        state_object_catalog=catalog,
    )
    ref = artifacts.put(
        b"artifact data",
        project_id="project-a",
        metadata={"workspace_id": "workspace-a"},
    )
    artifact_manifest = catalog.get(ref.artifact_id)
    assert artifact_manifest is not None
    assert artifact_manifest.size_bytes == len(b"artifact data")
    assert artifact_manifest.rebuildable is False
    assert artifact_manifest.retention_rule_id.startswith("artifact:")

    store = MemoryStore(tmp_path, user_path=tmp_path / "memory.jsonl")
    store.state_object_catalog = catalog
    memory = store.add(
        "Use pytest.",
        scope="project",
        memory_type="project",
        why="verification",
        how_to_apply="run tests",
    )
    manifest = catalog.get(memory.id)
    assert manifest is not None
    assert manifest.project_id == str(tmp_path)
    assert manifest.policy_ref is not None
    hidden_from_subagent = store.add(
        "Use pytest with private credentials.",
        scope="project",
        memory_type="project",
        why="verification",
        how_to_apply="run tests",
    )
    hits = store.search(
        "pytest",
        workspace_id="workspace-a",
        allowed_entry_ids=(memory.id,),
    )
    assert hits == (memory,)
    used = catalog.get(memory.id)
    assert used is not None
    assert used.access_count == 1
    assert used.last_used_at > 0
    hidden = catalog.get(hidden_from_subagent.id)
    assert hidden is not None
    assert hidden.access_count == 0


def test_catalog_preserves_policy_identity_and_usage_on_rewrite(
    tmp_path: Path,
) -> None:
    catalog = _catalog(tmp_path / "catalog.json")
    manifest = StateObjectManifest(
        object_id="artifact:policy",
        object_kind=StateObjectKind.ARTIFACT,
        scope=StateScope.PROJECT,
        tenant_id="tenant-a",
        project_id="project-a",
        workspace_id="workspace-a",
        physical_backend="artifact_store",
        sensitivity="confidential",
    )
    assert manifest.policy_ref is not None
    assert manifest.policy_ref.sensitivity == "confidential"
    assert manifest.metadata_visibility is MetadataVisibility.PROJECT
    catalog.put(manifest)
    used = catalog.record_access(
        manifest.object_id,
        principal_id="alice",
        workspace_id="workspace-a",
    )
    assert used.access_count == 1

    catalog.put(replace(manifest, version="2"))
    rewritten = catalog.get(manifest.object_id)
    assert rewritten is not None
    assert rewritten.version == "2"
    assert rewritten.access_count == used.access_count
    assert rewritten.last_used_at == used.last_used_at
    assert catalog.query(CatalogQuery(
        object_ids=(manifest.object_id,),
        project_id="project-a",
        workspace_id="workspace-a",
        principal_id="alice",
    )) == (rewritten,)


def test_cache_and_evidence_entries_share_catalog_usage_lineage(
    tmp_path: Path,
) -> None:
    catalog = _catalog(tmp_path / "catalog.json")
    cache = LocalWorkspaceSharedCache(
        tmp_path / "cache",
        state_object_catalog=catalog,
    )
    entry = cache.put(
        tool="pytest",
        version="1",
        platform="darwin",
        architecture="arm64",
        data=b"cache-body",
        tenant_id="tenant-a",
        project_id="project-a",
        metadata={
            "workspace_id": "workspace-a",
            "principal_id": "alice",
        },
    )
    assert cache.get(entry.cache_key) is not None
    cache_manifest = catalog.get(entry.cache_key)
    assert cache_manifest is not None
    assert cache_manifest.access_count == 1
    assert cache_manifest.last_used_at > 0
    assert catalog.trace(entry.cache_key, usage_only=True)

    evidence = LocalEvidenceStore(
        tmp_path / "evidence",
        state_object_catalog=catalog,
    )
    ref = evidence.put(
        b"evidence-body",
        name="test.txt",
        evidence_type="test",
        project_id="project-a",
        metadata={"workspace_id": "workspace-a"},
    )
    evidence_manifest = catalog.get(ref.artifact_id)
    assert evidence_manifest is not None
    assert evidence_manifest.object_kind is StateObjectKind.EVIDENCE
    assert evidence.get(ref.artifact_id) == b"evidence-body"
    used_evidence = catalog.get(ref.artifact_id)
    assert used_evidence is not None
    assert used_evidence.access_count == 1


def test_catalog_tool_returns_metadata_not_content_and_traces_usage(
    tmp_path: Path,
) -> None:
    catalog = _catalog(tmp_path / "catalog.json")
    workspace = register_workspace(
        catalog,
        workspace_root=tmp_path,
        tenant_id="tenant-a",
        project_id=str(tmp_path),
        principal_id="alice",
    )
    catalog.record_access(
        workspace.object_id,
        principal_id="alice",
        workspace_id=workspace.workspace_id,
    )
    tool = AssetCatalogTool(
        catalog,
        lifecycle_planner=LocalCatalogLifecyclePlanner(catalog),
    )

    listed = asyncio.run(tool.execute(
        {"kinds": ["workspace"]},
        ToolContext(
            workspace_root=tmp_path,
            principal=SimpleNamespace(subject="alice"),
        ),
    ))

    assert listed.is_error is False
    objects = listed.data["objects"]
    assert isinstance(objects, list) and objects
    first = cast(JsonObject, objects[0])
    assert "content" not in first
    assert first["access_count"] == 1
    assert first["source_system"] == "workspace-runtime"
    assert isinstance(first["policy_refs"], list) and first["policy_refs"]
    assert first["size_bytes"] == 0
    assert first["rebuildable"] is False
    assert first["retention_rule_id"] == "workspace:project"

    traced = asyncio.run(tool.execute(
        {
            "action": "trace",
            "object_id": workspace.object_id,
            "usage_only": True,
        },
        ToolContext(
            workspace_root=tmp_path,
            principal=SimpleNamespace(subject="alice"),
        ),
    ))
    assert traced.is_error is False
    events = traced.data["events"]
    assert isinstance(events, list) and events

    lifecycle = asyncio.run(tool.execute(
        {"action": "lifecycle_plan"},
        ToolContext(
            workspace_root=tmp_path,
            principal=SimpleNamespace(subject="alice"),
        ),
    ))
    assert lifecycle.is_error is False
    assert lifecycle.data["dry_run"] is True
    assert lifecycle.data["total_objects"] >= 1

    catalog.put(replace(
        workspace,
        derived_objects=("missing-workspace-child",),
    ))
    report = catalog.propagate_staleness(workspace.object_id)
    invalidation = asyncio.run(tool.execute(
        {"action": "invalidations"},
        ToolContext(
            workspace_root=tmp_path,
            principal=SimpleNamespace(subject="alice"),
        ),
    ))
    assert invalidation.is_error is False
    reports = invalidation.data["reports"]
    assert isinstance(reports, list) and reports
    first_report = cast(JsonObject, reports[0])
    assert first_report["report_id"] == report.report_id
    assert first_report["status"] == "incomplete"
