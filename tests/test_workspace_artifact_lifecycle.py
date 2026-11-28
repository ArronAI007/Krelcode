"""Workspace object ownership and Artifact lifecycle contracts."""

from __future__ import annotations

from pathlib import Path

import pytest

from krelcode.contracts.artifact import ArtifactStatus
from krelcode.contracts.workspace import (
    WorkspaceArea,
    WorkspaceObjectStatus,
    WorkspaceRetention,
)
from krelcode.storage.artifact_store import (
    ArtifactTransitionError,
    LocalArtifactStore,
)
from krelcode.storage.ports import LocalStoragePorts
from krelcode.storage.workspace_store import (
    LocalWorkspaceStore,
    WorkspacePathError,
)


def test_workspace_separates_areas_ownership_and_manifest(
    tmp_path: Path,
) -> None:
    store = LocalWorkspaceStore(tmp_path / ".krelcode" / "workspace")
    input_file = store.put(
        WorkspaceArea.INPUTS,
        "requirements.md",
        b"# Requirements\nneedle",
        content_type="text/markdown",
        creator="user",
        source="upload",
        session_id="session-1",
        task_id="task-1",
        status=WorkspaceObjectStatus.READY,
        retention=WorkspaceRetention.TASK,
    )
    scratch = store.put(
        WorkspaceArea.SCRATCH,
        "notes.txt",
        b"temporary search notes",
        content_type="text/plain",
        creator="agent",
        session_id="session-1",
        task_id="task-1",
    )
    evidence = store.put(
        WorkspaceArea.EVIDENCE,
        "pytest.log",
        b"12 passed",
        content_type="text/plain",
        creator="agent",
        session_id="session-1",
        task_id="task-1",
        status=WorkspaceObjectStatus.READY,
    )
    other_task = store.put(
        WorkspaceArea.SCRATCH,
        "notes.txt",
        b"needle from another task",
        content_type="text/plain",
        creator="agent",
        session_id="session-2",
        task_id="task-2",
    )

    assert input_file.object_id != scratch.object_id
    assert other_task.object_id != scratch.object_id
    assert store.read_range(
        input_file.object_id, offset=15, length=6,
    ) == b"needle"
    assert [item.object_id for item in store.search(
        "needle", task_id="task-1",
    )] == [input_file.object_id]
    assert {
        item.area for item in store.list_objects(task_id="task-1")
    } == {
        WorkspaceArea.INPUTS,
        WorkspaceArea.SCRATCH,
        WorkspaceArea.EVIDENCE,
    }

    manifest = store.manifest(task_id="task-1")
    assert manifest.counts_by_area() == {
        "inputs": 1,
        "scratch": 1,
        "evidence": 1,
    }
    assert all(item.task_id == "task-1" for item in manifest.objects)
    assert evidence.retention is WorkspaceRetention.TASK


def test_workspace_versions_archive_and_path_isolation(tmp_path: Path) -> None:
    store = LocalWorkspaceStore(tmp_path / "workspace")
    first = store.put(
        WorkspaceArea.STATE,
        "plan.json",
        b'{"step":1}',
        content_type="application/json",
        creator="harness",
        task_id="task-1",
        status=WorkspaceObjectStatus.READY,
    )
    second = store.put(
        WorkspaceArea.STATE,
        "plan.json",
        b'{"step":2}',
        content_type="application/json",
        creator="harness",
        task_id="task-1",
        status=WorkspaceObjectStatus.READY,
    )

    assert second.object_id == first.object_id
    assert second.version == 2
    assert second.created_at == first.created_at
    assert store.read(second.object_id) == b'{"step":2}'

    archived = store.archive(second.object_id)
    assert archived.status is WorkspaceObjectStatus.ARCHIVED
    assert store.list_objects(task_id="task-1") == ()
    assert store.list_objects(
        task_id="task-1", include_archived=True,
    )[0].status is WorkspaceObjectStatus.ARCHIVED

    with pytest.raises(WorkspacePathError):
        store.put(
            WorkspaceArea.SCRATCH,
            "../escape.txt",
            b"escape",
        )
    with pytest.raises(WorkspacePathError):
        store.put(
            WorkspaceArea.SCRATCH,
            "/absolute.txt",
            b"escape",
        )


def test_artifact_lifecycle_is_validated_and_persisted(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    store = LocalArtifactStore(root)
    draft = store.put(
        b'{"summary":"verified"}',
        media_type="application/json",
        name="report.json",
        creator="agent",
        source="task-output",
        session_id="session-1",
        task_id="task-1",
        permission_scope="task",
    )

    assert draft.status is ArtifactStatus.DRAFT
    assert draft.version == draft.digest[:16]
    with pytest.raises(ArtifactTransitionError):
        store.transition(draft.artifact_id, ArtifactStatus.READY)

    validating = store.transition(
        draft.artifact_id, ArtifactStatus.VALIDATING)
    ready = store.transition(
        validating.artifact_id,
        ArtifactStatus.READY,
        actor="acceptance-gate",
        evidence={"reason": "schema and digest verified"},
    )
    published = store.transition(
        ready.artifact_id,
        ArtifactStatus.PUBLISHED,
        actor="release-pipeline",
    )
    archived = store.transition(
        published.artifact_id, ArtifactStatus.ARCHIVED)

    assert archived.status is ArtifactStatus.ARCHIVED
    history = archived.metadata["status_history"]
    assert isinstance(history, list)
    assert [item["to"] for item in history] == [
        "validating",
        "ready",
        "published",
        "archived",
    ]
    reloaded = LocalArtifactStore(root).stat(draft.artifact_id)
    assert reloaded.status is ArtifactStatus.ARCHIVED
    assert reloaded.task_id == "task-1"
    replayed = store.put(
        b'{"summary":"verified"}',
        media_type="application/json",
        name="report.json",
    )
    assert replayed.status is ArtifactStatus.ARCHIVED
    assert replayed.metadata["status_history"] == history


def test_local_storage_ports_include_workspace(tmp_path: Path) -> None:
    storage = LocalStoragePorts.for_workspace(tmp_path)
    item = storage.workspace.put(
        WorkspaceArea.EVIDENCE,
        "verification.txt",
        b"ok",
        content_type="text/plain",
        task_id="task-1",
        status=WorkspaceObjectStatus.READY,
    )

    assert storage.workspace.read(item.object_id) == b"ok"
    assert storage.event_log.latest_sequence == 0
    assert storage.state.latest_for_task("task-1") is None
