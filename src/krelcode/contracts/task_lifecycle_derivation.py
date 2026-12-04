"""Derivations over ``task_lifecycle`` contracts."""

from __future__ import annotations

from .task_lifecycle import TaskErrorClass, TaskErrorInfo

__all__ = [
    "classify_task_error",
]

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
