"""Runtime acceptance-evaluation contracts."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Mapping, Optional, Protocol, Tuple

from .application import AcceptanceContract, ApplicationRequest
from krelcode.contracts.runtime_task import ArtifactIdentity

if TYPE_CHECKING:
    from .agent import AgentContract


class AcceptanceStatus(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    NEEDS_REVIEW = "needs_review"


@dataclass(frozen=True)
class AcceptanceEvidence:
    kind: str
    source: str
    passed: bool
    summary: str = ""
    artifact: ArtifactIdentity | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    deliverable_id: str = ""
    digest: str = ""
    observed_at: float = 0.0
    sequence: int = 0
    workspace_version: Mapping[str, object] = field(default_factory=dict)
    input_revision: str = ""
    scope: Tuple[str, ...] = ()
    fresh: bool = True
    freshness_reason: str = ""

    def __post_init__(self) -> None:
        for name in ("kind", "source", "summary"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "passed", bool(self.passed))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(
            self, "deliverable_id",
            str(self.deliverable_id or "").strip())
        object.__setattr__(self, "digest", str(self.digest or "").strip())
        object.__setattr__(
            self, "observed_at", max(0.0, float(self.observed_at)))
        object.__setattr__(self, "sequence", max(0, int(self.sequence)))
        object.__setattr__(
            self,
            "workspace_version",
            MappingProxyType(dict(self.workspace_version)),
        )
        object.__setattr__(
            self, "input_revision", str(self.input_revision or "").strip())
        object.__setattr__(self, "scope", tuple(
            str(item).strip() for item in self.scope if str(item).strip()))
        object.__setattr__(self, "fresh", bool(self.fresh))
        object.__setattr__(
            self,
            "freshness_reason",
            str(self.freshness_reason or "").strip(),
        )


@dataclass(frozen=True)
class AcceptanceCheck:
    criterion: str
    passed: bool
    reason: str = ""
    evidence: Tuple[AcceptanceEvidence, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "criterion", str(self.criterion or "").strip())
        object.__setattr__(self, "passed", bool(self.passed))
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(self, "evidence", tuple(self.evidence))


@dataclass(frozen=True)
class AcceptanceResult:
    status: AcceptanceStatus
    request_goal: str
    contract: AcceptanceContract
    checks: Tuple[AcceptanceCheck, ...] = ()
    evidence: Tuple[AcceptanceEvidence, ...] = ()
    reason: str = ""
    final_response_hash: str = ""
    human_review: Optional["HumanReviewSignature"] = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", AcceptanceStatus(self.status))
        object.__setattr__(
            self, "request_goal", str(self.request_goal or "").strip())
        object.__setattr__(self, "checks", tuple(self.checks))
        object.__setattr__(self, "evidence", tuple(self.evidence))
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(
            self, "final_response_hash",
            str(self.final_response_hash or "").strip())
        if self.human_review is not None and not isinstance(
            self.human_review, HumanReviewSignature
        ):
            raise TypeError("human_review 必须是 HumanReviewSignature")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def passed(self) -> bool:
        return self.status is AcceptanceStatus.PASSED

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status.value,
            "request_goal": self.request_goal,
            "criteria": list(self.contract.criteria),
            "required_evidence": list(self.contract.required_evidence),
            "checks": [
                {
                    "criterion": check.criterion,
                    "passed": check.passed,
                    "reason": check.reason,
                    "evidence_count": len(check.evidence),
                }
                for check in self.checks
            ],
            "evidence": [
                {
                    "kind": item.kind,
                    "source": item.source,
                    "passed": item.passed,
                    "summary": item.summary,
                    "deliverable_id": item.deliverable_id,
                    "digest": item.digest,
                    "artifact_id": (
                        item.artifact.artifact_id
                        if item.artifact is not None else ""),
                    "observed_at": item.observed_at,
                    "sequence": item.sequence,
                    "input_revision": item.input_revision,
                    "scope": list(item.scope),
                    "fresh": item.fresh,
                    "freshness_reason": item.freshness_reason,
                }
                for item in self.evidence
            ],
            "reason": self.reason,
            "final_response_hash": self.final_response_hash,
            "human_review": (
                self.human_review.to_dict()
                if self.human_review is not None else None),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class HumanReviewSignature:
    """Durable human approval bound to an acceptance result."""

    approver_id: str
    final_response_hash: str
    evidence_digest: str
    criteria: tuple[str, ...] = ()
    scope: str = "task"
    approved_at: float = field(default_factory=time.time)
    workspace_version: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "approver_id", "final_response_hash", "evidence_digest", "scope",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.approver_id:
            raise ValueError("HumanReviewSignature.approver_id 不能为空")
        object.__setattr__(
            self,
            "criteria",
            tuple(str(item) for item in self.criteria if str(item).strip()),
        )
        object.__setattr__(
            self, "approved_at", max(0.0, float(self.approved_at)))
        object.__setattr__(
            self,
            "workspace_version",
            MappingProxyType(dict(self.workspace_version)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @classmethod
    def from_result(
        cls,
        result: AcceptanceResult,
        *,
        approver_id: str,
        scope: str = "task",
        metadata: Mapping[str, object] | None = None,
    ) -> "HumanReviewSignature":
        evidence = [
            item.as_dict() if hasattr(item, "as_dict") else {
                "kind": item.kind,
                "source": item.source,
                "passed": item.passed,
                "digest": item.digest,
            }
            for item in result.evidence
        ]
        digest = hashlib.sha256(json.dumps(
            evidence,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()
        workspace_value = result.metadata.get("workspace_version")
        return cls(
            approver_id=approver_id,
            final_response_hash=result.final_response_hash,
            evidence_digest=digest,
            criteria=result.contract.criteria,
            scope=scope,
            workspace_version=(
                dict(workspace_value)
                if isinstance(workspace_value, Mapping) else {}),
            metadata=dict(metadata or {}),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "approver_id": self.approver_id,
            "final_response_hash": self.final_response_hash,
            "evidence_digest": self.evidence_digest,
            "criteria": list(self.criteria),
            "scope": self.scope,
            "approved_at": self.approved_at,
            "workspace_version": dict(self.workspace_version),
            "metadata": dict(self.metadata),
        }


class AcceptanceEvaluatorPort(Protocol):
    def evaluate(
        self,
        request: ApplicationRequest,
        final_response: str,
        evidence: Tuple[AcceptanceEvidence, ...],
        contract: Optional["AgentContract"] = None,
    ) -> AcceptanceResult: ...


__all__ = [
    "AcceptanceCheck",
    "AcceptanceEvaluatorPort",
    "AcceptanceEvidence",
    "AcceptanceResult",
    "AcceptanceStatus",
    "HumanReviewSignature",
]
