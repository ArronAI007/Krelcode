"""Durable approval case state and metrics."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol

from .approvals import ActionApprovalRequest, ApprovalGrant


class ApprovalCaseStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    REAPPROVAL_REQUIRED = "reapproval_required"


@dataclass(frozen=True)
class ApprovalCase:
    case_id: str
    request: ActionApprovalRequest
    status: ApprovalCaseStatus | str = ApprovalCaseStatus.PENDING
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    resolved_at: Optional[float] = None
    expires_at: Optional[float] = None
    grant: Optional[ApprovalGrant] = None
    wait_id: str = ""
    reason: str = ""
    principal_digest: str = ""
    delegation_id: str = ""
    delegation_digest: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "case_id",
            "wait_id",
            "reason",
            "principal_digest",
            "delegation_id",
            "delegation_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.case_id:
            raise ValueError("ApprovalCase.case_id 不能为空")
        object.__setattr__(
            self, "status", ApprovalCaseStatus(self.status))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))
        if self.resolved_at is not None:
            object.__setattr__(
                self, "resolved_at", float(self.resolved_at))
        if self.expires_at is not None:
            object.__setattr__(
                self, "expires_at", float(self.expires_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def terminal(self) -> bool:
        return ApprovalCaseStatus(self.status) in {
            ApprovalCaseStatus.APPROVED,
            ApprovalCaseStatus.DENIED,
            ApprovalCaseStatus.EXPIRED,
            ApprovalCaseStatus.CANCELLED,
            ApprovalCaseStatus.REAPPROVAL_REQUIRED,
        }

    def expired(self, *, now: Optional[float] = None) -> bool:
        current = time.time() if now is None else float(now)
        return (
            self.expires_at is not None
            and current >= self.expires_at
            and ApprovalCaseStatus(self.status) is ApprovalCaseStatus.PENDING
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "case_id": self.case_id,
            "request": self.request.to_dict(),
            "status": ApprovalCaseStatus(self.status).value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "resolved_at": self.resolved_at,
            "expires_at": self.expires_at,
            "grant": self.grant.to_dict() if self.grant is not None else None,
            "wait_id": self.wait_id,
            "reason": self.reason,
            "principal_digest": self.principal_digest,
            "delegation_id": self.delegation_id,
            "delegation_digest": self.delegation_digest,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ApprovalCase":
        request = raw.get("request")
        grant = raw.get("grant")
        metadata = raw.get("metadata")
        if not isinstance(request, Mapping):
            raise ValueError("ApprovalCase.request 缺失")
        return cls(
            case_id=str(raw.get("case_id") or ""),
            request=ActionApprovalRequest.from_mapping(request),
            status=str(raw.get("status") or "pending"),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
            resolved_at=(
                float(str(raw.get("resolved_at")))
                if raw.get("resolved_at") is not None else None
            ),
            expires_at=(
                float(str(raw.get("expires_at")))
                if raw.get("expires_at") is not None else None
            ),
            grant=(
                ApprovalGrant.from_mapping(grant)
                if isinstance(grant, Mapping) else None
            ),
            wait_id=str(raw.get("wait_id") or ""),
            reason=str(raw.get("reason") or ""),
            principal_digest=str(raw.get("principal_digest") or ""),
            delegation_id=str(raw.get("delegation_id") or ""),
            delegation_digest=str(raw.get("delegation_digest") or ""),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class ApprovalCaseMetrics:
    pending: int = 0
    approved: int = 0
    denied: int = 0
    expired: int = 0
    cancelled: int = 0
    reapproval_required: int = 0
    resume_failures: int = 0
    pending_age_seconds_total: float = 0.0
    pending_age_seconds_max: float = 0.0
    pending_age_seconds_avg: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "pending": self.pending,
            "approved": self.approved,
            "denied": self.denied,
            "expired": self.expired,
            "cancelled": self.cancelled,
            "reapproval_required": self.reapproval_required,
            "resume_failures": self.resume_failures,
            "pending_age_seconds_total": self.pending_age_seconds_total,
            "pending_age_seconds_max": self.pending_age_seconds_max,
            "pending_age_seconds_avg": self.pending_age_seconds_avg,
        }


class ApprovalCaseStorePort(Protocol):
    def create(
        self,
        request: ActionApprovalRequest,
        *,
        principal_digest: str = "",
        delegation_id: str = "",
        delegation_digest: str = "",
    ) -> ApprovalCase: ...

    def get(self, case_id: str) -> ApprovalCase | None: ...

    def list_all(self) -> tuple[ApprovalCase, ...]: ...

    def approve(self, case_id: str, grant: ApprovalGrant) -> ApprovalCase: ...

    def deny(self, case_id: str, reason: str) -> ApprovalCase: ...

    def expire(self, case_id: str) -> ApprovalCase: ...

    def reapproval(
        self, case_id: str, reason: str,
    ) -> ApprovalCase: ...

    def record_resume_failure(self, case_id: str) -> None: ...

    def metrics(self, *, now: Optional[float] = None) -> ApprovalCaseMetrics: ...


__all__ = [
    "ApprovalCase",
    "ApprovalCaseMetrics",
    "ApprovalCaseStatus",
    "ApprovalCaseStorePort",
]
