"""Typed approval wake payload bound to existing approval objects."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping

from .approval_case import ApprovalCase, ApprovalCaseStatus
from .waiting import WaitRecord


class ApprovalWakeDecision(str, Enum):
    APPROVE = "approve"
    DENY = "deny"
    EXPIRE = "expire"
    CANCEL = "cancel"


@dataclass(frozen=True)
class ApprovalWakePayload:
    task_id: str
    wait_id: str
    approval_case_id: str
    action_request_digest: str
    grant_id: str
    grant_digest: str
    decision: ApprovalWakeDecision | str
    approver: str
    decided_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    event_id: str = ""

    def __post_init__(self) -> None:
        for name in (
            "task_id",
            "wait_id",
            "approval_case_id",
            "action_request_digest",
            "grant_id",
            "grant_digest",
            "approver",
            "event_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.task_id:
            raise ValueError("ApprovalWakePayload.task_id 不能为空")
        if not self.approval_case_id:
            raise ValueError(
                "ApprovalWakePayload.approval_case_id 不能为空")
        if not self.wait_id:
            raise ValueError("ApprovalWakePayload.wait_id 不能为空")
        if not self.action_request_digest:
            raise ValueError(
                "ApprovalWakePayload.action_request_digest 不能为空")
        if not self.event_id:
            raise ValueError("ApprovalWakePayload.event_id 不能为空")
        object.__setattr__(
            self, "decision", ApprovalWakeDecision(self.decision))
        object.__setattr__(
            self, "decided_at", max(0.0, float(self.decided_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))

    @classmethod
    def from_case(
        cls,
        case: ApprovalCase,
        *,
        wait_id: str,
        decision: ApprovalWakeDecision | str,
        approver: str,
        event_id: str,
        decided_at: float | None = None,
    ) -> "ApprovalWakePayload":
        grant = case.grant
        return cls(
            task_id=case.request.task_id,
            wait_id=wait_id,
            approval_case_id=case.case_id,
            action_request_digest=case.request.digest,
            grant_id=grant.grant_id if grant is not None else "",
            grant_digest=grant.digest if grant is not None else "",
            decision=decision,
            approver=approver or (
                grant.approver_id if grant is not None else ""),
            decided_at=(
                time.time() if decided_at is None else decided_at),
            expires_at=(
                grant.expires_at if grant is not None
                else case.expires_at or 0.0),
            event_id=event_id,
        )

    def to_mapping(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "wait_id": self.wait_id,
            "approval_case_id": self.approval_case_id,
            "action_request_digest": self.action_request_digest,
            "grant_id": self.grant_id,
            "grant_digest": self.grant_digest,
            "decision": ApprovalWakeDecision(self.decision).value,
            "approver": self.approver,
            "decided_at": self.decided_at,
            "expires_at": self.expires_at,
            "event_id": self.event_id,
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "ApprovalWakePayload":
        return cls(
            task_id=str(raw.get("task_id") or ""),
            wait_id=str(raw.get("wait_id") or ""),
            approval_case_id=str(raw.get("approval_case_id") or ""),
            action_request_digest=str(
                raw.get("action_request_digest") or ""),
            grant_id=str(raw.get("grant_id") or ""),
            grant_digest=str(raw.get("grant_digest") or ""),
            decision=str(raw.get("decision") or ""),
            approver=str(raw.get("approver") or ""),
            decided_at=float(str(raw.get("decided_at") or 0.0)),
            expires_at=float(str(raw.get("expires_at") or 0.0)),
            event_id=str(raw.get("event_id") or ""),
        )

    def validate(
        self,
        *,
        case: ApprovalCase,
        wait: WaitRecord,
        now: float | None = None,
    ) -> tuple[str, ...]:
        current = time.time() if now is None else float(now)
        errors: list[str] = []
        if self.task_id != wait.task_id or self.task_id != case.request.task_id:
            errors.append("approval wake task 不匹配")
        if self.wait_id != wait.wait_id:
            errors.append("approval wake wait 不匹配")
        if self.approval_case_id != case.case_id:
            errors.append("approval wake case 不匹配")
        if self.action_request_digest != case.request.digest:
            errors.append("approval request digest 不匹配")
        if self.expires_at > 0 and current >= self.expires_at:
            errors.append("approval wake 已过期")
        if case.expired(now=current):
            errors.append("approval case 已过期")
        status = ApprovalCaseStatus(case.status)
        expected_status = {
            ApprovalWakeDecision.APPROVE: ApprovalCaseStatus.APPROVED,
            ApprovalWakeDecision.DENY: ApprovalCaseStatus.DENIED,
            ApprovalWakeDecision.EXPIRE: ApprovalCaseStatus.EXPIRED,
            ApprovalWakeDecision.CANCEL: ApprovalCaseStatus.CANCELLED,
        }[ApprovalWakeDecision(self.decision)]
        if status is not expected_status:
            errors.append("approval case status does not match decision")
        if self.decision is ApprovalWakeDecision.APPROVE:
            grant = case.grant
            if grant is None:
                errors.append("approval case 缺少 grant")
            else:
                if grant.request_id != case.request.request_id:
                    errors.append("approval grant request 不匹配")
                if grant.action_id != case.request.action_id:
                    errors.append("approval grant action 不匹配")
                if self.grant_id != grant.grant_id:
                    errors.append("approval grant id 不匹配")
                if self.grant_digest != grant.digest:
                    errors.append("approval grant digest 不匹配")
                if self.approver != grant.approver_id:
                    errors.append("approval approver 不匹配")
                if grant.expired and current >= grant.expires_at:
                    errors.append("approval grant 已过期")
        return tuple(errors)


__all__ = ["ApprovalWakeDecision", "ApprovalWakePayload"]
