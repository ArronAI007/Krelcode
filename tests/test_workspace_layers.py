"""Workspace layer, COW mount, shared cache and reference GC tests."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from krelcode.contracts.artifact import ArtifactStatus
from krelcode.contracts.environment import (
    EnvironmentCapabilities,
    EnvironmentInstance,
    EnvironmentIsolation,
    EnvironmentKind,
)
from krelcode.contracts.state_pointers import ObjectReference
from krelcode.contracts.workspace import WorkspaceArea
from krelcode.contracts.workspace_layers import WorkspaceBackendCapabilities
from krelcode.contracts.workspace_layers import (
    WorkspaceLayerRef,
    WorkspaceLayerType,
)
from krelcode.contracts.workspace_storage import (
    WorkspaceAccessPattern,
    WorkspaceBackendKind,
    WorkspaceObjectClass,
    WorkspaceRetentionClass,
    WorkspaceStoragePolicy,
    WorkspaceStorageRequirement,
    WorkspaceView,
)
from krelcode.contracts.workspace_runtime import (
    WorkspaceMountMode,
    WorkspaceMountPolicy,
    WorkspaceMountStrategy,
)
from krelcode.scheduling.runtime.environment.mounts import WorkspaceMountError, apply_workspace_mounts
from krelcode.scheduling.runtime.environment.shared_cache import LocalWorkspaceSharedCache
from krelcode.scheduling.runtime.environment import workspace_layers
from krelcode.scheduling.runtime.environment.workspace_storage import LocalWorkspaceMaterializer, WorkspaceMaterializationError
from krelcode.state.storage.artifact_store import LocalArtifactStore
from krelcode.state.storage.evidence_store import LocalEvidenceStore
from krelcode.state.storage.object_references import LocalObjectReferenceRegistry
from krelcode.state.storage.object_references import UnifiedAssetGarbageCollector
from krelcode.state.storage.object_storage_adapter import LocalObjectStorageAdapter, LocalSharedFilesystemAdapter
from krelcode.state.storage.project_workspace_store import LocalPartitionedProjectWorkspaceStore
from krelcode.state.storage.workspace_store import LocalWorkspaceStore


def test_local_same_workspace_skips_redundant_tree_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_digest(_path: Path) -> str:
        raise AssertionError("local in-place workspace must not be hashed")

    monkeypatch.setattr(workspace_layers, "_tree_digest", unexpected_digest)

    metadata = workspace_layers.workspace_layer_metadata(tmp_path, tmp_path)

    assert metadata["base_layer"]["digest"] == ""
    assert metadata["writable_layer"]["digest"] == ""


def _instance(workspace: Path) -> EnvironmentInstance:
    return EnvironmentInstance(
        instance_id="env-1",
        contract_digest="contract-1",
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        state="ready",
        workspace_root=str(workspace),
        backend="static",
        capabilities=EnvironmentCapabilities(
            backend="static",
            kind=EnvironmentKind.ISOLATED_WORKSPACE,
            isolation=EnvironmentIsolation.STATIC,
        ),
    )


def test_mount_policy_requires_cow_or_explicit_copy_fallback(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "data.txt").write_text("data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    limitations = WorkspaceBackendCapabilities(
        backend="copy-only",
        supports_reflink=False,
    )
    policy = WorkspaceMountPolicy(
        mount_id="deps",
        source=str(source),
        target="deps",
        strategy=WorkspaceMountStrategy.REFLINK,
        require_cow=True,
        allow_copy_fallback=False,
    )
    with pytest.raises(WorkspaceMountError):
        apply_workspace_mounts(
            _instance(workspace),
            (policy,),
            principal_id="user-1",
            tenant_id="tenant-1",
            project_id="project-1",
            capabilities=limitations,
        )

    fallback = apply_workspace_mounts(
        _instance(workspace),
        (WorkspaceMountPolicy(
            mount_id="deps",
            source=str(source),
            target="deps",
            strategy=WorkspaceMountStrategy.REFLINK,
            require_cow=False,
            allow_copy_fallback=True,
        ),),
        principal_id="user-1",
        tenant_id="tenant-1",
        project_id="project-1",
        capabilities=limitations,
    )
    assert fallback[0].strategy is WorkspaceMountStrategy.COPY
    assert fallback[0].warnings
    assert (workspace / "deps" / "data.txt").read_text() == "data"


def test_source_link_mount_is_read_only(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "data.txt").write_text("data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    result = apply_workspace_mounts(
        _instance(workspace),
        (WorkspaceMountPolicy(
            mount_id="shared",
            source=str(source),
            target="shared",
            mode=WorkspaceMountMode.READ_ONLY,
            strategy=WorkspaceMountStrategy.SOURCE_LINK,
        ),),
        principal_id="user-1",
        tenant_id="tenant-1",
        project_id="project-1",
    )
    assert result[0].strategy is WorkspaceMountStrategy.SOURCE_LINK
    assert (workspace / "shared").is_symlink()


def test_shared_cache_is_content_addressed_and_read_only(
    tmp_path: Path,
) -> None:
    cache = LocalWorkspaceSharedCache(tmp_path / "shared-cache")
    entry = cache.put(
        tool="pip",
        version="24.0",
        platform="darwin",
        architecture="arm64",
        data=b"wheel-index",
    )
    loaded = cache.get(entry.cache_key)
    assert loaded is not None
    assert loaded.digest == entry.digest
    target = cache.materialize_read_only(
        entry.cache_key,
        tmp_path / "workspace" / "cache.bin",
    )
    assert target.stat().st_mode & 0o222 == 0
    assert cache.metrics()["shared_layer_hit_rate"] > 0


def test_artifact_gc_protects_published_and_referenced(
    tmp_path: Path,
) -> None:
    artifacts = LocalArtifactStore(tmp_path / "artifacts")
    references = LocalObjectReferenceRegistry(tmp_path / "references.json")
    published = artifacts.put(
        b"published",
        name="release.bin",
        status=ArtifactStatus.PUBLISHED,
    )
    referenced = artifacts.put(b"referenced", name="evidence.bin")
    removable = artifacts.put(b"remove", name="temp.bin")
    references.add(ObjectReference(
        reference_id="",
        source_object_id="task-1",
        target_object_id=referenced.artifact_id,
        reference_type="task_artifact",
        strong=True,
    ))
    result = artifacts.garbage_collect(
        (published.artifact_id, referenced.artifact_id, removable.artifact_id),
        reference_registry=references,
    )
    assert published.artifact_id in result.protected_ids
    assert referenced.artifact_id in result.protected_ids
    assert removable.artifact_id in result.collected_ids


def test_evidence_store_is_separate_from_artifact_store(
    tmp_path: Path,
) -> None:
    evidence = LocalEvidenceStore(tmp_path / "evidence")
    ref = evidence.put(
        b"tests passed",
        name="pytest.log",
        evidence_type="test_report",
        task_id="task-1",
        media_type="text/plain",
    )
    assert evidence.get(ref.artifact_id) == b"tests passed"
    metadata = evidence.stat(ref.artifact_id).metadata
    assert metadata["evidence_type"] == "test_report"
    assert evidence.root == (tmp_path / "evidence")


def test_unified_asset_gc_uses_shared_reference_boundary(
    tmp_path: Path,
) -> None:
    references = LocalObjectReferenceRegistry(tmp_path / "references.json")
    references.add(ObjectReference(
        reference_id="",
        source_object_id="task-1",
        target_object_id="artifact-protected",
        reference_type="task_artifact",
        strong=True,
    ))
    collector = UnifiedAssetGarbageCollector(
        references,
        {
            "artifact": lambda object_id: object_id == "artifact-removable",
            "snapshot": lambda object_id: object_id == "snapshot-removable",
        },
    )
    result = collector.collect({
        "artifact": ("artifact-protected", "artifact-removable"),
        "snapshot": ("snapshot-removable",),
    })
    assert result.protected_ids == ("artifact-protected",)
    assert set(result.collected_ids) == {
        "artifact-removable", "snapshot-removable",
    }


def test_partitioned_project_workspace_and_incremental_object_index(
    tmp_path: Path,
) -> None:
    store = LocalPartitionedProjectWorkspaceStore(tmp_path / "workspaces")
    one = store.get_or_create(
        "workspace-1",
        principal_id="user-1",
        tenant_id="tenant-1",
        project_id="project-1",
    )
    two = store.get_or_create(
        "workspace-2",
        principal_id="user-1",
        tenant_id="tenant-1",
        project_id="project-2",
    )
    assert one.workspace_id != two.workspace_id
    assert len(list((tmp_path / "workspaces").glob("*/workspace.json"))) == 2

    objects = LocalWorkspaceStore(tmp_path / "objects")
    first = objects.put(
        WorkspaceArea.SCRATCH,
        "note.txt",
        b"one",
        task_id="task-1",
    )
    objects.put(
        WorkspaceArea.SCRATCH,
        "note.txt",
        b"two",
        task_id="task-1",
    )
    assert objects.read(first.object_id) == b"two"
    assert (tmp_path / "objects" / "_index" / "objects.jsonl").is_file()


def test_object_storage_and_storage_policy_are_gated(
    tmp_path: Path,
) -> None:
    objects = LocalObjectStorageAdapter(tmp_path / "objects")
    ref = objects.write("artifact/report.bin", b"report")
    assert ref.digest
    assert objects.get("artifact/report.bin") == b"report"
    assert objects.read_range("artifact/report.bin", offset=1, length=3) == (
        b"epo")

    policy = WorkspaceStoragePolicy(
        large_object_threshold_bytes=100,
    )
    requirement = WorkspaceStorageRequirement(
        object_key="artifact/report.bin",
        object_class=WorkspaceObjectClass.ARTIFACT,
        size_bytes=200,
        access_pattern=WorkspaceAccessPattern.HOT,
        immutable=True,
    )
    disabled = policy.choose(
        requirement,
        available=(
            WorkspaceBackendKind.LOCAL_FILESYSTEM,
            WorkspaceBackendKind.OBJECT_STORAGE,
        ),
        remote_object_storage_enabled=False,
    )
    enabled = policy.choose(
        requirement,
        available=(
            WorkspaceBackendKind.LOCAL_FILESYSTEM,
            WorkspaceBackendKind.OBJECT_STORAGE,
        ),
        remote_object_storage_enabled=True,
    )
    assert disabled.backend is WorkspaceBackendKind.LOCAL_FILESYSTEM
    assert enabled.backend is WorkspaceBackendKind.OBJECT_STORAGE
    assert enabled.cache_required


def test_object_storage_deduplicates_and_keeps_keys_referenced(
    tmp_path: Path,
) -> None:
    objects = LocalObjectStorageAdapter(tmp_path / "objects")
    first = objects.write("artifact/first.bin", b"same-content")
    second = objects.write("artifact/second.bin", b"same-content")
    assert first.digest == second.digest
    assert objects.get("artifact/first.bin") == b"same-content"
    assert objects.get("artifact/second.bin") == b"same-content"
    assert objects.delete("artifact/first.bin")
    assert objects.get("artifact/first.bin") is None
    assert objects.get("artifact/second.bin") == b"same-content"
    assert objects.metrics()["object_deduplicated_uploads"] == 1


def test_storage_policy_uses_retention_when_backend_is_available() -> None:
    policy = WorkspaceStoragePolicy(
        large_object_threshold_bytes=100,
    )
    task_only = WorkspaceStorageRequirement(
        object_key="cache/dependency.tar",
        object_class=WorkspaceObjectClass.DEPENDENCY_CACHE,
        size_bytes=10,
        retention=WorkspaceRetentionClass.TASK,
    )
    retained = WorkspaceStorageRequirement(
        object_key="cache/dependency.tar",
        object_class=WorkspaceObjectClass.DEPENDENCY_CACHE,
        size_bytes=10,
        retention=WorkspaceRetentionClass.LONG_TERM,
    )
    available = (
        WorkspaceBackendKind.LOCAL_FILESYSTEM,
        WorkspaceBackendKind.OBJECT_STORAGE,
    )
    assert policy.choose(
        task_only,
        available=available,
        remote_object_storage_enabled=True,
    ).backend is WorkspaceBackendKind.LOCAL_FILESYSTEM
    assert policy.choose(
        retained,
        available=available,
        remote_object_storage_enabled=True,
    ).backend is WorkspaceBackendKind.OBJECT_STORAGE


def test_shared_filesystem_and_read_through_materialization(
    tmp_path: Path,
) -> None:
    shared_fs = LocalSharedFilesystemAdapter(tmp_path / "shared")
    import asyncio

    asyncio.run(shared_fs.write("cache/a.txt", b"shared-data"))
    assert asyncio.run(shared_fs.read("cache/a.txt")) == b"shared-data"

    cache = LocalWorkspaceSharedCache(tmp_path / "cache")
    digest = hashlib.sha256(b"").hexdigest()
    entry = cache.get_or_fetch(
        digest=digest,
        loader=lambda: b"x" * 0,
        metadata={"platform": "test"},
    )
    assert entry.size_bytes == 0

    base = tmp_path / "base"
    base.mkdir()
    (base / "app.py").write_text("value = 1\n")
    writable = tmp_path / "writable"
    writable.mkdir()
    (writable / "result.txt").write_text("done\n")
    materializer = LocalWorkspaceMaterializer(shared_cache=cache)
    result = asyncio.run(materializer.materialize(
        WorkspaceView(
            workspace_id="workspace-1",
            generation=1,
            root_uri=f"file://{base}",
            base_layer=WorkspaceLayerRef(
                layer_id="base",
                layer_type=WorkspaceLayerType.BASE,
                backend="local",
                uri=str(base),
            ),
            writable_layer=WorkspaceLayerRef(
                layer_id="writable",
                layer_type=WorkspaceLayerType.WRITABLE,
                backend="local",
                uri=str(writable),
                read_only=False,
            ),
        ),
        str(tmp_path / "materialized"),
    ))
    assert (tmp_path / "materialized" / "app.py").exists()
    assert (tmp_path / "materialized" / "result.txt").read_text() == "done\n"
    assert result.bytes_materialized > 0

    objects = LocalObjectStorageAdapter(tmp_path / "objects-for-view")
    object_ref = objects.write("layer/result.bin", b"object-layer")
    object_materializer = LocalWorkspaceMaterializer(
        object_store=objects,
        shared_cache=cache,
    )
    object_result = asyncio.run(object_materializer.materialize(
        WorkspaceView(
            workspace_id="workspace-2",
            generation=1,
            root_uri="workspace://workspace-2",
            writable_layer=WorkspaceLayerRef(
                layer_id="writable-object",
                layer_type=WorkspaceLayerType.WRITABLE,
                backend="object_storage",
                uri="object://layer/result.bin",
                digest=object_ref.digest,
                read_only=False,
                metadata={"filename": "object-result.bin"},
            ),
        ),
        str(tmp_path / "materialized-object"),
    ))
    assert (
        tmp_path / "materialized-object" / "object-result.bin"
    ).read_bytes() == b"object-layer"
    assert object_result.bytes_materialized == len(b"object-layer")

    shared_payload = b"shared-layer"
    shared_ref = asyncio.run(shared_fs.write(
        "layers/shared.bin",
        shared_payload,
    ))
    shared_layer = WorkspaceLayerRef(
        layer_id="shared-fs-object",
        layer_type=WorkspaceLayerType.WRITABLE,
        backend="shared_filesystem",
        uri="shared-fs://layers/shared.bin",
        digest=shared_ref.digest,
        read_only=False,
        metadata={"filename": "shared-result.bin"},
    )
    shared_materializer = LocalWorkspaceMaterializer(
        shared_filesystem=shared_fs,
        shared_cache=cache,
    )
    first_shared = asyncio.run(shared_materializer.materialize(
        WorkspaceView(
            workspace_id="workspace-3",
            generation=1,
            root_uri="workspace://workspace-3",
            writable_layer=shared_layer,
        ),
        str(tmp_path / "materialized-shared"),
    ))
    assert first_shared.cache_hits == 0
    assert (
        tmp_path / "materialized-shared" / "shared-result.bin"
    ).read_bytes() == shared_payload

    cache_only_materializer = LocalWorkspaceMaterializer(
        shared_cache=cache,
    )
    second_shared = asyncio.run(cache_only_materializer.materialize(
        WorkspaceView(
            workspace_id="workspace-4",
            generation=1,
            root_uri="workspace://workspace-4",
            writable_layer=shared_layer,
        ),
        str(tmp_path / "materialized-shared-cache"),
    ))
    assert second_shared.cache_hits == 1
    metrics = cache_only_materializer.metrics()
    assert metrics["layer_digest_verifications"] == 1
    assert metrics["workspace_restore_integrity_failures"] == 0
    assert shared_fs.metrics()["shared_fs_writes"] == 2


def test_materialization_fails_closed_on_digest_mismatch(
    tmp_path: Path,
) -> None:
    shared_fs = LocalSharedFilesystemAdapter(tmp_path / "shared")
    import asyncio

    asyncio.run(shared_fs.write("layers/bad.bin", b"content"))
    materializer = LocalWorkspaceMaterializer(
        shared_filesystem=shared_fs,
    )
    with pytest.raises(WorkspaceMaterializationError):
        asyncio.run(materializer.materialize(
            WorkspaceView(
                workspace_id="workspace-bad",
                generation=1,
                root_uri="workspace://workspace-bad",
                writable_layer=WorkspaceLayerRef(
                    layer_id="bad-layer",
                    layer_type=WorkspaceLayerType.WRITABLE,
                    backend="shared_filesystem",
                    uri="shared-fs://layers/bad.bin",
                    digest=hashlib.sha256(b"different").hexdigest(),
                    metadata={"filename": "bad.bin"},
                ),
            ),
            str(tmp_path / "bad-materialized"),
        ))
    metrics = materializer.metrics()
    assert metrics["workspace_restore_integrity_failures"] == 1
    assert metrics["hydration_failure_count"] == 1
