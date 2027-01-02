"""Pure confidence assessment and deterministic confidence-gate policy.

Confidence is an advisory, calibrated signal for semantic decisions only.  It
never becomes a safety authority: approval, sandbox, permission, egress,
side-effect, acceptance and repair-validation controls remain deterministic.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping, Optional, Sequence

CONFIDENCE_SCHEMA = "confidence-assessment-v1"
CONFIDENCE_GATE_SCHEMA = "confidence-gate-decision-v1"

CONTROL_NODES = frozenset({
    "approval", "permission", "sandbox", "egress", "side_effect",
    "acceptance", "repair_validation",
})
SEMANTIC_NODES = frozenset({
    "task_classification", "context_selection", "model_response", "plan",
    "tool_selection", "tool_arguments", "memory_candidate", "judge",
})
ALLOWED_CONFIDENCE_NODES = SEMANTIC_NODES
DEFAULT_CONFIDENCE_THRESHOLDS: Mapping[str, float] = MappingProxyType({
    "task_classification": 0.70,
    "context_selection": 0.65,
    "model_response": 0.75,
    "plan": 0.75,
    "tool_selection": 0.80,
    "tool_arguments": 0.85,
    "memory_candidate": 0.70,
})
DEFAULT_IRREVERSIBLE_THRESHOLD = 0.95
_CLASSIFICATION_SCORES = {"high": 0.90, "medium": 0.65, "low": 0.30}


@dataclass(frozen=True)
class ConfidenceAssessment:
    node: str
    score: Optional[float]
    method: str = "unknown"
    calibrated: bool = False
    subject_id: str = ""
    evidence_refs: tuple[str, ...] = ()
    side_effect_state: str = ""
    reversibility: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        node = str(self.node or "").strip()
        if node not in ALLOWED_CONFIDENCE_NODES:
            raise ValueError(
                f"confidence node 不在语义白名单（控制节点不接受概率置信度）: {node}")
        object.__setattr__(self, "node", node)
        score = self.score
        if score is not None:
            try:
                numeric = float(str(score))
            except (TypeError, ValueError) as exc:
                raise ValueError("confidence score 必须是 0..1 数值") from exc
            if not 0.0 <= numeric <= 1.0:
                raise ValueError("confidence score 必须在 0..1 之间")
            score = round(numeric, 4)
        object.__setattr__(self, "score", score)
        object.__setattr__(self, "method", str(self.method or "unknown").strip() or "unknown")
        object.__setattr__(self, "calibrated", bool(self.calibrated))
        object.__setattr__(self, "subject_id", str(self.subject_id or "").strip())
        object.__setattr__(self, "evidence_refs", tuple(dict.fromkeys(
            str(item) for item in self.evidence_refs if str(item))))
        effect = str(self.side_effect_state or "").strip().lower()
        if effect not in {"", "none", "pending", "committed", "unknown"}:
            raise ValueError(f"未知 side_effect_state: {self.side_effect_state}")
        object.__setattr__(self, "side_effect_state", effect)
        reversal = str(self.reversibility or "").strip().lower()
        if reversal not in {"", "reversible", "compensable", "irreversible"}:
            raise ValueError(f"未知 reversibility: {self.reversibility}")
        object.__setattr__(self, "reversibility", reversal)
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    def level(self, threshold: float) -> str:
        if self.score is None:
            return "unknown"
        if not self.calibrated:
            return "uncalibrated"
        return "high" if self.score >= threshold else "low"

    def to_record(self) -> dict[str, object]:
        return {
            "schema": CONFIDENCE_SCHEMA, "node": self.node,
            "subject_id": self.subject_id, "score": self.score,
            "method": self.method, "calibrated": self.calibrated,
            "evidence_refs": list(self.evidence_refs),
            "side_effect_state": self.side_effect_state,
            "reversibility": self.reversibility,
            "metadata": dict(self.metadata),
            "provenance": {"authoritative": False, "derived": True, "lossy": True},
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ConfidenceAssessment":
        refs = raw.get("evidence_refs")
        meta = raw.get("metadata")
        score_raw = raw.get("score")
        score = float(str(score_raw)) if score_raw is not None else None
        reversal = str(raw.get("reversibility") or "").strip().lower()
        if not reversal and raw.get("irreversible") is True:
            reversal = "irreversible"
        return cls(
            node=str(raw.get("node") or ""), score=score,
            method=str(raw.get("method") or "unknown"),
            calibrated=bool(raw.get("calibrated", False)),
            subject_id=str(raw.get("subject_id") or ""),
            evidence_refs=tuple(str(item) for item in refs) if isinstance(refs, (list, tuple)) else (),
            side_effect_state=str(raw.get("side_effect_state") or ""),
            reversibility=reversal,
            metadata=dict(meta) if isinstance(meta, Mapping) else {},
        )


def assess_task_classification(classification_confidence: str, *, task_type: str = "") -> ConfidenceAssessment:
    """Map existing workflow confidence labels to an advisory assessment."""
    label = str(classification_confidence or "low").strip().lower()
    score = _CLASSIFICATION_SCORES.get(label, 0.30)
    return ConfidenceAssessment(
        node="task_classification", score=score, method="heuristic",
        calibrated=False, subject_id=str(task_type or ""),
        evidence_refs=("workflows.classify",),
        metadata={"classification_confidence": label},
    )


@dataclass(frozen=True)
class ConfidenceGateDecision:
    node: str
    action: str  # continue | wait_human | reconcile
    blocked: bool
    reason: str
    score: Optional[float] = None
    threshold: Optional[float] = None
    fallback_allowed: bool = True
    allowed_resolutions: tuple[str, ...] = ()
    assessment: ConfidenceAssessment | None = None

    def to_record(self) -> dict[str, object]:
        return {
            "schema": CONFIDENCE_GATE_SCHEMA, "node": self.node,
            "action": self.action, "blocked": self.blocked,
            "reason": self.reason, "score": self.score,
            "threshold": self.threshold, "fallback_allowed": self.fallback_allowed,
            "allowed_resolutions": list(self.allowed_resolutions),
            "assessment": self.assessment.to_record() if self.assessment is not None else None,
        }


def validate_confidence_thresholds(
    thresholds: Mapping[str, float],
) -> dict[str, float]:
    output: dict[str, float] = {}
    for key, value in thresholds.items():
        node = str(key or "").strip()
        if node in CONTROL_NODES or node not in ALLOWED_CONFIDENCE_NODES:
            raise ValueError(f"不允许为控制节点或未知节点配置置信度阈值: {node}")
        numeric = float(str(value))
        if not 0.0 <= numeric <= 1.0:
            raise ValueError(f"置信度阈值必须在 0..1 之间: {node}={value}")
        output[node] = round(numeric, 4)
    return output


def evaluate_confidence_gate(
    node: str,
    assessment: Optional[ConfidenceAssessment],
    *,
    thresholds: Mapping[str, float],
    require_calibrated: bool = True,
    fail_closed_unknown: bool = True,
    fallback_allowed: bool = True,
    threshold_override: Optional[float] = None,
    irreversible_threshold: float = DEFAULT_IRREVERSIBLE_THRESHOLD,
) -> ConfidenceGateDecision:
    """Evaluate one semantic node; returns continue or deterministic block."""
    target = str(node or "").strip()
    if target in CONTROL_NODES:
        return ConfidenceGateDecision(
            target, "continue", False,
            "control node is deterministic and not gated by confidence",
            fallback_allowed=False)
    threshold = threshold_override if threshold_override is not None else thresholds.get(target)
    if threshold is None:
        return ConfidenceGateDecision(target, "continue", False, "node not gated",
                                      fallback_allowed=False)
    if assessment is not None and assessment.reversibility == "irreversible":
        threshold = max(threshold, float(irreversible_threshold))
    if assessment is None or assessment.score is None:
        if fail_closed_unknown:
            return _wait(target, assessment, None, threshold,
                         "confidence missing or unknown", fallback_allowed)
        return ConfidenceGateDecision(target, "continue", False, "confidence unknown allowed",
                                      threshold=threshold, assessment=assessment,
                                      fallback_allowed=False)
    if assessment.side_effect_state in {"committed", "unknown"}:
        return _wait(target, assessment, threshold, threshold,
                     f"side_effect_state={assessment.side_effect_state} requires human reconciliation",
                     False, action="reconcile",
                     resolutions=("reconcile", "approve_once", "abort"))
    if require_calibrated and not assessment.calibrated:
        return _wait(target, assessment, threshold, threshold,
                     "confidence is uncalibrated", fallback_allowed)
    if assessment.score < threshold:
        suffix = " (irreversible)" if assessment.reversibility == "irreversible" else ""
        return _wait(target, assessment, threshold, threshold,
                     f"confidence {assessment.score:.3f} < threshold {threshold:.3f}{suffix}",
                     fallback_allowed)
    return ConfidenceGateDecision(target, "continue", False, "confidence above threshold",
                                  score=assessment.score, threshold=threshold,
                                  assessment=assessment, fallback_allowed=False)


def _wait(
    node: str, assessment: Optional[ConfidenceAssessment], score: Optional[float],
    threshold: float, reason: str, fallback_allowed: bool, *,
    action: str = "wait_human",
    resolutions: Sequence[str] = ("approve_once", "fallback", "rollback", "abort"),
) -> ConfidenceGateDecision:
    return ConfidenceGateDecision(
        node=node, action=action, blocked=True, reason=reason,
        score=score, threshold=threshold, fallback_allowed=fallback_allowed,
        allowed_resolutions=tuple(resolutions), assessment=assessment)


__all__ = [
    "ALLOWED_CONFIDENCE_NODES",
    "CONFIDENCE_GATE_SCHEMA",
    "CONFIDENCE_SCHEMA",
    "CONTROL_NODES",
    "ConfidenceAssessment",
    "ConfidenceGateDecision",
    "DEFAULT_CONFIDENCE_THRESHOLDS",
    "DEFAULT_IRREVERSIBLE_THRESHOLD",
    "SEMANTIC_NODES",
    "assess_task_classification",
    "evaluate_confidence_gate",
    "validate_confidence_thresholds",
]
