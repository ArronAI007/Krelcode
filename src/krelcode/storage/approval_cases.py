"""Atomic durable storage for business approval cases."""

from __future__ import annotations

import json
import os
import time
from dataclasses import replace
from pathlib import Path
from typing import Mapping, Optional

from ..contracts.approval_case import (
    ApprovalCase,
    ApprovalCaseMetrics,
    ApprovalCaseStatus,
    ApprovalCaseStorePort,
)
from ..contracts.approvals import ActionApprovalRequest, ApprovalGrant


class ApprovalCaseStoreError(RuntimeError):
    pass


class LocalApprovalCaseStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._cases: dict[str, ApprovalCase] = {}
        self._resume_failures: dict[str, int] = {}
        self._load()

    def create(
        self,
        request: ActionApprovalRequest,
        *,
        principal_digest: str = "",
        delegation_id: str = "",
        delegation_digest: str = "",
    ) -> ApprovalCase:
        existing = self.get(request.request_id)
        if existing is not None:
            return existing
        now = time.time()
        case = ApprovalCase(
            case_id=request.request_id,
            request=request,
            expires_at=request.expires_at,
            principal_digest=principal_digest,
            delegation_id=delegation_id,
            delegation_digest=delegation_digest,
            created_at=now,
            updated_at=now,
        )
        self._cases[case.case_id] = case
        self._save()
        return case

    def get(self, case_id: str) -> ApprovalCase | None:
        return self._cases.get(str(case_id or ""))

    def list_all(self) -> tuple[ApprovalCase, ...]:
        return tuple(sorted(
            self._cases.values(),
            key=lambda item: item.created_at,
        ))

    def find_pending(self) -> tuple[ApprovalCase, ...]:
        return tuple(sorted(
            (
                item for item in self._cases.values()
                if ApprovalCaseStatus(item.status)
                is ApprovalCaseStatus.PENDING
            ),
            key=lambda item: item.created_at,
        ))

    def approve(self, case_id: str, grant: ApprovalGrant) -> ApprovalCase:
        return self._transition(
            case_id,
            ApprovalCaseStatus.APPROVED,
            grant=grant,
            reason="approved",
        )

    def deny(self, case_id: str, reason: str) -> ApprovalCase:
        status = (
            ApprovalCaseStatus.EXPIRED
            if self._is_expired(case_id)
            else ApprovalCaseStatus.DENIED
        )
        return self._transition(case_id, status, reason=reason)

    def cancel(self, case_id: str, reason: str) -> ApprovalCase:
        return self._transition(
            case_id, ApprovalCaseStatus.CANCELLED, reason=reason)

    def expire(self, case_id: str) -> ApprovalCase:
        return self._transition(
            case_id, ApprovalCaseStatus.EXPIRED, reason="approval expired")

    def reapproval(self, case_id: str, reason: str) -> ApprovalCase:
        return self._transition(
            case_id,
            ApprovalCaseStatus.REAPPROVAL_REQUIRED,
            reason=reason,
        )

    def bind_wait(self, case_id: str, wait_id: str) -> ApprovalCase:
        current = self._require(case_id)
        return self._replace(current, wait_id=wait_id)

    def record_resume_failure(self, case_id: str) -> None:
        key = str(case_id or "").strip()
        if not key:
            return
        self._resume_failures[key] = self._resume_failures.get(key, 0) + 1
        self._save()

    def metrics(
        self,
        *,
        now: Optional[float] = None,
    ) -> ApprovalCaseMetrics:
        current = time.time() if now is None else float(now)
        counts = {status: 0 for status in ApprovalCaseStatus}
        ages: list[float] = []
        for case in self._cases.values():
            status = ApprovalCaseStatus(case.status)
            if status is ApprovalCaseStatus.PENDING and case.expired(now=current):
                status = ApprovalCaseStatus.EXPIRED
            counts[status] += 1
            if status is ApprovalCaseStatus.PENDING:
                ages.append(max(0.0, current - case.created_at))
        total = round(sum(ages), 6)
        return ApprovalCaseMetrics(
            pending=counts[ApprovalCaseStatus.PENDING],
            approved=counts[ApprovalCaseStatus.APPROVED],
            denied=counts[ApprovalCaseStatus.DENIED],
            expired=counts[ApprovalCaseStatus.EXPIRED],
            cancelled=counts[ApprovalCaseStatus.CANCELLED],
            reapproval_required=counts[
                ApprovalCaseStatus.REAPPROVAL_REQUIRED],
            resume_failures=sum(self._resume_failures.values()),
            pending_age_seconds_total=total,
            pending_age_seconds_max=round(max(ages, default=0.0), 6),
            pending_age_seconds_avg=round(
                total / len(ages) if ages else 0.0, 6),
        )

    def _transition(
        self,
        case_id: str,
        status: ApprovalCaseStatus,
        *,
        grant: Optional[ApprovalGrant] = None,
        reason: str = "",
    ) -> ApprovalCase:
        current = self._require(case_id)
        now = time.time()
        return self._replace(
            current,
            status=status,
            grant=grant or current.grant,
            reason=reason,
            updated_at=now,
            resolved_at=now,
        )

    def _replace(
        self,
        current: ApprovalCase,
        *,
        status: ApprovalCaseStatus | str | None = None,
        grant: ApprovalGrant | None = None,
        reason: str | None = None,
        updated_at: float | None = None,
        resolved_at: float | None = None,
        wait_id: str | None = None,
    ) -> ApprovalCase:
        updated = replace(
            current,
            status=status or current.status,
            grant=grant or current.grant,
            reason=(
                current.reason if reason is None else reason
            ),
            updated_at=(
                current.updated_at if updated_at is None else updated_at
            ),
            resolved_at=(
                current.resolved_at if resolved_at is None else resolved_at
            ),
            wait_id=current.wait_id if wait_id is None else wait_id,
        )
        self._cases[updated.case_id] = updated
        self._save()
        return updated

    def _require(self, case_id: str) -> ApprovalCase:
        current = self.get(case_id)
        if current is None:
            raise KeyError(f"未知 approval case: {case_id}")
        return current

    def _is_expired(self, case_id: str) -> bool:
        current = self.get(case_id)
        return current is not None and current.expired()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise ApprovalCaseStoreError(
                f"读取 approval cases 失败: {exc}") from exc
        if not isinstance(raw, Mapping):
            return
        records = raw.get("cases")
        for item in records if isinstance(records, list) else ():
            if not isinstance(item, Mapping):
                continue
            try:
                case = ApprovalCase.from_mapping(item)
            except (KeyError, TypeError, ValueError):
                continue
            self._cases[case.case_id] = case
        failures = raw.get("resume_failures")
        if isinstance(failures, Mapping):
            self._resume_failures = {
                str(key): max(0, int(str(value)))
                for key, value in failures.items()
            }

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps({
                "version": 1,
                "cases": [
                    item.to_dict()
                    for item in sorted(
                        self._cases.values(),
                        key=lambda value: (value.created_at, value.case_id),
                    )
                ],
                "resume_failures": self._resume_failures,
            }, ensure_ascii=False, sort_keys=True, default=str) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)


__all__ = [
    "ApprovalCaseStoreError",
    "ApprovalCaseStorePort",
    "LocalApprovalCaseStore",
]
