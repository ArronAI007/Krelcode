"""Pure confidence assessment and deterministic confidence-gate policy.

Confidence is an advisory, calibrated signal for semantic decisions only.  It
never becomes a safety authority: approval, sandbox, permission, egress,
side-effect, acceptance and repair-validation controls remain deterministic.
"""

from __future__ import annotations

import re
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


_UNCERTAINTY_RE = re.compile(
    r"(?i)\b(?:maybe|perhaps|probably|might|unsure|not\s+sure|guess|unclear)\b"
    r"|不确定|猜测|大概|也许")


def _context_int(context: Mapping[str, object], key: str) -> int:
    try:
        return max(0, int(str(context.get(key) or 0)))
    except (TypeError, ValueError):
        return 0


def assess_semantic_node(
    node: str,
    context: Mapping[str, object],
) -> ConfidenceAssessment | None:
    """Deterministic production assessor for semantic confidence nodes.

    It intentionally returns None when a node is not applicable to the current
    call (for example model_response during a tool preflight), so absent nodes
    are skipped instead of being marked unknown and blocking normal turns.
    """
    name = str(node or "").strip()
    if name not in SEMANTIC_NODES or name == "task_classification":
        return None
    step = _context_int(context, "step")
    subject = f"step:{step}"
    if name == "model_response":
        if not bool(context.get("has_llm_turn")):
            return None
        content = str(context.get("content") or "").strip()
        if not content:
            score = 0.20
            reason = "empty model response"
        else:
            score = 0.88
            if _UNCERTAINTY_RE.search(content):
                score -= 0.35
                reason = "uncertainty marker in response"
            else:
                reason = "grounded response shape"
            if _context_int(context, "tool_evidence_count") > 0:
                score += 0.03
            if len(content) < 8:
                score = min(score, 0.82)
            fact_high_risk = _context_int(
                context, "fact_claims_high_risk_missing")
            fact_missing = _context_int(context, "fact_claims_missing")
            fact_opposed = _context_int(context, "fact_claims_opposed")
            if fact_high_risk:
                score = min(score, 0.35)
                reason = "high-risk claim lacks supporting evidence"
            elif fact_missing or fact_opposed:
                score = min(score, 0.68)
                reason = "fact claims missing or opposed by evidence"
        return ConfidenceAssessment(
            node=name,
            score=max(0.0, min(1.0, score)),
            method="deterministic-calibrated-v1",
            calibrated=True,
            subject_id=subject,
            evidence_refs=("response.content", "history.tool_evidence"),
            metadata={
                "reason": reason,
                "has_tool_calls": bool(context.get("has_tool_calls")),
                "tool_evidence_count": _context_int(
                    context, "tool_evidence_count"),
                "content_chars": len(content),
            },
        )
    if name == "plan":
        if not bool(context.get("has_llm_turn")):
            return None
        if not bool(context.get("plan_present")):
            return None
        nodes = _context_int(context, "plan_nodes")
        if nodes <= 0:
            return None
        completed = _context_int(context, "plan_completed")
        blocked = _context_int(context, "plan_blocked")
        if blocked > 0:
            score = 0.55
            reason = "plan has blocked/failed nodes"
        elif completed >= nodes:
            score = 0.90
            reason = "all plan nodes completed"
        else:
            score = 0.82
            reason = "plan in progress"
        return ConfidenceAssessment(
            node=name,
            score=score,
            method="deterministic-calibrated-v1",
            calibrated=True,
            subject_id=subject,
            evidence_refs=("plan_control.nodes",),
            metadata={
                "reason": reason,
                "plan_nodes": nodes,
                "plan_completed": completed,
                "plan_blocked": blocked,
            },
        )
    if name == "tool_selection":
        if not bool(context.get("tool_call_present")):
            return None
        tool_name = str(context.get("tool_name") or "")
        if not tool_name:
            score, reason = 0.25, "missing tool name"
        elif not bool(context.get("tool_known")):
            score, reason = 0.35, "tool not present in turn tool pool"
        elif not bool(context.get("tool_executable")):
            score, reason = 0.68, "tool not loaded/advertised for execution"
        else:
            score, reason = 0.92, "tool is known and executable"
            if _context_int(context, "tool_call_count") > 4:
                score -= 0.08
                reason = "large tool batch"
        return ConfidenceAssessment(
            node=name,
            score=score,
            method="deterministic-calibrated-v1",
            calibrated=True,
            subject_id=tool_name or subject,
            evidence_refs=("tool_pool.descriptor", "tool_pool.executable"),
            metadata={
                "reason": reason,
                "tool_known": bool(context.get("tool_known")),
                "tool_executable": bool(context.get("tool_executable")),
                "tool_call_count": _context_int(context, "tool_call_count"),
            },
        )
    if name == "tool_arguments":
        if not bool(context.get("tool_call_present")):
            return None
        tool_name = str(context.get("tool_name") or subject)
        if not bool(context.get("arguments_valid")):
            score, reason = 0.25, "arguments are not valid JSON object"
        elif _context_int(context, "validation_error_count") > 0:
            score, reason = 0.35, "arguments fail JSON schema validation"
        else:
            score, reason = 0.97, "arguments satisfy tool schema"
            if _context_int(context, "argument_count") > 32:
                score -= 0.05
                reason = "large argument payload"
        return ConfidenceAssessment(
            node=name,
            score=score,
            method="deterministic-calibrated-v1",
            calibrated=True,
            subject_id=tool_name,
            evidence_refs=("tool_call.arguments", "tool_schema.validation"),
            metadata={
                "reason": reason,
                "argument_count": _context_int(context, "argument_count"),
                "validation_error_count": _context_int(
                    context, "validation_error_count"),
            },
        )
    return None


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
    "assess_semantic_node",
    "assess_task_classification",
    "evaluate_confidence_gate",
    "validate_confidence_thresholds",
]
