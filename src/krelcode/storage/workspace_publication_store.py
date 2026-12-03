"""Durable branch publication proposals with human approval and CAS publish."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Mapping, NoReturn

from ..contracts.workspace_control import (
    WorkspaceApprovalDecision,
    WorkspaceApprovalError,
    WorkspaceBranchPublishApproval,
    WorkspaceBranchPublishProposal,
    WorkspaceFencingEvent,
    WorkspaceFencingEventType,
    WorkspacePublicationError,
    WorkspacePublishResult,
    WorkspacePublishStatus,
)
from krelcode.contracts.workspace_ports import ProjectWorkspaceStorePort
from krelcode.contracts.workspace_runtime import WorkspacePublishConflict
from ..core.durable_files import atomic_write_text


class LocalWorkspaceBranchPublishStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.proposals = self.root / "proposals"
        self.approvals = self.root / "approvals"
        self.proposals.mkdir(parents=True, exist_ok=True)
        self.approvals.mkdir(parents=True, exist_ok=True)

    def create(
        self,
        proposal: WorkspaceBranchPublishProposal,
    ) -> WorkspaceBranchPublishProposal:
        if self.get(proposal.proposal_id) is not None:
            raise WorkspacePublicationError(
                f"Workspace 发布提案已存在: {proposal.proposal_id}")
        self._save_proposal(proposal)
        return proposal

    def get(
        self,
        proposal_id: str,
    ) -> WorkspaceBranchPublishProposal | None:
        try:
            raw = json.loads(
                self._proposal_path(proposal_id).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkspacePublicationError(
                f"Workspace 发布提案读取失败: {exc}") from exc
        if not isinstance(raw, Mapping):
            return None
        try:
            return WorkspaceBranchPublishProposal.from_mapping(raw)
        except (TypeError, ValueError):
            return None

    def list(
        self,
        *,
        workspace_id: str = "",
        limit: int = 100,
    ) -> tuple[WorkspaceBranchPublishProposal, ...]:
        values: list[WorkspaceBranchPublishProposal] = []
        for path in self.proposals.glob("*.json"):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                proposal = WorkspaceBranchPublishProposal.from_mapping(raw)
            except (
                OSError, json.JSONDecodeError, TypeError, ValueError,
            ):
                continue
            if workspace_id and proposal.workspace_id != workspace_id:
                continue
            values.append(proposal)
        values.sort(key=lambda item: item.created_at, reverse=True)
        return tuple(values[:max(1, int(limit))])

    def approve_human(
        self,
        proposal_id: str,
        *,
        approved_by: str,
        reason: str = "",
        now: float | None = None,
    ) -> tuple[
        WorkspaceBranchPublishProposal,
        WorkspaceBranchPublishApproval,
    ]:
        proposal = self._require(proposal_id)
        approved_at = time.time() if now is None else float(now)
        if proposal.expires_at is not None and (
            proposal.expires_at <= approved_at
        ):
            raise WorkspaceApprovalError("Workspace 发布提案已过期")
        updated = proposal.approve(actor=approved_by, at=approved_at)
        approval = WorkspaceBranchPublishApproval(
            proposal_id=updated.proposal_id,
            proposal_digest=updated.content_digest,
            approved_by=approved_by,
            decision=WorkspaceApprovalDecision.APPROVED,
            approved_at=approved_at,
            reason=reason,
        )
        self._save_proposal(updated)
        atomic_write_text(
            self._approval_path(updated.proposal_id),
            json.dumps(
                approval.to_dict(),
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n",
        )
        return updated, approval

    def reject(
        self,
        proposal_id: str,
        *,
        rejected_by: str,
        reason: str = "",
        now: float | None = None,
    ) -> tuple[
        WorkspaceBranchPublishProposal,
        WorkspaceBranchPublishApproval,
    ]:
        proposal = self._require(proposal_id)
        rejected_at = time.time() if now is None else float(now)
        updated = proposal.reject(actor=rejected_by, reason=reason)
        approval = WorkspaceBranchPublishApproval(
            proposal_id=updated.proposal_id,
            proposal_digest=proposal.content_digest,
            approved_by=rejected_by,
            decision=WorkspaceApprovalDecision.REJECTED,
            approved_at=rejected_at,
            reason=reason,
        )
        self._save_proposal(updated)
        atomic_write_text(
            self._approval_path(updated.proposal_id),
            json.dumps(
                approval.to_dict(),
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n",
        )
        return updated, approval

    def approval(
        self,
        proposal_id: str,
    ) -> WorkspaceBranchPublishApproval | None:
        try:
            raw = json.loads(
                self._approval_path(proposal_id).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, Mapping):
            return None
        try:
            return WorkspaceBranchPublishApproval(
                approval_id=str(raw.get("approval_id") or ""),
                proposal_id=str(raw.get("proposal_id") or ""),
                proposal_digest=str(raw.get("proposal_digest") or ""),
                approved_by=str(raw.get("approved_by") or ""),
                decision=str(raw.get("decision") or ""),
                approved_at=float(str(raw.get("approved_at") or 0.0)),
                reason=str(raw.get("reason") or ""),
                metadata=_mapping(raw.get("metadata")),
            )
        except (TypeError, ValueError):
            return None

    def mark_published(
        self,
        proposal_id: str,
        *,
        generation: int,
    ) -> WorkspaceBranchPublishProposal:
        proposal = self._require(proposal_id)
        if WorkspacePublishStatus(proposal.status) is not (
            WorkspacePublishStatus.APPROVED
        ):
            raise WorkspacePublicationError(
                "Workspace 发布提案尚未获得人工审批")
        updated = _replace_proposal(
            proposal,
            status=WorkspacePublishStatus.PUBLISHED,
            published_generation=max(0, int(generation)),
        )
        self._save_proposal(updated)
        return updated

    def mark_conflict(
        self,
        proposal_id: str,
        *,
        reason: str,
    ) -> WorkspaceBranchPublishProposal:
        proposal = self._require(proposal_id)
        updated = _replace_proposal(
            proposal,
            status=WorkspacePublishStatus.CONFLICT,
            metadata={
                **dict(proposal.metadata),
                "publish_conflict": str(reason or ""),
            },
        )
        self._save_proposal(updated)
        return updated

    def _require(
        self,
        proposal_id: str,
    ) -> WorkspaceBranchPublishProposal:
        proposal = self.get(proposal_id)
        if proposal is None:
            raise KeyError(f"未知 Workspace 发布提案: {proposal_id}")
        return proposal

    def _save_proposal(
        self,
        proposal: WorkspaceBranchPublishProposal,
    ) -> None:
        atomic_write_text(
            self._proposal_path(proposal.proposal_id),
            json.dumps(
                proposal.to_dict(),
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n",
        )

    def _proposal_path(self, proposal_id: str) -> Path:
        return self.proposals / f"{_safe_id(proposal_id)}.json"

    def _approval_path(self, proposal_id: str) -> Path:
        return self.approvals / f"{_safe_id(proposal_id)}.json"


class LocalWorkspacePublicationService:
    def __init__(
        self,
        proposals: LocalWorkspaceBranchPublishStore,
        workspaces: ProjectWorkspaceStorePort,
        *,
        metrics_store: object | None = None,
    ) -> None:
        self.proposals = proposals
        self.workspaces = workspaces
        self.metrics_store = metrics_store

    def request(
        self,
        proposal: WorkspaceBranchPublishProposal,
    ) -> WorkspaceBranchPublishProposal:
        stored = self.proposals.create(proposal)
        self._metric(
            WorkspaceFencingEventType.BRANCH_PUBLISH_REQUESTED,
            stored,
        )
        return stored

    def approve(
        self,
        proposal_id: str,
        *,
        approved_by: str,
        reason: str = "",
    ) -> WorkspaceBranchPublishProposal:
        proposal, _approval = self.proposals.approve_human(
            proposal_id,
            approved_by=approved_by,
            reason=reason,
        )
        self._metric(
            WorkspaceFencingEventType.BRANCH_PUBLISH_APPROVED,
            proposal,
        )
        return proposal

    def reject(
        self,
        proposal_id: str,
        *,
        rejected_by: str,
        reason: str = "",
    ) -> WorkspaceBranchPublishProposal:
        proposal, _approval = self.proposals.reject(
            proposal_id,
            rejected_by=rejected_by,
            reason=reason,
        )
        self._metric(
            WorkspaceFencingEventType.BRANCH_PUBLISH_REJECTED,
            proposal,
        )
        return proposal

    def publish(self, proposal_id: str) -> WorkspacePublishResult:
        proposal = self.proposals._require(proposal_id)
        approval = self.proposals.approval(proposal_id)
        if (
            WorkspacePublishStatus(proposal.status)
            is not WorkspacePublishStatus.APPROVED
            or approval is None
            or WorkspaceApprovalDecision(approval.decision)
            is not WorkspaceApprovalDecision.APPROVED
            or approval.proposal_digest != proposal.content_digest
        ):
            raise WorkspaceApprovalError(
                "Workspace 发布缺少匹配内容摘要的人工审批")
        workspace = self.workspaces.get(proposal.workspace_id)
        if workspace is None:
            raise WorkspacePublicationError("Workspace 不存在")
        if workspace.generation != proposal.base_generation:
            return self._conflict(proposal, "Base Generation 已变化")
        current_digest = (
            workspace.latest_continuation.snapshot_workspace_digest
            if workspace.latest_continuation is not None else ""
        )
        if (
            proposal.base_snapshot_digest
            and current_digest
            and proposal.base_snapshot_digest != current_digest
        ):
            return self._conflict(proposal, "Base Snapshot Digest 不匹配")
        environment_id = str(
            proposal.snapshot.get("environment_id")
            or proposal.metadata.get("environment_id")
            or ""
        )
        try:
            published = self.workspaces.record_completion(
                proposal.workspace_id,
                environment_id=environment_id,
                expected_lease_id=proposal.lease_id,
                expected_generation=proposal.base_generation,
                execution_epoch=proposal.execution_epoch,
                fence_token=proposal.fence_token,
                allow_expired_lease=True,
                snapshot=proposal.snapshot,
            )
        except WorkspacePublishConflict as exc:
            return self._conflict(proposal, str(exc))
        updated = self.proposals.mark_published(
            proposal_id,
            generation=published.generation,
        )
        self._metric(WorkspaceFencingEventType.BRANCH_PUBLISHED, updated)
        return WorkspacePublishResult(
            proposal_id=updated.proposal_id,
            workspace_id=updated.workspace_id,
            generation=published.generation,
            snapshot_id=str(
                published.latest_continuation.snapshot_id
                if published.latest_continuation is not None else ""),
            metadata={
                "branch_id": updated.branch_id,
                "approved_by": updated.approved_by,
            },
        )

    def _conflict(
        self,
        proposal: WorkspaceBranchPublishProposal,
        reason: str,
    ) -> NoReturn:
        self.proposals.mark_conflict(proposal.proposal_id, reason=reason)
        self._metric(
            (
                WorkspaceFencingEventType.GENERATION_CONFLICT
                if "Generation" in reason
                else WorkspaceFencingEventType.PUBLISH_CONFLICT
            ),
            proposal,
            detail={"reason": reason},
        )
        raise WorkspacePublishConflict(reason)

    def _metric(
        self,
        event_type: WorkspaceFencingEventType,
        proposal: WorkspaceBranchPublishProposal,
        *,
        detail: Mapping[str, object] | None = None,
    ) -> None:
        recorder = getattr(self.metrics_store, "record", None)
        if not callable(recorder):
            return
        try:
            recorder(WorkspaceFencingEvent(
                event_type=event_type,
                task_id=proposal.task_id,
                workspace_id=proposal.workspace_id,
                lease_id=proposal.lease_id,
                execution_epoch=proposal.execution_epoch,
                fence_token=proposal.fence_token,
                metadata={
                    "branch_id": proposal.branch_id,
                    **dict(detail or {}),
                },
            ))
        except Exception:
            pass


def _replace_proposal(
    proposal: WorkspaceBranchPublishProposal,
    **changes: object,
) -> WorkspaceBranchPublishProposal:
    values = proposal.to_dict(include_workflow_state=True)
    values.update(changes)
    status = changes.get("status")
    if status is not None:
        values["status"] = WorkspacePublishStatus(status).value
    values.pop("content_digest", None)
    return WorkspaceBranchPublishProposal.from_mapping(values)


def _safe_id(value: str) -> str:
    text = str(value or "")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    readable = "".join(
        char if char.isalnum() or char in {"-", "_"} else "_"
        for char in text
    )[:80]
    return f"{readable or 'proposal'}-{digest}"


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


__all__ = [
    "LocalWorkspaceBranchPublishStore",
    "LocalWorkspacePublicationService",
]
