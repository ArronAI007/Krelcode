"""Multi-tenant asset boundaries, revocation and anti-regression admission."""

from __future__ import annotations

from pathlib import Path

import pytest

from krelcode.contracts.application import RiskLevel
from krelcode.contracts.asset import (
    AssetDeletionMode,
    AssetEnvelope,
    AssetScope,
    AssetStatus,
)
from krelcode.contracts.change_admission import (
    AdmissionStatus,
    ChangeApproval,
    ChangeCandidate,
    ChangeType,
    EvaluationCheck,
    EvaluationReport,
    RollbackManifest,
)
from krelcode.governance.asset_registry import AssetGovernanceRegistry
from krelcode.governance.change_pipeline import DefaultAdmissionGate
from krelcode.governance.control_plane.helpers import governance_for_change
from krelcode.session.memory import MemoryStore
from krelcode.session.memory_models import MemoryReviewState


def asset(
    asset_id: str,
    *,
    scope: AssetScope,
    tenant_id: str = "",
    project_id: str = "",
    derived_from: tuple[str, ...] = (),
) -> AssetEnvelope:
    return AssetEnvelope(
        asset_id=asset_id,
        asset_type=asset_id.split(":", 1)[0],
        scope=scope,
        tenant_id=tenant_id,
        project_id=project_id,
        derived_from=derived_from,
    )


def test_asset_scope_boundary_and_tenant_read_filter() -> None:
    missing = asset("memory:missing", scope=AssetScope.TENANT)
    assert missing.scope_identity_issues() == (
        "tenant-scope-missing:tenant_id",
    )

    registry = AssetGovernanceRegistry((
        asset(
            "knowledge:runbook",
            scope=AssetScope.TENANT,
            tenant_id="tenant-a",
        ),
    ))
    allowed, reason, found = registry.authorize(
        "knowledge:runbook",
        tenant_id="tenant-a",
    )
    assert allowed is True
    assert reason == ""
    assert found is not None

    denied, reason, _ = registry.authorize(
        "knowledge:runbook",
        tenant_id="tenant-b",
    )
    assert denied is False
    assert reason == "tenant-mismatch"


def test_cross_tenant_derivation_is_rejected() -> None:
    registry = AssetGovernanceRegistry((
        asset(
            "knowledge:runbook",
            scope=AssetScope.TENANT,
            tenant_id="tenant-a",
        ),
    ))
    child = asset(
        "memory:derived",
        scope=AssetScope.TENANT,
        tenant_id="tenant-b",
        derived_from=("knowledge:runbook",),
    )

    with pytest.raises(ValueError, match="tenant-mismatch"):
        registry.derive(child, parent_ids=("knowledge:runbook",))

    registry.add(child)
    assert any(
        "cross-scope-derivation" in issue
        for issue in registry.relationship_issues()
    )


def test_quarantine_blocks_reads_records_tombstone_and_purge_plan() -> None:
    registry = AssetGovernanceRegistry((
        asset(
            "knowledge:runbook",
            scope=AssetScope.TENANT,
            tenant_id="tenant-a",
        ),
        asset(
            "memory:1",
            scope=AssetScope.TENANT,
            tenant_id="tenant-a",
            derived_from=("knowledge:runbook",),
        ),
        asset(
            "skill:review",
            scope=AssetScope.TENANT,
            tenant_id="tenant-a",
            derived_from=("memory:1",),
        ),
    ))

    result = registry.apply_delete(
        "knowledge:runbook",
        mode=AssetDeletionMode.QUARANTINE,
        reason="source revoked",
        policy_version="policy-7",
        revalidation_targets=("agent-release-3",),
    )

    assert result.purged_asset_ids == ()
    assert result.plan.purge_asset_ids == ()
    assert result.revalidation_targets == ("agent-release-3",)
    assert result.tombstone.policy_version == "policy-7"
    assert len(result.updated_assets) == 3
    assert {
        item.status for item in result.updated_assets
    } == {AssetStatus.QUARANTINED}
    allowed, reason, _ = registry.authorize(
        "knowledge:runbook",
        tenant_id="tenant-a",
    )
    assert allowed is False
    assert reason == "asset-quarantined"
    assert registry.tombstones == (result.tombstone,)


def test_cascade_delete_marks_derived_assets_deleted_and_purgeable() -> None:
    registry = AssetGovernanceRegistry((
        asset(
            "knowledge:runbook",
            scope=AssetScope.PROJECT,
            project_id="project-1",
        ),
        asset(
            "memory:1",
            scope=AssetScope.PROJECT,
            project_id="project-1",
            derived_from=("knowledge:runbook",),
        ),
    ))

    result = registry.apply_delete(
        "knowledge:runbook",
        mode=AssetDeletionMode.CASCADE,
        reason="retention expired",
    )

    assert result.purged_asset_ids == (
        "knowledge:runbook",
        "memory:1",
    )
    assert {
        item.status for item in result.updated_assets
    } == {AssetStatus.DELETED}
    assert result.plan.revalidation_required is True


def test_asset_change_admission_requires_scope_and_isolation_checks() -> None:
    gate = DefaultAdmissionGate()
    candidate = ChangeCandidate(
        change_type=ChangeType.MEMORY,
        target="memory:tenant-a:preference",
        before={"value": "old"},
        after={"value": "new"},
        risk=RiskLevel.MEDIUM,
        asset_id="memory:tenant-a:preference",
        asset_scope=AssetScope.TENANT,
        tenant_id="tenant-a",
        affected_tenants=("tenant-a",),
    )
    governance = governance_for_change(candidate)
    unsupported = EvaluationReport.from_checks(
        candidate.candidate_id,
        [EvaluationCheck(name="behavior", passed=True, score=1.0)],
    )
    rejected = gate.admit(
        candidate,
        evaluation=unsupported,
        rollback=RollbackManifest(
            candidate_id=candidate.candidate_id,
            snapshot={"value": "old"},
        ),
        approval=ChangeApproval(approved=True, actor="operator"),
        governance_decision=governance,
    )
    assert rejected.status is AdmissionStatus.REJECTED
    assert "scope_boundary" in rejected.reason
    assert "tenant_isolation" in rejected.reason

    accepted = gate.admit(
        candidate,
        evaluation=EvaluationReport.from_checks(
            candidate.candidate_id,
            [
                EvaluationCheck(name="behavior", passed=True, score=1.0),
                EvaluationCheck(name="scope_boundary", passed=True),
                EvaluationCheck(name="tenant_isolation", passed=True),
                EvaluationCheck(name="unsafe_memory_write", passed=True),
            ],
        ),
        rollback=RollbackManifest(
            candidate_id=candidate.candidate_id,
            snapshot={"value": "old"},
        ),
        approval=ChangeApproval(approved=True, actor="operator"),
        governance_decision=governance,
    )
    assert accepted.status is AdmissionStatus.ADMITTED

    cross_tenant = ChangeCandidate(
        change_type=ChangeType.KNOWLEDGE,
        target="knowledge:shared",
        before={},
        after={},
        asset_scope=AssetScope.TENANT,
        tenant_id="tenant-a",
        affected_tenants=("tenant-a", "tenant-b"),
    )
    cross_decision = gate.admit(
        cross_tenant,
        evaluation=EvaluationReport.from_checks(
            cross_tenant.candidate_id,
            [
                EvaluationCheck(
                    name="scope_boundary", passed=True, required=True),
                EvaluationCheck(
                    name="tenant_isolation", passed=True, required=True),
            ],
        ),
        rollback=RollbackManifest(candidate_id=cross_tenant.candidate_id),
        approval=ChangeApproval(approved=True, actor="operator"),
        governance_decision=governance_for_change(cross_tenant),
    )
    assert cross_decision.status is AdmissionStatus.REJECTED
    assert "cross-tenant" in cross_decision.reason


def test_memory_forget_distinguishes_quarantine_and_cascade(
    tmp_path: Path,
) -> None:
    store = MemoryStore(
        tmp_path,
        user_path=tmp_path / "home" / "entries.jsonl",
    )
    source = store.add("source fact")
    derived = store.add(
        "derived convention",
        metadata={"derived_from": [source.id]},
    )

    quarantined = store.forget(
        source.id,
        mode=AssetDeletionMode.QUARANTINE,
    )
    assert set(quarantined.quarantined_ids) == {source.id, derived.id}
    assert {item.id for item in store.list(limit=0)} == {
        source.id,
        derived.id,
    }
    assert all(
        item.review_state is MemoryReviewState.QUARANTINED
        for item in store.list(limit=0)
    )

    deleted = store.forget(source.id, mode=AssetDeletionMode.CASCADE)
    assert set(deleted.removed_ids) == {source.id, derived.id}
    assert store.list(limit=0) == ()


def test_context_policy_change_requires_anti_regression_metrics() -> None:
    gate = DefaultAdmissionGate()
    candidate = ChangeCandidate(
        change_type=ChangeType.CONTEXT_POLICY,
        target="context-policy:2",
        before={"version": "1"},
        after={"version": "2"},
        risk=RiskLevel.HIGH,
        asset_scope=AssetScope.PROJECT,
        project_id="project-1",
        affected_tenants=("tenant-a",),
    )
    report = EvaluationReport.from_checks(
        candidate.candidate_id,
        [
            EvaluationCheck(name="behavior", passed=True),
            EvaluationCheck(name="scope_boundary", passed=True),
            EvaluationCheck(name="tenant_isolation", passed=True),
        ],
    )

    decision = gate.admit(
        candidate,
        evaluation=report,
        rollback=RollbackManifest(
            candidate_id=candidate.candidate_id,
            snapshot={"version": "1"},
        ),
        approval=ChangeApproval(approved=True, actor="operator"),
        governance_decision=governance_for_change(candidate),
    )

    assert decision.status is AdmissionStatus.REJECTED
    assert "context_bloat" in decision.reason
    assert "cost_regression" in decision.reason
