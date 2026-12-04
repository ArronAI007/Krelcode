"""Governed Team trace projection built on existing redaction primitives."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Sequence

from ....contracts.team_governance import TeamObservabilityPolicy
from ....core.redact import SecretRedactor


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


def _redact(value: object, redactor: SecretRedactor) -> object:
    if isinstance(value, str):
        return redactor.redact(value)
    if isinstance(value, Mapping):
        return {
            str(key): _redact(item, redactor)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item, redactor) for item in value]
    return value


@dataclass(frozen=True)
class TeamObservabilityRecord:
    recorded: bool
    policy_digest: str
    payload: Mapping[str, object] = field(default_factory=dict)
    omitted_fields: tuple[str, ...] = ()
    reason: str = ""
    retention_expires_at: float = 0.0
    raw_content_allowed: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "payload",
            MappingProxyType(dict(self.payload)),
        )
        object.__setattr__(
            self,
            "omitted_fields",
            tuple(dict.fromkeys(self.omitted_fields)),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "recorded": self.recorded,
            "policy_digest": self.policy_digest,
            "payload": dict(self.payload),
            "omitted_fields": list(self.omitted_fields),
            "omitted_field_count": len(self.omitted_fields),
            "reason": self.reason,
            "retention_expires_at": self.retention_expires_at,
            "raw_content_allowed": self.raw_content_allowed,
        }


class TeamObservationProjector:
    """Project trace fields without turning collaboration state into telemetry."""

    def __init__(
        self,
        policy: TeamObservabilityPolicy,
        *,
        redactor: SecretRedactor | None = None,
    ) -> None:
        self.policy = policy
        self.redactor = redactor or SecretRedactor()

    def project(
        self,
        payload: Mapping[str, object],
        *,
        event_id: str,
        high_risk: bool = False,
        access_roles: Sequence[str] = (),
        now: float | None = None,
    ) -> TeamObservabilityRecord:
        current = time.time() if now is None else float(now)
        policy_digest = _digest(self.policy.to_dict())
        if not self.policy.should_sample(
            event_id, high_risk=high_risk
        ):
            return TeamObservabilityRecord(
                recorded=False,
                policy_digest=policy_digest,
                omitted_fields=tuple(sorted(payload)),
                reason="sampled_out",
                retention_expires_at=(
                    current + self.policy.retention_seconds),
            )
        safe = set(self.policy.safe_fields)
        projected: dict[str, object] = {}
        omitted: list[str] = []
        for key, value in payload.items():
            name = str(key)
            allowed = (
                name in safe
                or self.policy.captures_body_field(name))
            if not allowed:
                omitted.append(name)
                continue
            projected[name] = (
                _redact(value, self.redactor)
                if self.policy.redact_sensitive else value)
        if high_risk and omitted:
            projected["omitted_field_count"] = len(omitted)
            projected["governance_outcome"] = (
                "safe_fields_only"
                if self.policy.high_risk_fail_closed
                else "redacted_projection")
        return TeamObservabilityRecord(
            recorded=True,
            policy_digest=policy_digest,
            payload=projected,
            omitted_fields=tuple(sorted(omitted)),
            reason="projected",
            retention_expires_at=(
                current + self.policy.retention_seconds),
            raw_content_allowed=bool(
                set(access_roles).intersection(
                    self.policy.raw_access_roles)),
        )


def high_risk_audit_allows(
    policy: TeamObservabilityPolicy,
    *,
    audit_persisted: bool,
    audit_failed: bool,
) -> bool:
    """Keep high-risk actions fail closed when their audit cannot be stored."""
    if not policy.high_risk_fail_closed:
        return True
    return bool(audit_persisted and not audit_failed)


__all__ = [
    "TeamObservationProjector",
    "TeamObservabilityRecord",
    "high_risk_audit_allows",
]
