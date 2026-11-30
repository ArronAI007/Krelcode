"""Workspace layer, COW mount, shared cache and reference GC tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from krelcode.contracts.artifact import ArtifactStatus
from krelcode.contracts.environment import (
    EnvironmentCapabilities,
    EnvironmentInstance,
    EnvironmentIsolation,
    EnvironmentKind,
)
from krelcode.contracts.state_objects import ObjectReference
from krelcode.contracts.workspace import WorkspaceArea
from krelcode.contracts.workspace_layers import WorkspaceBackendCapabilities
from krelcode.contracts.workspace_runtime import (
    WorkspaceMountMode,
    WorkspaceMountPolicy,
    WorkspaceMountStrategy,
)
from krelcode.runtime.environment.mounts import (
    WorkspaceMountError,
    apply_workspace_mounts,
)
from krelcode.runtime.environment.shared_cache import (
    LocalWorkspaceSharedCache,
)
from krelcode.storage.artifact_store import LocalArtifactStore
from krelcode.storage.evidence_store import LocalEvidenceStore
from krelcode.storage.object_references import LocalObjectReferenceRegistry
from krelcode.storage.project_workspace_store import (
    LocalPartitionedProjectWorkspaceStore,
)
from krelcode.storage.workspace_store import LocalWorkspaceStore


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
