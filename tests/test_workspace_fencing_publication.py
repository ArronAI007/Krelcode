"""Workspace fencing, branch publication and Artifact lineage tests."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from types import SimpleNamespace
from pathlib import Path

import pytest

from krelcode.agent.turn.assemble.runtime_environment_query import EnvironmentQueryMixin
from krelcode.contracts.artifact import (
    ArtifactProvenance,
    ArtifactStatus,
)
from krelcode.contracts.workspace_control import (
    WorkspaceApprovalError,
    WorkspaceBranchPublishProposal,
    WorkspaceFencingEventType,
    WorkspacePublishStatus,
)
from krelcode.contracts.workspace_lifecycle import WorkspaceLease
from krelcode.contracts.workspace_runtime import (
    WorkspaceLeaseAcquireMode,
    WorkspaceLeaseConflict,
    WorkspacePublishConflict,
)
from krelcode.storage.artifact_store import (
    ArtifactDeleteDenied,
    ArtifactMetadataConflict,
    LocalArtifactStore,
)
from krelcode.storage.project_workspace_store import (
    LocalPartitionedProjectWorkspaceStore,
)
from krelcode.storage.workspace_fencing_metrics_store import (
    LocalWorkspaceFencingMetricsStore,
)
from krelcode.storage.workspace_publication_store import (
    LocalWorkspaceBranchPublishStore,
    LocalWorkspacePublicationService,
)


def test_workspace_lease_fence_takeover_and_publish_cas(
    tmp_path: Path,
) -> None:
    metrics = LocalWorkspaceFencingMetricsStore(tmp_path / "metrics.jsonl")
    store = LocalPartitionedProjectWorkspaceStore(
        tmp_path / "workspaces",
        metrics_store=metrics,
        require_fence=True,
    )
    store.get_or_create("workspace-1", principal_id="user-1")
    first = store.acquire_lease(
        WorkspaceLease(
            lease_id="lease-1",
            workspace_id="workspace-1",
            task_id="task-1",
            session_id="session-1",
            principal_id="user-1",
            environment_id="env-1",
            execution_epoch=1,
            fence_token="fence-1",
            expires_at=200,
        ),
        now=100,
    )
    assert first.workspace.lease_fence_token == "fence-1"
    assert store.validate_lease(
        "workspace-1",
        task_id="task-1",
        lease_id="lease-1",
        execution_epoch=1,
        fence_token="fence-1",
        now=150,
    )
    assert not store.validate_lease(
        "workspace-1",
        task_id="task-1",
        lease_id="lease-1",
        execution_epoch=1,
        fence_token="stale-fence",
        now=150,
    )

    published = store.record_completion(
        "workspace-1",
        environment_id="env-1",
        expected_lease_id="lease-1",
        expected_generation=0,
        execution_epoch=1,
        fence_token="fence-1",
        now=150,
        snapshot={
            "snapshot_id": "snap-1",
            "workspace_digest": "digest-1",
            "path": "/snapshot/1",
        },
    )
    assert published.generation == 1
    assert published.lease_id == ""

    second = store.acquire_lease(
        WorkspaceLease(
            lease_id="lease-2",
            workspace_id="workspace-1",
            task_id="task-2",
            session_id="session-2",
            principal_id="user-1",
            environment_id="env-2",
            execution_epoch=2,
            fence_token="fence-2",
            expires_at=350,
        ),
        now=300,
    )
    assert second.workspace.generation == 1
    with pytest.raises(WorkspacePublishConflict):
        store.record_completion(
            "workspace-1",
            environment_id="env-2",
            expected_lease_id="lease-2",
            expected_generation=0,
            execution_epoch=2,
            fence_token="fence-2",
        )

    takeover = store.acquire_lease(
        WorkspaceLease(
            lease_id="lease-3",
            workspace_id="workspace-1",
            task_id="task-3",
            session_id="session-3",
            principal_id="user-1",
            acquire_mode=WorkspaceLeaseAcquireMode.TAKEOVER_EXPIRED,
            environment_id="env-3",
            expires_at=500,
        ),
        now=360,
    )
    assert takeover.takeover
    assert takeover.takeover_expired
    assert takeover.previous_environment_id == "env-2"
    assert takeover.workspace.lease_fence_token == ""
    bound = store.bind_lease_fence(
        "workspace-1",
        lease_id="lease-3",
        execution_epoch=3,
        fence_token="fence-3",
        expires_at=500,
    )
    assert bound.lease_execution_epoch == 3
    assert bound.lease_fence_token == "fence-3"
    with pytest.raises(WorkspacePublishConflict, match="过期"):
        store.record_completion(
            "workspace-1",
            environment_id="env-3",
            expected_lease_id="lease-3",
            expected_generation=1,
            execution_epoch=3,
            fence_token="fence-3",
            now=600,
        )
    summary = metrics.summary(workspace_id="workspace-1")
    assert summary.counts[WorkspaceFencingEventType.LEASE_TAKEOVER.value] == 1
    assert summary.counts[
        WorkspaceFencingEventType.GENERATION_CONFLICT.value
    ] == 1


def test_workspace_fence_callback_binds_task_epoch_and_token(
    tmp_path: Path,
) -> None:
    store = LocalPartitionedProjectWorkspaceStore(
        tmp_path / "workspaces",
        require_fence=True,
    )
    store.get_or_create("workspace-bind", principal_id="user-1")
    lease = store.acquire_lease(
        WorkspaceLease(
            lease_id="lease-bind",
            workspace_id="workspace-bind",
            task_id="task-bind",
            session_id="session-bind",
            principal_id="user-1",
            environment_id="env-bind",
            expires_at=500,
        ),
        now=100,
    ).lease

    class Host(EnvironmentQueryMixin):
        pass

    @dataclass
    class FakeEnvironmentLease:
        task_id: str
        metadata: dict[str, object]
        expires_at: float

    host = Host()
    host.workspace_store = store
    host._environment_leases = {
        "task-bind": FakeEnvironmentLease(
            task_id="task-bind",
            metadata={
                "workspace_id": "workspace-bind",
                "workspace_lease_id": lease.lease_id,
            },
            expires_at=500,
        )
    }
    host._bind_workspace_fence_after_task_acquire(SimpleNamespace(
        task_id="task-bind",
        execution_epoch=7,
        fence_token="fence-bind",
        lease=SimpleNamespace(expires_at=450),
    ))
    workspace = store.get("workspace-bind")
    assert workspace is not None
    assert workspace.lease_execution_epoch == 7
    assert workspace.lease_fence_token == "fence-bind"
    host._bind_workspace_fence_after_task_acquire(SimpleNamespace(
        task_id="task-bind",
        execution_epoch=7,
        fence_token="fence-bind",
        lease=SimpleNamespace(expires_at=460),
    ))
    renewed = store.get("workspace-bind")
    assert renewed is not None
    assert renewed.lease_expires_at == 460
    assert store.validate_lease(
        "workspace-bind",
        task_id="task-bind",
        lease_id=lease.lease_id,
        execution_epoch=7,
        fence_token="fence-bind",
        now=200,
    )


def test_workspace_lease_handoff_revokes_previous_environment(
    tmp_path: Path,
) -> None:
    store = LocalPartitionedProjectWorkspaceStore(
        tmp_path / "workspaces",
        require_fence=True,
    )
    workspace = store.get_or_create(
        "workspace-handoff",
        principal_id="user-1",
        session_id="session-handoff",
    )
    store.acquire_lease(WorkspaceLease(
        lease_id="lease-old",
        workspace_id=workspace.workspace_id,
        task_id="task-old",
        session_id="session-handoff",
        principal_id="user-1",
        environment_id="env-old",
        execution_epoch=2,
        fence_token="fence-old",
        expires_at=time.time() + 100,
    ))
    workspace = store.get(workspace.workspace_id)
    assert workspace is not None

    @dataclass
    class FakeEnvironmentLease:
        task_id: str
        metadata: dict[str, object]
        expires_at: float
        instance: object

    class FakePool:
        def __init__(self) -> None:
            self.revoked: list[str] = []

        async def revoke_environment(
            self,
            environment_id: str,
            *,
            reason: str,
        ) -> bool:
            del reason
            self.revoked.append(environment_id)
            return True

    class Host(EnvironmentQueryMixin):
        pass

    host = Host()
    host.workspace_store = store
    host.task_runtime = None
    host.environment_pool = FakePool()
    acquisition = asyncio.run(host._acquire_workspace_lease(
        workspace,
        task_id="task-new",
        session_id="session-handoff",
        principal_id="user-1",
        environment_lease=FakeEnvironmentLease(
            task_id="task-new",
            metadata={},
            expires_at=time.time() + 200,
            instance=SimpleNamespace(instance_id="env-new"),
        ),
    ))
    assert acquisition.takeover
    assert host.environment_pool.revoked == ["env-old"]


def test_branch_publication_requires_distinct_human_approval(
    tmp_path: Path,
) -> None:
    metrics = LocalWorkspaceFencingMetricsStore(tmp_path / "metrics.jsonl")
    workspaces = LocalPartitionedProjectWorkspaceStore(
        tmp_path / "workspaces",
        metrics_store=metrics,
        require_fence=True,
    )
    workspaces.get_or_create("workspace-branch", principal_id="user-1")
    lease = workspaces.acquire_lease(
        WorkspaceLease(
            lease_id="branch-lease",
            workspace_id="workspace-branch",
            task_id="branch-task",
            session_id="branch-session",
            principal_id="user-1",
            environment_id="branch-env",
            execution_epoch=4,
            fence_token="branch-fence",
            expires_at=time.time() + 100,
        )
    ).lease
    service = LocalWorkspacePublicationService(
        LocalWorkspaceBranchPublishStore(tmp_path / "publications"),
        workspaces,
        metrics_store=metrics,
    )
    proposal = service.request(WorkspaceBranchPublishProposal(
        workspace_id="workspace-branch",
        branch_id="branch-1",
        task_id="branch-task",
        session_id="branch-session",
        principal_id="user-1",
        lease_id=lease.lease_id,
        base_generation=0,
        execution_epoch=4,
        fence_token="branch-fence",
        requested_by="agent-1",
        snapshot={
            "snapshot_id": "branch-snap",
            "environment_id": "branch-env",
            "workspace_digest": "branch-digest",
            "path": "/branches/branch-1",
        },
    ))
    with pytest.raises(WorkspaceApprovalError):
        service.approve(
            proposal.proposal_id,
            approved_by="agent-1",
            reason="self approval",
        )
    approved = service.approve(
        proposal.proposal_id,
        approved_by="reviewer-1",
        reason="review passed",
    )
    assert approved.status is WorkspacePublishStatus.APPROVED
    result = service.publish(proposal.proposal_id)
    assert result.generation == 1
    assert result.snapshot_id == "branch-snap"
    stored = service.proposals.get(proposal.proposal_id)
    assert stored is not None
    assert stored.status is WorkspacePublishStatus.PUBLISHED
    summary = metrics.summary(workspace_id="workspace-branch")
    assert summary.counts[
        WorkspaceFencingEventType.BRANCH_PUBLISHED.value
    ] == 1


def test_artifact_metadata_is_immutable_with_provenance_and_lineage(
    tmp_path: Path,
) -> None:
    metrics = LocalWorkspaceFencingMetricsStore(tmp_path / "metrics.jsonl")
    store = LocalArtifactStore(
        tmp_path / "artifacts",
        metrics_store=metrics,
    )
    provenance = ArtifactProvenance(
        source_task_id="task-1",
        source_workspace_id="workspace-1",
        workspace_generation=2,
        snapshot_id="snap-1",
        execution_epoch=5,
        fence_token="fence-1",
        agent_id="agent-1",
        input_refs=("artifact-input",),
    )
    first = store.put(
        b'{"version":1}',
        media_type="application/json",
        name="report.json",
        creator="agent-1",
        source="task-output",
        task_id="task-1",
        provenance=provenance,
    )
    assert first.provenance.source_workspace_id == "workspace-1"
    with pytest.raises(ArtifactMetadataConflict):
        store.put(
            b'{"version":1}',
            media_type="application/json",
            name="report.json",
            creator="other-agent",
            source="task-output",
            task_id="task-1",
            provenance=provenance,
        )
    second = store.put(
        b'{"version":2}',
        media_type="application/json",
        name="report.json",
        creator="agent-1",
        source="task-output",
        task_id="task-1",
        provenance=provenance,
        previous_artifact_id=first.artifact_id,
    )
    assert second.version_group_id == first.version_group_id
    lineage = store.lineage(second.artifact_id)
    assert [item.artifact_id for item in lineage] == [
        second.artifact_id,
        first.artifact_id,
    ]

    validating = store.transition(first.artifact_id, ArtifactStatus.VALIDATING)
    ready = store.transition(validating.artifact_id, ArtifactStatus.READY)
    store.transition(ready.artifact_id, ArtifactStatus.PUBLISHED)
    with pytest.raises(ArtifactDeleteDenied):
        store.delete(first.artifact_id)
    summary = metrics.summary(task_id="task-1")
    assert summary.counts[
        WorkspaceFencingEventType.ARTIFACT_METADATA_CONFLICT.value
    ] == 1
    assert summary.counts[
        WorkspaceFencingEventType.ARTIFACT_LINEAGE_CREATED.value
    ] == 1
    assert summary.counts[
        WorkspaceFencingEventType.PUBLISHED_ARTIFACT_DELETE_REJECTED.value
    ] == 1


def test_clear_lease_rejects_stale_owner(tmp_path: Path) -> None:
    store = LocalPartitionedProjectWorkspaceStore(
        tmp_path / "workspaces",
        require_fence=True,
    )
    store.get_or_create("workspace-clear", principal_id="user-1")
    store.acquire_lease(WorkspaceLease(
        lease_id="lease-current",
        workspace_id="workspace-clear",
        task_id="task-current",
        principal_id="user-1",
        execution_epoch=3,
        fence_token="fence-current",
    ))
    with pytest.raises(WorkspaceLeaseConflict):
        store.clear_lease(
            "workspace-clear",
            expected_lease_id="lease-stale",
            execution_epoch=2,
            fence_token="fence-stale",
        )
    current = store.get("workspace-clear")
    assert current is not None
    assert current.lease_id == "lease-current"
