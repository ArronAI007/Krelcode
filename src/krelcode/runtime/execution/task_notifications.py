"""In-process cursor notification hub for task state changes."""

from __future__ import annotations

import threading
from collections import defaultdict, deque

from ...contracts.task_notifications import (
    TaskNotificationPage,
    TaskStateNotification,
)


class LocalTaskNotificationHub:
    """Bounded notification adapter; task state remains the authority."""

    def __init__(self, *, max_notifications_per_task: int = 1024) -> None:
        self.max_notifications_per_task = max(
            1, int(max_notifications_per_task))
        self._lock = threading.RLock()
        self._notifications: dict[
            str, deque[TaskStateNotification]] = defaultdict(
                lambda: deque(maxlen=self.max_notifications_per_task))
        self._latest: dict[str, int] = {}

    def publish(self, notification: TaskStateNotification) -> None:
        with self._lock:
            items = self._notifications[notification.task_id]
            sequence = notification.cursor.sequence
            if items and sequence <= items[-1].cursor.sequence:
                return
            items.append(notification)
            self._latest[notification.task_id] = sequence

    def poll(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 256,
    ) -> TaskNotificationPage:
        identifier = str(task_id or "").strip()
        cursor = max(0, int(after_sequence))
        with self._lock:
            items = self._notifications.get(identifier, deque())
            selected = tuple(
                item for item in items
                if item.cursor.sequence > cursor
            )[:max(1, int(limit))]
            first_retained = (
                items[0].cursor.sequence if items else 0)
            latest = self._latest.get(identifier, 0)
            lost = bool(
                items
                and cursor > 0
                and cursor + 1 < first_retained
            )
            return TaskNotificationPage(
                task_id=identifier,
                after_sequence=cursor,
                latest_sequence=latest,
                notifications=selected,
                lost_events=lost,
            )

    def clear(self, task_id: str) -> None:
        with self._lock:
            self._notifications.pop(str(task_id or ""), None)
            self._latest.pop(str(task_id or ""), None)


__all__ = ["LocalTaskNotificationHub"]
