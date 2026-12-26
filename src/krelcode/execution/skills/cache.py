"""Small bounded caches for Skill load state."""

from __future__ import annotations

from collections import OrderedDict
import threading
from typing import Generic, Hashable, Optional, TypeVar

from .selection import SkillSelectionDecision, SkillSelectionRequest, SkillStage

T = TypeVar("T")


class BoundedCache(Generic[T]):
    def __init__(self, limit: int = 256) -> None:
        self.limit = max(1, int(limit))
        self._items: OrderedDict[Hashable, T] = OrderedDict()
        self._lock = threading.RLock()

    def get(self, key: Hashable) -> Optional[T]:
        with self._lock:
            value = self._items.get(key)
            if value is not None:
                self._items.move_to_end(key)
            return value

    def put(self, key: Hashable, value: T) -> None:
        with self._lock:
            self._items[key] = value
            self._items.move_to_end(key)
            while len(self._items) > self.limit:
                self._items.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


def selection_key(
    revision: int,
    name: str,
    request: SkillSelectionRequest,
) -> tuple[object, ...]:
    return (
        revision,
        name,
        SkillStage(request.stage).value,
        request.permission_mode,
        request.task_goal,
        request.available_tools,
        request.available_permissions,
        request.available_environment,
        request.available_dependencies,
        request.model,
        request.principal_id,
        request.tenant_id,
        request.organization_id,
        request.project_id,
        request.session_id,
        request.task_id,
    )


__all__ = ["BoundedCache", "selection_key"]
