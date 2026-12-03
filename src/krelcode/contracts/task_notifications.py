"""Cursor-based task change notifications.

Notifications are hints. Consumers must read authoritative task state after
receiving one, especially when a cursor gap is reported.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping, Protocol, Sequence

from krelcode.contracts.runtime_state import RuntimeTaskStatus
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.task_lifecycle import TaskEventCursor


@dataclass(frozen=True)
class TaskStateNotification:
    task_id: str
    state_sequence: int
    cursor: TaskEventCursor
    status: RuntimeTaskStatus | str
    event_type: str = ""
    wait_kind: str = ""
    resume_token: str = ""
    worker_id: str = ""
    execution_epoch: int = 0
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_id", str(self.task_id or "").strip())
        if not self.task_id:
            raise ValueError("TaskStateNotification.task_id 不能为空")
        object.__setattr__(
            self, "state_sequence", max(0, int(self.state_sequence)))
        object.__setattr__(self, "status", RuntimeTaskStatus(self.status))
        for name in ("event_type", "wait_kind", "resume_token", "worker_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "execution_epoch", max(0, int(self.execution_epoch)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    @property
    def terminal(self) -> bool:
        return RuntimeTaskStatus(self.status).terminal

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "state_sequence": self.state_sequence,
            "cursor": self.cursor.to_dict(),
            "status": RuntimeTaskStatus(self.status).value,
            "event_type": self.event_type,
            "terminal": self.terminal,
            "wait_kind": self.wait_kind,
            "resume_token": self.resume_token,
            "worker_id": self.worker_id,
            "execution_epoch": self.execution_epoch,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class TaskNotificationPage:
    task_id: str
    after_sequence: int = 0
    latest_sequence: int = 0
    notifications: tuple[TaskStateNotification, ...] = ()
    lost_events: bool = False
    authoritative_read_required: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_id", str(self.task_id or "").strip())
        object.__setattr__(
            self, "after_sequence", max(0, int(self.after_sequence)))
        object.__setattr__(
            self, "latest_sequence", max(0, int(self.latest_sequence)))
        object.__setattr__(
            self, "notifications", tuple(self.notifications))
        object.__setattr__(self, "lost_events", bool(self.lost_events))
        object.__setattr__(
            self,
            "authoritative_read_required",
            bool(self.authoritative_read_required),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "after_sequence": self.after_sequence,
            "latest_sequence": self.latest_sequence,
            "notifications": [
                item.to_dict() for item in self.notifications
            ],
            "lost_events": self.lost_events,
            "authoritative_read_required": (
                self.authoritative_read_required),
        }


class TaskNotificationSinkPort(Protocol):
    def publish(self, notification: TaskStateNotification) -> None: ...


class TaskNotificationSourcePort(Protocol):
    def poll(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 256,
    ) -> TaskNotificationPage: ...


class TaskReconciliationAction(str, Enum):
    NONE = "none"
    REFRESH_AUTHORITATIVE_STATE = "refresh_authoritative_state"
    REQUIRE_RECOVERY = "require_recovery"
    EXECUTOR_STATUS_UNKNOWN = "executor_status_unknown"


@dataclass(frozen=True)
class TaskReconciliationResult:
    task_id: str
    action: TaskReconciliationAction | str
    state: RuntimeTaskState
    notification_page: TaskNotificationPage | None = None
    lease_valid: bool = True
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_id", str(self.task_id or "").strip())
        object.__setattr__(
            self, "action", TaskReconciliationAction(self.action))
        object.__setattr__(self, "lease_valid", bool(self.lease_valid))
        object.__setattr__(self, "reason", str(self.reason or ""))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "action": TaskReconciliationAction(self.action).value,
            "state_sequence": self.state.sequence,
            "event_cursor": self.state.event_cursor.to_dict(),
            "status": self.state.status.value,
            "lease_valid": self.lease_valid,
            "reason": self.reason,
            "notification_page": (
                self.notification_page.to_dict()
                if self.notification_page is not None else None),
            "authoritative_read_required": True,
        }


class TaskExecutorObservationPort(Protocol):
    async def observe_task(self, task_id: str) -> Mapping[str, object]: ...


__all__ = [
    "TaskExecutorObservationPort",
    "TaskNotificationPage",
    "TaskNotificationSinkPort",
    "TaskNotificationSourcePort",
    "TaskStateNotification",
    "TaskReconciliationAction",
    "TaskReconciliationResult",
]
