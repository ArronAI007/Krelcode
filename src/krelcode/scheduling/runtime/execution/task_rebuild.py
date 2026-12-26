"""Safety policy for rebuilding the scheduler from durable task state."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from krelcode.contracts.task_lifecycle import TaskRecoveryCheck


class TaskRebuildAction(str, Enum):
    SCHEDULED = "scheduled"
    WAITING = "waiting"
    BLOCKED = "blocked"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class TaskSchedulingRebuildPolicy:
    require_business_task: bool = True
    require_checkpoint: bool = True
    require_authoritative_side_effect_query: bool = True
    require_restart_opt_in: bool = True

    def __post_init__(self) -> None:
        for name in (
            "require_business_task",
            "require_checkpoint",
            "require_authoritative_side_effect_query",
            "require_restart_opt_in",
        ):
            object.__setattr__(self, name, bool(getattr(self, name)))


@dataclass(frozen=True)
class TaskSchedulableRebuildResult:
    task_id: str
    action: TaskRebuildAction | str
    reason: str = ""
    checks: tuple[TaskRecoveryCheck, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_id", str(self.task_id or "").strip())
        object.__setattr__(self, "action", TaskRebuildAction(self.action))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(self, "checks", tuple(self.checks))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "action": TaskRebuildAction(self.action).value,
            "reason": self.reason,
            "checks": [item.to_dict() for item in self.checks],
        }


__all__ = [
    "TaskRebuildAction",
    "TaskSchedulableRebuildResult",
    "TaskSchedulingRebuildPolicy",
]
