"""Risk-aware verification levels and external verifier contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Tuple

from .acceptance import AcceptanceCheck, AcceptanceEvidence, AcceptanceStatus
from .application import ApplicationRequest, RiskLevel


class VerificationLevel(str, Enum):
    STRUCTURAL = "structural"
    ENVIRONMENT = "environment"
    DETERMINISTIC = "deterministic"
    INDEPENDENT_MODEL = "independent_model"
    HUMAN = "human"


@dataclass(frozen=True)
class VerificationPolicy:
    minimum_level: VerificationLevel | str
    required_levels: Tuple[VerificationLevel, ...] = ()
    require_independent_verifier: bool = False
    require_human_approval: bool = False
    reason: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "minimum_level", VerificationLevel(self.minimum_level))
        object.__setattr__(
            self,
            "required_levels",
            tuple(dict.fromkeys(
                VerificationLevel(item) for item in self.required_levels
            )),
        )
        object.__setattr__(
            self,
            "require_independent_verifier",
            bool(self.require_independent_verifier),
        )
        object.__setattr__(
            self,
            "require_human_approval",
            bool(self.require_human_approval),
        )
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @classmethod
    def for_request(
        cls,
        request: ApplicationRequest,
    ) -> "VerificationPolicy":
        risk = RiskLevel(request.risk.level)
        levels: list[VerificationLevel] = [VerificationLevel.STRUCTURAL]
        reason = f"risk={risk.value}"
        required_evidence = {
            item.casefold().replace("_", "-")
            for item in request.acceptance.required_evidence
        }
        if required_evidence.intersection({
            "tool-result", "test", "tests", "test-result",
        }):
            levels.append(VerificationLevel.ENVIRONMENT)
        if required_evidence.intersection({
            "test", "tests", "test-result",
        }):
            levels.append(VerificationLevel.DETERMINISTIC)
            reason += "; deterministic-test-evidence"
        independent = risk is RiskLevel.CRITICAL
        human = (
            risk is RiskLevel.CRITICAL
            or bool(request.risk.requires_approval)
        )
        if independent:
            levels.append(VerificationLevel.INDEPENDENT_MODEL)
        if human:
            levels.append(VerificationLevel.HUMAN)
        return cls(
            minimum_level=(
                VerificationLevel.HUMAN
                if human
                else VerificationLevel.INDEPENDENT_MODEL
                if independent
                else VerificationLevel.DETERMINISTIC
                if VerificationLevel.DETERMINISTIC in levels
                else VerificationLevel.ENVIRONMENT
                if VerificationLevel.ENVIRONMENT in levels
                else VerificationLevel.STRUCTURAL
            ),
            required_levels=tuple(levels),
            require_independent_verifier=independent,
            require_human_approval=human,
            reason=reason,
            metadata={
                "trigger": request.trigger.value,
                "risk_level": risk.value,
                "required_evidence": list(
                    request.acceptance.required_evidence),
            },
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "minimum_level": VerificationLevel(self.minimum_level).value,
            "required_levels": [
                VerificationLevel(item).value
                for item in self.required_levels
            ],
            "require_independent_verifier": (
                self.require_independent_verifier),
            "require_human_approval": self.require_human_approval,
            "reason": self.reason,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class VerificationRequest:
    turn_id: str
    level: VerificationLevel | str
    goal: str
    final_response: str
    checks: Tuple[AcceptanceCheck, ...] = ()
    evidence: Tuple[AcceptanceEvidence, ...] = ()
    policy: VerificationPolicy | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "turn_id", str(self.turn_id or "").strip())
        object.__setattr__(self, "level", VerificationLevel(self.level))
        object.__setattr__(self, "goal", str(self.goal or "").strip())
        object.__setattr__(
            self, "final_response", str(self.final_response or ""))
        object.__setattr__(self, "checks", tuple(self.checks))
        object.__setattr__(self, "evidence", tuple(self.evidence))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class VerificationResult:
    level: VerificationLevel | str
    verifier_id: str
    status: AcceptanceStatus | str
    reason: str = ""
    checks: Tuple[AcceptanceCheck, ...] = ()
    evidence: Tuple[AcceptanceEvidence, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "level", VerificationLevel(self.level))
        object.__setattr__(
            self, "verifier_id", str(self.verifier_id or "").strip())
        if not self.verifier_id:
            raise ValueError("VerificationResult.verifier_id 不能为空")
        object.__setattr__(
            self, "status", AcceptanceStatus(self.status))
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(self, "checks", tuple(self.checks))
        object.__setattr__(self, "evidence", tuple(self.evidence))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


class FactClaimType(str, Enum):
    FILE_PATH = "file_path"
    SYMBOL = "symbol"
    COMMAND = "command"
    COMMAND_RESULT = "command_result"
    TEST = "test"
    EXIT_CODE = "exit_code"
    MEMORY_FRESHNESS = "memory_freshness"
    TOOL_RESULT = "tool_result"
    STATEMENT = "statement"


class ClaimEvidenceStance(str, Enum):
    SUPPORT = "support"
    OPPOSE = "oppose"
    MISSING = "missing"


@dataclass(frozen=True)
class FactClaim:
    """One deterministic, content-light factual claim to be cross-checked."""

    claim_id: str
    claim_type: FactClaimType | str
    entities: Tuple[str, ...] = ()
    evidence_ids: Tuple[str, ...] = ()
    statement_digest: str = ""
    high_risk: bool = False
    source: str = "assistant"
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "claim_id", str(self.claim_id or "").strip())
        if not self.claim_id:
            raise ValueError("FactClaim.claim_id 不能为空")
        object.__setattr__(
            self, "claim_type", FactClaimType(self.claim_type))
        object.__setattr__(
            self, "entities",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.entities
                if str(item).strip())),
        )
        object.__setattr__(
            self, "evidence_ids",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.evidence_ids
                if str(item).strip())),
        )
        object.__setattr__(
            self, "statement_digest", str(self.statement_digest or "").strip())
        object.__setattr__(self, "high_risk", bool(self.high_risk))
        object.__setattr__(
            self, "source", str(self.source or "assistant").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "claim_id": self.claim_id,
            "claim_type": FactClaimType(self.claim_type).value,
            "entities": list(self.entities),
            "evidence_ids": list(self.evidence_ids),
            "statement_digest": self.statement_digest,
            "high_risk": self.high_risk,
            "source": self.source,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ClaimEvidence:
    """Evidence verdict for one FactClaim: support / oppose / missing IDs."""

    claim_id: str
    stance: ClaimEvidenceStance | str
    evidence_ids: Tuple[str, ...] = ()
    support_ids: Tuple[str, ...] = ()
    oppose_ids: Tuple[str, ...] = ()
    missing_ids: Tuple[str, ...] = ()
    reason: str = ""
    check_kind: str = "deterministic"
    high_risk: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "claim_id", str(self.claim_id or "").strip())
        if not self.claim_id:
            raise ValueError("ClaimEvidence.claim_id 不能为空")
        object.__setattr__(self, "stance", ClaimEvidenceStance(self.stance))
        for name in ("evidence_ids", "support_ids", "oppose_ids", "missing_ids"):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip() for item in getattr(self, name)
                    if str(item).strip())),
            )
        cited = tuple(dict.fromkeys((
            *self.evidence_ids, *self.support_ids,
            *self.oppose_ids, *self.missing_ids,
        )))
        object.__setattr__(self, "evidence_ids", cited)
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(
            self, "check_kind", str(self.check_kind or "deterministic").strip())
        object.__setattr__(self, "high_risk", bool(self.high_risk))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "claim_id": self.claim_id,
            "stance": ClaimEvidenceStance(self.stance).value,
            "evidence_ids": list(self.evidence_ids),
            "support_ids": list(self.support_ids),
            "oppose_ids": list(self.oppose_ids),
            "missing_ids": list(self.missing_ids),
            "reason": self.reason,
            "check_kind": self.check_kind,
            "high_risk": self.high_risk,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class FactClaimVerification:
    """Combined claim + deterministic evidence verdict."""

    claim: FactClaim
    evidence: ClaimEvidence

    @property
    def stance(self) -> ClaimEvidenceStance:
        return ClaimEvidenceStance(self.evidence.stance)

    @property
    def supported(self) -> bool:
        return self.stance is ClaimEvidenceStance.SUPPORT

    @property
    def opposed(self) -> bool:
        return self.stance is ClaimEvidenceStance.OPPOSE

    @property
    def missing(self) -> bool:
        return self.stance is ClaimEvidenceStance.MISSING

    @property
    def high_risk(self) -> bool:
        return bool(self.claim.high_risk or self.evidence.high_risk)

    @property
    def irreversible(self) -> bool:
        return bool(self.claim.metadata.get("irreversible"))

    @property
    def blocking(self) -> bool:
        return self.irreversible and not self.supported

    @property
    def needs_review(self) -> bool:
        return not self.supported

    def to_dict(self) -> dict[str, object]:
        return {
            "claim": self.claim.to_dict(),
            "evidence": self.evidence.to_dict(),
            "supported": self.supported,
            "opposed": self.opposed,
            "missing": self.missing,
            "high_risk": self.high_risk,
            "blocking": self.blocking,
            "needs_review": self.needs_review,
        }


class VerifierPort(Protocol):
    async def verify(
        self,
        request: VerificationRequest,
    ) -> VerificationResult: ...


__all__ = [
    "ClaimEvidence",
    "ClaimEvidenceStance",
    "FactClaim",
    "FactClaimType",
    "FactClaimVerification",
    "VerificationLevel",
    "VerificationPolicy",
    "VerificationRequest",
    "VerificationResult",
    "VerifierPort",
]
