"""Scaled storage scope, partitioning, lifecycle and cache tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from krelcode.contracts.architecture import ResourceKind, ResourceRef
from krelcode.contracts.durable_execution import StateTierPolicy
from krelcode.contracts.environment import EnvironmentSnapshotRef
from krelcode.contracts.storage_lifecycle import (
    StorageCostModel,
    StorageLifecycleAction,
    StorageLifecycleEventType,
    StorageLifecyclePolicy,
    StorageLifecycleRecord,
    StorageObjectKind,
    StorageRetentionClass,
    StorageScope,
    StorageTemperature,
)
from krelcode.scheduling.runtime.environment.shared_cache import LocalWorkspaceSharedCache, SharedWorkspaceCacheError
from krelcode.scheduling.runtime.execution.state_tiering import LocalStateTierManager
from krelcode.state.storage.artifact_store import LocalArtifactStore
from krelcode.state.storage.data_plane import LocalDataPlaneCatalog
from krelcode.state.storage.storage_lifecycle import LocalStorageLifecycleReaper, LocalStorageLifecycleRegistry
from krelcode.state.storage.storage_lifecycle_metrics_store import LocalStorageLifecycleMetricsStore
from krelcode.state.storage.project_workspace_store import LocalProjectWorkspaceStore
from krelcode.state.storage.workspace_retention import WorkspaceRetentionPolicy, WorkspaceRetentionReaper


def test_artifact_scope_and_partitioned_metadata_index(
    tmp_path: Path,
) -> None:
    metrics = LocalStorageLifecycleMetricsStore(tmp_path / "metrics.jsonl")
    lifecycle = LocalStorageLifecycleRegistry(
        tmp_path / "lifecycle.sqlite3")
    store = LocalArtifactStore(
        tmp_path / "artifacts",
        lifecycle_registry=lifecycle,
        lifecycle_metrics_store=metrics,
    )
    first = store.put(
        b"tenant-a",
        name="a.txt",
        tenant_id="tenant-a",
        principal_id="user-a",
        project_id="project-a",
        task_id="task-a",
        retention_class=StorageRetentionClass.PROJECT,
    )
    second = store.put(
        b"tenant-b",
        name="b.txt",
        tenant_id="tenant-b",
        principal_id="user-b",
        project_id="project-b",
        task_id="task-b",
    )
    assert first.tenant_id == "tenant-a"
    assert second.project_id == "project-b"
    assert [
        item.artifact_id for item in store.list(tenant_id="tenant-a")
    ] == [first.artifact_id]
    assert [
        item.artifact_id for item in store.list(project_id="project-b")
    ] == [second.artifact_id]
    assert (tmp_path / "artifacts" / "metadata-index.sqlite3").is_file()
    record = lifecycle.get(first.artifact_id)
    assert record is not None
    assert record.scope.tenant_id == "tenant-a"
    assert record.retention_class is StorageRetentionClass.PROJECT

    snapshot = EnvironmentSnapshotRef(
        snapshot_id="snap-scope",
        environment_id="env-1",
        contract_digest="contract",
        backend="local",
        tenant_id="tenant-a",
        principal_id="user-a",
        project_id="project-a",
        task_id="task-a",
        retention_class=StorageRetentionClass.PROJECT,
    )
    restored = EnvironmentSnapshotRef.from_mapping(snapshot.to_dict())
    assert restored.tenant_id == "tenant-a"
    assert restored.project_id == "project-a"
    assert restored.retention_class is StorageRetentionClass.PROJECT


def test_data_plane_uses_sqlite_scoped_index(tmp_path: Path) -> None:
    lifecycle = LocalStorageLifecycleRegistry(
        tmp_path / "lifecycle.sqlite3")
    catalog = LocalDataPlaneCatalog(
        tmp_path / "resources.json",
        lifecycle_registry=lifecycle,
    )
    one = catalog.put(ResourceRef(
        ref_id="",
        kind=ResourceKind.ARTIFACT,
        stable_id="artifact-a",
        tenant_id="tenant-a",
        owner_principal_id="user-a",
        task_id="task-a",
        retention="project",
        metadata={"project_id": "project-a"},
    ))
    catalog.put(ResourceRef(
        ref_id="",
        kind=ResourceKind.ARTIFACT,
        stable_id="artifact-b",
        tenant_id="tenant-b",
        owner_principal_id="user-b",
        task_id="task-b",
    ))
    assert (tmp_path / "resources.sqlite3").is_file()
    assert [
        item.ref_id for item in catalog.list_scoped(tenant_id="tenant-a")
    ] == [one.ref_id]
    assert [
        item.stable_id
        for item in catalog.list_scoped(project_id="project-a")
    ] == ["artifact-a"]
    assert catalog.stats()["total"] == 2
    assert lifecycle.get(one.ref_id) is not None


def test_unified_lifecycle_reaper_actions_and_metrics(
    tmp_path: Path,
) -> None:
    metrics = LocalStorageLifecycleMetricsStore(tmp_path / "metrics.jsonl")
    registry = LocalStorageLifecycleRegistry(
        tmp_path / "lifecycle.sqlite3")
    deleted: list[str] = []
    reaper = LocalStorageLifecycleReaper(
        registry,
        policy=StorageLifecyclePolicy(
            warm_after_seconds=0,
            cold_after_seconds=10,
            task_ttl_seconds=5,
        ),
        handlers={
            StorageObjectKind.ARTIFACT: lambda record, action: (
                deleted.append(record.object_id) or True
                if action is StorageLifecycleAction.DELETE else True
            ),
        },
        metrics_store=metrics,
        cost_model=StorageCostModel(),
    )
    for object_id, references in (("expired", 0), ("referenced", 1)):
        registry.put(StorageLifecycleRecord(
            object_id=object_id,
            object_kind=StorageObjectKind.ARTIFACT,
            scope=StorageScope(
                tenant_id="tenant-a",
                project_id="project-a",
                task_id="task-a",
            ),
            size_bytes=1024,
            created_at=10,
            updated_at=10,
            last_accessed_at=10,
            retention_class=StorageRetentionClass.TASK,
            terminal=True,
            reference_count=references,
        ))
    dry_run = reaper.reap(now=100, dry_run=True)
    assert dry_run.deleted == ("expired",)
    assert dry_run.quarantined == ("referenced",)
    assert not deleted
    result = reaper.reap(now=100)
    assert result.deleted == ("expired",)
    assert result.quarantined == ("referenced",)
    assert deleted == ["expired"]
    summary = metrics.summary(tenant_id="tenant-a")
    assert summary.event_counts[
        StorageLifecycleEventType.DELETED.value
    ] == 1
    estimate = StorageCostModel().estimate(
        size_bytes=1024,
        monthly_reads=10,
        restore_required=True,
        contamination_risk=0.1,
    )
    assert estimate.total > 0


def test_workspace_retention_records_unified_lifecycle(
    tmp_path: Path,
) -> None:
    store = LocalProjectWorkspaceStore(tmp_path / "workspaces.json")
    workspace = store.get_or_create(
        "workspace-lifecycle",
        principal_id="user-a",
        tenant_id="tenant-a",
        project_id="project-a",
        retention="task",
    )

    class Lifecycle:
        def __init__(self) -> None:
            self.archived: list[str] = []

        def record_workspace_archived(self, value: object) -> None:
            self.archived.append(str(
                getattr(value, "workspace_id", "")))

    lifecycle = Lifecycle()
    reaper = WorkspaceRetentionReaper(
        store,
        policy=WorkspaceRetentionPolicy(task_ttl_seconds=1),
        storage_lifecycle_reaper=lifecycle,
    )
    archived = reaper.reap(now=workspace.updated_at + 2)
    assert archived == ("workspace-lifecycle",)
    assert lifecycle.archived == ["workspace-lifecycle"]


def test_state_tier_verifies_pointer_switch_and_hot_delete(
    tmp_path: Path,
) -> None:
    metrics = LocalStorageLifecycleMetricsStore(tmp_path / "metrics.jsonl")
    manager = LocalStateTierManager(
        tmp_path / "tiers",
        policy=StateTierPolicy(
            warm_after_seconds=0,
            cold_after_seconds=10_000,
        ),
        metrics_store=metrics,
    )
    switched: list[str] = []
    deleted: list[bool] = []
    result = manager.archive(
        "task-tier",
        terminal=True,
        updated_at=1,
        state_payload={"state": {"status": "completed"}},
        pointer_payload={"task_id": "task-tier"},
        pointer_switch=lambda migration: switched.append(
            migration.archive_path),
        hot_delete=lambda: deleted.append(True) or True,
    )
    assert result.verified
    assert result.pointer_switched
    assert result.hot_deleted
    assert switched
    loaded = manager.load("task-tier")
    assert loaded is not None
    summary = metrics.summary()
    assert summary.archive_hits == 1
    assert summary.bytes_archived > 0
    assert summary.bytes_restored > 0


def test_shared_cache_eviction_and_tenant_quota(tmp_path: Path) -> None:
    metrics = LocalStorageLifecycleMetricsStore(tmp_path / "metrics.jsonl")
    cache = LocalWorkspaceSharedCache(
        tmp_path / "cache",
        max_bytes=10,
        tenant_quota_bytes=8,
        metrics_store=metrics,
    )
    first = cache.put(
        tool="deps",
        version="1",
        platform="mac",
        architecture="arm64",
        tenant_id="tenant-a",
        data=b"aaaa",
    )
    second = cache.put(
        tool="deps",
        version="2",
        platform="mac",
        architecture="arm64",
        tenant_id="tenant-b",
        data=b"bbbb",
    )
    assert cache.get(first.cache_key) is not None
    cache.put(
        tool="deps",
        version="3",
        platform="mac",
        architecture="arm64",
        tenant_id="tenant-c",
        data=b"cccc",
    )
    assert cache.get(second.cache_key) is None
    assert cache.metrics()["shared_cache_evictions"] == 1
    with pytest.raises(SharedWorkspaceCacheError):
        cache.put(
            tool="deps",
            version="large",
            platform="mac",
            architecture="arm64",
            tenant_id="tenant-a",
            data=b"x" * 9,
        )
    with pytest.raises(SharedWorkspaceCacheError):
        cache.put(
            tool="deps",
            version="secret",
            platform="mac",
            architecture="arm64",
            tenant_id="tenant-a",
            data=b"secret",
            metadata={"contains_secret": True},
        )
    summary = metrics.summary()
    assert summary.event_counts[
        StorageLifecycleEventType.CACHE_EVICTION.value
    ] == 1
    assert summary.contaminations >= 2
