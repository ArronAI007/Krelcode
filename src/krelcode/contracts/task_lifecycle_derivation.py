"""Derivations over ``task_lifecycle`` contracts."""

from __future__ import annotations

from typing import Mapping, Optional

from .task_lifecycle import (
    TaskContinuation,
    TaskErrorClass,
    TaskErrorInfo,
    TaskRecoveryCheck,
    TaskRecoveryDecision,
)

__all__ = [
    "classify_task_error",
    "recovery_decision_from_mapping",
]


def recovery_decision_from_mapping(
    raw: object,
) -> Optional[TaskRecoveryDecision]:
    if not isinstance(raw, Mapping):
        return None
    checks_raw = raw.get("checks")
    checks = tuple(
        _recovery_check_from_mapping(item)
        for item in (checks_raw if isinstance(checks_raw, list) else ())
        if isinstance(item, Mapping)
    )
    continuation_raw = raw.get("continuation")
    metadata_raw = raw.get("metadata")
    return TaskRecoveryDecision(
        allowed=bool(raw.get("allowed", False)),
        checks=checks,
        requires_user=bool(raw.get("requires_user", False)),
        continuation=(
            TaskContinuation.from_mapping(continuation_raw)
            if isinstance(continuation_raw, Mapping) else None
        ),
        metadata=(
            dict(metadata_raw) if isinstance(metadata_raw, Mapping) else {}),
    )


def _recovery_check_from_mapping(
    raw: Mapping[str, object],
) -> TaskRecoveryCheck:
    evidence_raw = raw.get("evidence")
    return TaskRecoveryCheck(
        code=str(raw.get("code") or "unknown"),
        passed=bool(raw.get("passed", False)),
        reason=str(raw.get("reason") or ""),
        evidence=(
            dict(evidence_raw) if isinstance(evidence_raw, Mapping) else {}
        ),
    )


def classify_task_error(error: BaseException | str) -> TaskErrorInfo:
    if isinstance(error, BaseException):
        name = type(error).__name__
        message = f"{name}: {error}"
    else:
        name = ""
        message = str(error or "")
    lowered = f"{name} {message}".lower()
    if "cancel" in lowered:
        category = TaskErrorClass.CANCELLED
    elif "timeout" in lowered or "deadline" in lowered:
        category = TaskErrorClass.TIMEOUT
    elif "permission" in lowered or "approval" in lowered:
        category = TaskErrorClass.PERMISSION
    elif "sandbox" in lowered:
        category = TaskErrorClass.SANDBOX
    elif "policy" in lowered or "denied" in lowered:
        category = TaskErrorClass.POLICY
    elif "provider" in lowered or "model" in lowered:
        category = TaskErrorClass.PROVIDER
    elif "tool" in lowered:
        category = TaskErrorClass.TOOL
    elif (
        "conflict" in lowered
        or "idempot" in lowered
        or "side effect" in lowered
        or "side-effect" in lowered
        or "replay" in lowered
        or "fence" in lowered
    ):
        category = TaskErrorClass.CONFLICT
    elif "transient" in lowered or "retry" in lowered:
        category = TaskErrorClass.TRANSIENT
    elif (
        isinstance(error, OSError)
        or "storage" in lowered
        or "disk" in lowered
        or "database" in lowered
        or "i/o error" in lowered
    ):
        category = TaskErrorClass.STORAGE
    elif "input" in lowered:
        category = TaskErrorClass.USER_INPUT
    else:
        category = TaskErrorClass.UNKNOWN
    return TaskErrorInfo(
        category=category,
        retryable=category in {
            TaskErrorClass.TIMEOUT,
            TaskErrorClass.PROVIDER,
            TaskErrorClass.TRANSIENT,
        },
        message=message,
    )
