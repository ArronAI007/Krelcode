"""Risk-tiered Environment reuse decisions."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Mapping


def _text(value: object) -> str:
    return str(value or "").strip().lower()


class EnvironmentReuseRisk(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


@dataclass(frozen=True)
class EnvironmentReusePolicy:
    allow_low: bool = True
    allow_medium: bool = True
    allow_high: bool = False
    allow_critical: bool = False
    allow_sensitive_data: bool = False
    allow_network_enabled: bool = False
    allow_secret_bearing: bool = False
    require_cleanup_evidence_for_medium: bool = True

    def to_dict(self) -> dict[str, bool]:
        return {
            "allow_low": self.allow_low,
            "allow_medium": self.allow_medium,
            "allow_high": self.allow_high,
            "allow_critical": self.allow_critical,
            "allow_sensitive_data": self.allow_sensitive_data,
            "allow_network_enabled": self.allow_network_enabled,
            "allow_secret_bearing": self.allow_secret_bearing,
            "require_cleanup_evidence_for_medium": (
                self.require_cleanup_evidence_for_medium),
        }

    def evaluate(
        self,
        *,
        risk: EnvironmentReuseRisk | str = EnvironmentReuseRisk.LOW,
        data_sensitivity: str = "internal",
        network_enabled: bool = False,
        secret_bearing: bool = False,
        cleanup_evidence: Mapping[str, object] | None = None,
    ) -> "EnvironmentReuseDecision":
        normalized_risk = EnvironmentReuseRisk(risk)
        sensitivity = _text(data_sensitivity)
        evidence = cleanup_evidence or {}
        if normalized_risk is EnvironmentReuseRisk.CRITICAL:
            return _deny(
                "critical-risk environment is never pooled",
                risk=normalized_risk,
            )
        if normalized_risk is EnvironmentReuseRisk.HIGH and not self.allow_high:
            return _deny(
                "high-risk environment is not reusable",
                risk=normalized_risk,
            )
        if (
            normalized_risk is EnvironmentReuseRisk.MEDIUM
            and not self.allow_medium
        ):
            return _deny(
                "medium-risk reuse is disabled",
                risk=normalized_risk,
            )
        if sensitivity in {"restricted", "secret"} and not (
            self.allow_sensitive_data
        ):
            return _deny(
                f"sensitive-data environment is not reusable: {sensitivity}",
                risk=normalized_risk,
            )
        if network_enabled and not self.allow_network_enabled:
            return _deny(
                "network-enabled environment is not reusable",
                risk=normalized_risk,
            )
        if secret_bearing and not self.allow_secret_bearing:
            return _deny(
                "secret-bearing environment is not reusable",
                risk=normalized_risk,
            )
        if (
            normalized_risk in {
                EnvironmentReuseRisk.MEDIUM,
                EnvironmentReuseRisk.HIGH,
            }
            and self.require_cleanup_evidence_for_medium
        ):
            missing = _missing_cleanup(evidence)
            if missing:
                return _deny(
                    "cleanup evidence incomplete: " + ", ".join(missing),
                    risk=normalized_risk,
                )
        return EnvironmentReuseDecision(
            allowed=True,
            risk=normalized_risk,
            reason="environment satisfies risk-tiered reuse policy",
            policy=self.to_dict(),
        )

    def allow_reused_for_request(
        self,
        *,
        risk: EnvironmentReuseRisk | str = EnvironmentReuseRisk.LOW,
        data_sensitivity: str = "internal",
        network_enabled: bool = False,
        secret_bearing: bool = False,
    ) -> bool:
        normalized = EnvironmentReuseRisk(risk)
        if normalized is EnvironmentReuseRisk.CRITICAL:
            return False
        if normalized is EnvironmentReuseRisk.HIGH and not self.allow_high:
            return False
        if (
            normalized is EnvironmentReuseRisk.MEDIUM
            and not self.allow_medium
        ):
            return False
        if _text(data_sensitivity) in {"restricted", "secret"} and not (
            self.allow_sensitive_data
        ):
            return False
        if network_enabled and not self.allow_network_enabled:
            return False
        if secret_bearing and not self.allow_secret_bearing:
            return False
        return True


@dataclass(frozen=True)
class EnvironmentReuseDecision:
    allowed: bool
    risk: EnvironmentReuseRisk | str = EnvironmentReuseRisk.LOW
    reason: str = ""
    policy: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(
            self, "risk", EnvironmentReuseRisk(self.risk))
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        if self.policy is not None:
            object.__setattr__(
                self, "policy", MappingProxyType(dict(self.policy)))

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "risk": EnvironmentReuseRisk(self.risk).value,
            "reason": self.reason,
            "policy": dict(self.policy or {}),
        }


def _deny(
    reason: str,
    *,
    risk: EnvironmentReuseRisk,
) -> EnvironmentReuseDecision:
    return EnvironmentReuseDecision(
        allowed=False,
        risk=risk,
        reason=reason,
    )


def _missing_cleanup(evidence: Mapping[str, object]) -> tuple[str, ...]:
    required = (
        "processes_closed",
        "secrets_revoked",
        "workspace_manifest_valid",
        "network_rules_cleared",
    )
    return tuple(
        name for name in required
        if evidence.get(name) is not True
    )


__all__ = [
    "EnvironmentReuseDecision",
    "EnvironmentReusePolicy",
    "EnvironmentReuseRisk",
]
