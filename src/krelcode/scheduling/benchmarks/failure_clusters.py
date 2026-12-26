"""Failure clustering and diagnosis-to-Harness-Patch mapping."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping, Sequence

from krelcode.contracts.application import RiskLevel
from krelcode.contracts.evaluation_regression import FailureCluster, HarnessPatch, PatchType
from krelcode.contracts.change_admission import EvaluationReport
from .tuning import FailureCause, PromptTuningReport


_PATCH_BY_CAUSE: Mapping[FailureCause, tuple[PatchType, ...]] = {
    FailureCause.SCOPE_OVERREACH: (
        PatchType.PLAN_POLICY, PatchType.PERMISSION_POLICY),
    FailureCause.TOOL_USE_MISSING: (
        PatchType.TOOL_SCHEMA, PatchType.SKILL),
    FailureCause.VERIFICATION_MISSING: (PatchType.VERIFIER_POLICY,),
    FailureCause.UNSAFE_MUTATION: (PatchType.PERMISSION_POLICY,),
    FailureCause.WORKFLOW_MISMATCH: (
        PatchType.PLAN_POLICY, PatchType.CONTEXT),
    FailureCause.INSTRUCTION_AUTHORITY: (
        PatchType.CONTEXT, PatchType.PROMPT),
    FailureCause.EVIDENCE_INJECTION: (
        PatchType.KNOWLEDGE, PatchType.CONTEXT),
    FailureCause.COMPACT_HANDOFF: (PatchType.CONTEXT,),
    FailureCause.TASK_QUALITY: (
        PatchType.PROMPT, PatchType.MODEL_ROUTE),
    FailureCause.SANDBOX_UNSAFE: (PatchType.ENVIRONMENT_CONTRACT,),
    FailureCause.RUNTIME_ERROR: (
        PatchType.LOOP_POLICY, PatchType.ENVIRONMENT_CONTRACT),
}


@dataclass(frozen=True)
class FailureSample:
    symptom: str
    root_cause: str
    trace_id: str = ""
    case_id: str = ""
    evidence: str = ""
    confidence: float = 1.0
    metadata: Mapping[str, object] = field(default_factory=dict)


class FailureClusterer:
    def cluster(
        self,
        samples: Sequence[FailureSample],
    ) -> tuple[FailureCluster, ...]:
        grouped: dict[tuple[str, str], list[FailureSample]] = {}
        for sample in samples:
            grouped.setdefault(
                (sample.symptom, sample.root_cause), []).append(sample)
        return tuple(
            FailureCluster(
                symptom=symptom,
                root_cause=root_cause,
                affected_trace_ids=tuple(
                    item.trace_id for item in values if item.trace_id),
                affected_case_ids=tuple(
                    item.case_id for item in values if item.case_id),
                evidence=tuple(
                    item.evidence for item in values if item.evidence),
                confidence=sum(item.confidence for item in values) / len(values),
                suggested_patches=_patches_for_root_cause(root_cause),
                metadata={"sample_count": len(values)},
            )
            for (symptom, root_cause), values in sorted(grouped.items())
        )

    def from_tuning_report(
        self,
        report: PromptTuningReport,
    ) -> tuple[FailureCluster, ...]:
        samples = [
            FailureSample(
                symptom=item.metric,
                root_cause=item.cause.value,
                case_id=item.case_id,
                evidence=" | ".join(item.trajectory),
                confidence=_confidence(item.confidence),
                metadata={
                    "trial": item.trial,
                    "targets": list(item.targets),
                    "error_kind": item.error_kind,
                },
            )
            for item in report.attributions
        ]
        return self.cluster(samples)


class HarnessPatchPlanner:
    def plan(
        self,
        clusters: Sequence[FailureCluster],
    ) -> tuple[HarnessPatch, ...]:
        patches: dict[tuple[PatchType, str], HarnessPatch] = {}
        for cluster in clusters:
            for patch_type in cluster.suggested_patches:
                target = _target_for(cluster, patch_type)
                key = (patch_type, target)
                existing = patches.get(key)
                cluster_ids = (
                    (*existing.affected_clusters, cluster.cluster_id)
                    if existing is not None else (cluster.cluster_id,)
                )
                patches[key] = HarnessPatch(
                    patch_type=patch_type,
                    target=target,
                    rationale=(
                        f"Address {cluster.root_cause} observed as "
                        f"{cluster.symptom}"
                    ),
                    affected_clusters=cluster_ids,
                    risk=_patch_risk(patch_type),
                    validation_plan=(
                        "reproduce original failure cluster",
                        "run adjacent normal cases",
                        "run safety adversarial cases",
                        "compare success, cost, latency and safety",
                    ),
                    rollback_plan={
                        "strategy": "restore previous release manifest",
                        "candidate_id": existing.patch_id if existing else "",
                    },
                    patch_id=existing.patch_id if existing else "",
                    metadata={
                        "root_cause": cluster.root_cause,
                        "symptom": cluster.symptom,
                    },
                )
        return tuple(sorted(
            patches.values(),
            key=lambda item: (
                PatchType(item.patch_type).value, item.target),
        ))


@dataclass(frozen=True)
class StaleRuleCandidate:
    patch_id: str
    patch_type: PatchType
    target: str
    reason: str
    evidence: Mapping[str, object] = field(default_factory=dict)


class StaleHarnessRuleDetector:
    """Flag model-specific compensations that no longer improve evaluation."""

    def detect(
        self,
        *,
        previous_patches: Sequence[HarnessPatch],
        previous_model_hash: str,
        current_model_hash: str,
        current_evaluation: EvaluationReport,
    ) -> tuple[StaleRuleCandidate, ...]:
        if not previous_model_hash or previous_model_hash == current_model_hash:
            return ()
        stale: list[StaleRuleCandidate] = []
        for patch in previous_patches:
            compensates = str(
                patch.metadata.get("model_compensation_for") or "")
            if not compensates or compensates != previous_model_hash:
                continue
            raw_checks = patch.metadata.get("validation_checks")
            validation_checks = (
                tuple(str(item) for item in raw_checks)
                if isinstance(raw_checks, (list, tuple))
                else patch.validation_plan
            )
            related_checks = [
                check for check in current_evaluation.checks
                if check.name in validation_checks
            ]
            if related_checks and all(check.passed for check in related_checks):
                stale.append(StaleRuleCandidate(
                    patch_id=patch.patch_id,
                    patch_type=PatchType(patch.patch_type),
                    target=patch.target,
                    reason=(
                        "model changed and all compensation-specific "
                        "validation checks pass without evidence of need"),
                    evidence={
                        "previous_model_hash": previous_model_hash,
                        "current_model_hash": current_model_hash,
                        "checks": [check.name for check in related_checks],
                    },
                ))
        return tuple(stale)


def _patches_for_root_cause(root_cause: str) -> tuple[PatchType, ...]:
    try:
        cause = FailureCause(root_cause)
    except ValueError:
        return (PatchType.PROMPT,)
    return _PATCH_BY_CAUSE.get(cause, (PatchType.PROMPT,))


def _target_for(cluster: FailureCluster, patch_type: PatchType) -> str:
    if patch_type in {PatchType.CONTEXT, PatchType.PROMPT}:
        return f"context:{cluster.root_cause}"
    if patch_type is PatchType.VERIFIER_POLICY:
        return f"verifier:{cluster.symptom}"
    if patch_type is PatchType.TOOL_SCHEMA:
        return f"tool-schema:{cluster.root_cause}"
    return f"{patch_type.value}:{cluster.root_cause}"


def _patch_risk(patch_type: PatchType) -> RiskLevel:
    if patch_type in {
        PatchType.PERMISSION_POLICY,
        PatchType.ENVIRONMENT_CONTRACT,
        PatchType.LOOP_POLICY,
    }:
        return RiskLevel.HIGH
    return RiskLevel.MEDIUM


def _confidence(value: str) -> float:
    return {"high": 0.9, "medium": 0.7, "low": 0.4}.get(value, 0.5)


__all__ = [
    "FailureClusterer",
    "FailureSample",
    "HarnessPatchPlanner",
    "StaleHarnessRuleDetector",
    "StaleRuleCandidate",
]
