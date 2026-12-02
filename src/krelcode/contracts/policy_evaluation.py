"""Explainable policy evaluation traces for gateway decisions."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class PolicyEvaluationStage(str, Enum):
    AUTHENTICATION = "authentication"
    AUTHORITY = "authority"
    BUDGET = "budget"
    APPROVAL = "approval"
    EXECUTION = "execution"


@dataclass(frozen=True)
class PolicyEvaluationStep:
    stage: PolicyEvaluationStage | str
    decision: str
    reason: str = ""
    policy_id: str = ""
    policy_version: str = ""
    policy_digest: str = ""
    matched_rule_ids: tuple[str, ...] = ()
    subject_digest: str = ""
    resource: str = ""
    action: str = ""
    reservation_id: str = ""
    approval_case_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "stage", PolicyEvaluationStage(self.stage))
        for name in (
            "decision",
            "reason",
            "policy_id",
            "policy_version",
            "policy_digest",
            "subject_digest",
            "resource",
            "action",
            "reservation_id",
            "approval_case_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "matched_rule_ids",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.matched_rule_ids
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "stage": PolicyEvaluationStage(self.stage).value,
            "decision": self.decision,
            "reason": self.reason,
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "policy_digest": self.policy_digest,
            "matched_rule_ids": list(self.matched_rule_ids),
            "subject_digest": self.subject_digest,
            "resource": self.resource,
            "action": self.action,
            "reservation_id": self.reservation_id,
            "approval_case_id": self.approval_case_id,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class PolicyEvaluationTrace:
    trace_id: str
    steps: tuple[PolicyEvaluationStep, ...] = ()
    final_decision: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "trace_id", str(self.trace_id or "").strip())
        if not self.trace_id:
            raise ValueError("PolicyEvaluationTrace.trace_id 不能为空")
        object.__setattr__(self, "steps", tuple(self.steps))
        object.__setattr__(
            self,
            "final_decision",
            str(
                self.final_decision
                or (self.steps[-1].decision if self.steps else "unknown")
            ),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "trace_id": self.trace_id,
            "final_decision": self.final_decision,
            "steps": [item.to_dict() for item in self.steps],
        }


__all__ = [
    "PolicyEvaluationStage",
    "PolicyEvaluationStep",
    "PolicyEvaluationTrace",
]
