"""Committed task attachment projection."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Optional

from .side_effects import TaskSideEffectRecord
from .task_lifecycle import (
    TaskContinuation,
    TaskErrorInfo,
    TaskEventCursor,
    TaskRecoveryDecision,
    TaskResultLocation,
)


@dataclass(frozen=True)
class TaskAttachment:
    task_id: str
    cursor: TaskEventCursor
    status: str
    result: Optional[TaskResultLocation] = None
    error: Optional[TaskErrorInfo] = None
    continuation: Optional[TaskContinuation] = None
    side_effects: tuple[TaskSideEffectRecord, ...] = ()
    recovery_decision: Optional[TaskRecoveryDecision] = None
    recovery_action: Optional[Mapping[str, object]] = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_id", str(self.task_id or ""))
        object.__setattr__(self, "status", str(self.status or ""))
        object.__setattr__(self, "side_effects", tuple(self.side_effects))
        object.__setattr__(
            self,
            "recovery_action",
            MappingProxyType(dict(self.recovery_action or {})),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "cursor": self.cursor.to_dict(),
            "status": self.status,
            "result": self.result.to_dict() if self.result is not None else None,
            "error": self.error.to_dict() if self.error is not None else None,
            "continuation": (
                self.continuation.to_dict()
                if self.continuation is not None else None),
            "side_effects": [
                item.to_dict() for item in self.side_effects
            ],
            "recovery_decision": (
                self.recovery_decision.to_dict()
                if self.recovery_decision is not None else None),
            "recovery_action": dict(self.recovery_action or {}),
            "metadata": dict(self.metadata),
        }


__all__ = ["TaskAttachment"]
