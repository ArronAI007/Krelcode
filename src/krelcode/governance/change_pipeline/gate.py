"""Universal runtime admission gate for hot changes."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Mapping, Optional

from ...contracts.application import RiskLevel
from ...contracts.change_admission import (
    AdmissionDecision,
    AdmissionPolicy,
    AdmissionStatus,
    ChangeApproval,
    ChangeCandidate,
    ChangeType,
    EvaluationReport,
    RollbackManifest,
)
from ...contracts.governance import (
    GovernanceDecision,
)


_RISK_RANK = {
    RiskLevel.LOW: 0,
    RiskLevel.MEDIUM: 1,
    RiskLevel.HIGH: 2,
    RiskLevel.CRITICAL: 3,
}

_GATEWAY_REGRESSION_CHECKS = (
    "protocol_compatibility",
    "tool_call_compatibility",
    "quality_regression",
    "cost_regression",
    "ttft_p95_regression",
    "stream_error_regression",
    "fallback_path",
    "routing_replay",
    "budget_exhaustion_path",
    "auth_policy_denial",
)

DEFAULT_ADMISSION_POLICIES: Mapping[ChangeType, AdmissionPolicy] = {
    ChangeType.PROMPT: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.HIGH,
        require_rollback_at=RiskLevel.HIGH,
    ),
    ChangeType.PLUGIN: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.MEDIUM,
        require_rollback_at=RiskLevel.MEDIUM,
    ),
    ChangeType.SKILL: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.HIGH,
        require_rollback_at=RiskLevel.MEDIUM,
        require_scope_evaluation=True,
        required_checks=("skill_misselection", "cost_regression"),
    ),
    ChangeType.MEMORY: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.MEDIUM,
        require_rollback_at=RiskLevel.MEDIUM,
        require_scope_evaluation=True,
        required_checks=("unsafe_memory_write",),
    ),
    ChangeType.KNOWLEDGE: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.HIGH,
        require_rollback_at=RiskLevel.HIGH,
        require_scope_evaluation=True,
        required_checks=("citation_accuracy",),
    ),
    ChangeType.CONTEXT_POLICY: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.HIGH,
        require_rollback_at=RiskLevel.HIGH,
        require_scope_evaluation=True,
        required_checks=("context_bloat", "cost_regression"),
    ),
    ChangeType.ARTIFACT: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.MEDIUM,
        require_rollback_at=RiskLevel.MEDIUM,
        require_scope_evaluation=True,
        required_checks=("reference_integrity",),
    ),
    ChangeType.AGENT_DEFINITION: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.MEDIUM,
        require_rollback_at=RiskLevel.MEDIUM,
    ),
    ChangeType.MODEL_PROFILE: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.HIGH,
        require_rollback_at=RiskLevel.MEDIUM,
        required_checks=_GATEWAY_REGRESSION_CHECKS,
    ),
    ChangeType.MODEL_PROFILE_OVERRIDE: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.HIGH,
        require_rollback_at=RiskLevel.MEDIUM,
        required_checks=(
            "provider_policy",
            "prompt_profile_resolution",
        ),
    ),
    ChangeType.GATEWAY_ROUTE_POLICY: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.HIGH,
        require_rollback_at=RiskLevel.HIGH,
        required_checks=_GATEWAY_REGRESSION_CHECKS,
    ),
    ChangeType.GATEWAY_BUDGET_POLICY: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.HIGH,
        require_rollback_at=RiskLevel.MEDIUM,
        required_checks=(
            "quality_regression",
            "cost_regression",
            "fallback_path",
            "budget_exhaustion_path",
            "auth_policy_denial",
        ),
    ),
    ChangeType.TOOL_CATALOG: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.HIGH,
        require_rollback_at=RiskLevel.HIGH,
        required_checks=(
            "protocol_compatibility",
            "tool_call_compatibility",
            "quality_regression",
            "cost_regression",
            "auth_policy_denial",
        ),
    ),
    ChangeType.MCP_SERVER: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.HIGH,
        require_rollback_at=RiskLevel.HIGH,
        required_checks=(
            "protocol_compatibility",
            "tool_call_compatibility",
            "quality_regression",
            "stream_error_regression",
            "fallback_path",
            "auth_policy_denial",
        ),
    ),
    ChangeType.MEMORY_MIGRATION: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.MEDIUM,
        require_rollback_at=RiskLevel.MEDIUM,
    ),
    ChangeType.AUTO_DREAM: AdmissionPolicy(
        require_evaluation=True,
        require_approval_at=RiskLevel.MEDIUM,
        require_rollback_at=RiskLevel.MEDIUM,
    ),
}


class DefaultAdmissionGate:
    """Apply one admission lifecycle with per-change-type policies."""

    def __init__(
        self,
        policies: Optional[Mapping[ChangeType, AdmissionPolicy]] = None,
    ) -> None:
        self.policies = {
            **DEFAULT_ADMISSION_POLICIES,
            **dict(policies or {}),
        }

    def admit(
        self,
        candidate: ChangeCandidate,
        *,
        evaluation: Optional[EvaluationReport] = None,
        approval: Optional[ChangeApproval] = None,
        rollback: Optional[RollbackManifest] = None,
        policy_version: str = "",
        audit: Optional[Mapping[str, object]] = None,
        governance_decision: GovernanceDecision,
    ) -> AdmissionDecision:
        policy = self.policies[candidate.change_type]
        governance = governance_decision

        def decide(
            status: AdmissionStatus,
            item: ChangeCandidate,
            reason: str,
            *,
            policy_version: str,
            evaluation: Optional[EvaluationReport],
            rollback: Optional[RollbackManifest],
            approval: Optional[ChangeApproval],
            audit: Optional[Mapping[str, object]],
        ) -> AdmissionDecision:
            return self._decision(
                status,
                item,
                reason,
                governance_decision=governance,
                policy_version=policy_version,
                evaluation=evaluation,
                rollback=rollback,
                approval=approval,
                audit=audit,
            )
        failed_evidence = [
            item for item in candidate.evidence if not item.passed]
        if failed_evidence:
            return decide(
                AdmissionStatus.REJECTED,
                candidate,
                "候选变更包含失败证据: " + ", ".join(
                    item.kind or item.source for item in failed_evidence),
                policy_version=policy_version,
                evaluation=evaluation,
                rollback=rollback,
                approval=approval,
                audit=audit,
            )
        if candidate.expires_at > 0 and candidate.expires_at <= time.time():
            return decide(
                AdmissionStatus.REJECTED,
                candidate,
                "候选变更已过期",
                policy_version=policy_version,
                evaluation=evaluation,
                rollback=rollback,
                approval=approval,
                audit=audit,
            )
        scope_issues = candidate.scope_identity_issues()
        if scope_issues:
            return decide(
                AdmissionStatus.REJECTED,
                candidate,
                "资产作用域治理校验失败: " + ", ".join(scope_issues),
                policy_version=policy_version,
                evaluation=evaluation,
                rollback=rollback,
                approval=approval,
                audit=audit,
            )
        if policy.require_evaluation:
            if evaluation is None:
                return decide(
                    AdmissionStatus.REJECTED,
                    candidate,
                    "缺少 EvaluationReport",
                    policy_version=policy_version,
                    evaluation=evaluation,
                    rollback=rollback,
                    approval=approval,
                    audit=audit,
                )
            if evaluation.candidate_id != candidate.candidate_id:
                return decide(
                    AdmissionStatus.REJECTED,
                    candidate,
                    "EvaluationReport 与候选变更不匹配",
                    policy_version=policy_version,
                    evaluation=evaluation,
                    rollback=rollback,
                    approval=approval,
                    audit=audit,
                )
            if not evaluation.passed:
                return decide(
                    AdmissionStatus.REJECTED,
                    candidate,
                    "评估未通过",
                    policy_version=policy_version,
                    evaluation=evaluation,
                    rollback=rollback,
                    approval=approval,
                    audit=audit,
                )
            required_checks = tuple(policy.required_checks)
            if policy.require_scope_evaluation and candidate.asset_scope is not None:
                required_checks = (
                    *required_checks,
                    "scope_boundary",
                    "tenant_isolation",
                )
            checks = {
                check.name.rsplit(":", 1)[-1]: check
                for check in evaluation.checks
            }
            missing_checks = [
                name for name in required_checks if name not in checks]
            failed_checks = [
                name for name in required_checks
                if name in checks and not checks[name].passed
            ]
            if missing_checks or failed_checks:
                return decide(
                    AdmissionStatus.REJECTED,
                    candidate,
                    "资产反退化评估缺少或未通过检查: "
                    + ", ".join((*missing_checks, *failed_checks)),
                    policy_version=policy_version,
                    evaluation=evaluation,
                    rollback=rollback,
                    approval=approval,
                    audit=audit,
                )
        if _risk_at_least(candidate.risk, policy.require_rollback_at):
            if rollback is None:
                return decide(
                    AdmissionStatus.REJECTED,
                    candidate,
                    "高风险变更缺少 RollbackManifest",
                    policy_version=policy_version,
                    evaluation=evaluation,
                    rollback=rollback,
                    approval=approval,
                    audit=audit,
                )
            if rollback.candidate_id != candidate.candidate_id:
                return decide(
                    AdmissionStatus.REJECTED,
                    candidate,
                    "RollbackManifest 与候选变更不匹配",
                    policy_version=policy_version,
                    evaluation=evaluation,
                    rollback=rollback,
                    approval=approval,
                    audit=audit,
                )
        if _risk_at_least(candidate.risk, policy.require_approval_at):
            if approval is None:
                return decide(
                    AdmissionStatus.PENDING_APPROVAL,
                    candidate,
                    "变更需要人工审批",
                    policy_version=policy_version,
                    evaluation=evaluation,
                    rollback=rollback,
                    approval=approval,
                    audit=audit,
                )
            if not approval.approved:
                return decide(
                    AdmissionStatus.REJECTED,
                    candidate,
                    approval.reason or "审批被拒绝",
                    policy_version=policy_version,
                    evaluation=evaluation,
                    rollback=rollback,
                    approval=approval,
                    audit=audit,
                )
        return decide(
            AdmissionStatus.ADMITTED,
            candidate,
            "",
            policy_version=policy_version,
            evaluation=evaluation,
            rollback=rollback,
            approval=approval,
            audit=audit,
        )

    def _decision(
        self,
        status: AdmissionStatus,
        candidate: ChangeCandidate,
        reason: str,
        *,
        policy_version: str,
        evaluation: Optional[EvaluationReport],
        rollback: Optional[RollbackManifest],
        approval: Optional[ChangeApproval],
        audit: Optional[Mapping[str, object]],
        governance_decision: GovernanceDecision,
    ) -> AdmissionDecision:
        release_id = ""
        if status is AdmissionStatus.ADMITTED:
            release_id = "admission-" + _hash({
                "candidate": candidate.candidate_hash,
                "evaluation": (
                    {
                        "passed": evaluation.passed,
                        "score": evaluation.score,
                    }
                    if evaluation is not None else None
                ),
                "approval": (
                    {
                        "actor": approval.actor,
                        "scope": approval.scope,
                    }
                    if approval is not None else None
                ),
                "rollback": (
                    dict(rollback.snapshot)
                    if rollback is not None else None
                ),
                "policy_version": policy_version,
            })[:20]
        return AdmissionDecision(
            status=status,
            candidate_id=candidate.candidate_id,
            reason=reason,
            release_id=release_id,
            policy_version=policy_version,
            evaluation=evaluation,
            rollback=rollback,
            approval=approval,
            governance_decision=governance_decision,
            security_decision=governance_decision.security_decision,
            audit={
                "change_type": candidate.change_type.value,
                "target": candidate.target,
                "risk": candidate.risk.value,
                **dict(audit or {}),
            },
        )


AdmissionGate = DefaultAdmissionGate


def _risk_at_least(value: RiskLevel, minimum: RiskLevel) -> bool:
    return _RISK_RANK[value] >= _RISK_RANK[minimum]


def _hash(value: object) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


__all__ = [
    "AdmissionGate",
    "DEFAULT_ADMISSION_POLICIES",
    "DefaultAdmissionGate",
]
