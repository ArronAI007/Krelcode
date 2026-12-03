"""Stable error taxonomy of the runtime task port.

The harness (``agent``) drives tasks exclusively through
``RuntimeTaskRuntimePort``; therefore the exceptions that port may raise are
part of its contract and live here instead of inside a runtime adapter.  A
runtime implementation imports these types, it never defines them, so callers
never need to depend on a concrete runtime package to catch an error.
"""

from __future__ import annotations

from .capacity import CapacityDecision
from krelcode.contracts.task_lifecycle import TaskRecoveryDecision
from krelcode.contracts.side_effects import SideEffectReplayDecision


class RuntimeTaskTimeout(TimeoutError):
    """Raised when a task exhausts its wall-clock deadline."""


class RuntimeTaskConflict(RuntimeError):
    """Stable task/idempotency identity conflicts with an existing task."""


class RuntimeTaskRecoveryBlocked(RuntimeError):
    """Recovery preflight rejected task continuation."""

    def __init__(self, decision: TaskRecoveryDecision) -> None:
        self.decision = decision
        failed = ", ".join(
            item.code for item in decision.failed_checks) or "unknown"
        super().__init__(f"task recovery blocked: {failed}")


class RuntimeSideEffectRecoveryRequired(RuntimeError):
    """Automatic replay is unsafe until prior effects are reconciled."""

    def __init__(self, decision: SideEffectReplayDecision) -> None:
        self.decision = decision
        super().__init__(
            decision.reason or "side-effect replay recovery required")


class RuntimeCapacityExceeded(RuntimeError):
    """Structured capacity admission rejection."""

    def __init__(self, decision: CapacityDecision) -> None:
        self.decision = decision
        self.control_decision = decision.as_control_decision()
        super().__init__(
            f"capacity rejected: {str_value(decision.reason_code)}"
            f" ({decision.limiting_resource or 'unknown'})")


class RuntimeStateCommitError(RuntimeError):
    """Event was appended but its state projection was not committed."""


def str_value(value: object) -> str:
    return str(getattr(value, "value", value))


__all__ = [
    "RuntimeCapacityExceeded",
    "RuntimeSideEffectRecoveryRequired",
    "RuntimeStateCommitError",
    "RuntimeTaskConflict",
    "RuntimeTaskRecoveryBlocked",
    "RuntimeTaskTimeout",
    "str_value",
]
