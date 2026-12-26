"""任务计数的唯一来源（快照 / 准入 / 调度三方共用）。

为什么单独成模块：``task_runtime.py`` 已顶在 3316 行基线，而"现在有几类任务在跑"
必须只有一份数字——三处各算一遍就会互相漂移（快照说 4、准入说 3）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Optional

from krelcode.contracts.capacity import CapacityClass, capacity_class_for
from krelcode.contracts.runtime_state import RuntimeTaskState, RuntimeTaskStatus
from krelcode.contracts.runtime_task import RuntimeTask

__all__ = ["CapacityCounts", "count_states", "subagent_slots"]

_ACTIVE_STATUSES = frozenset({
    RuntimeTaskStatus.RUNNING,
    RuntimeTaskStatus.RETRYING,
})
_QUEUED_STATUSES = frozenset({
    RuntimeTaskStatus.QUEUED,
})


@dataclass(frozen=True)
class CapacityCounts:
    """按类别的活动数与排队数（``active_total`` 是派生值）。"""

    active_user_tasks: int = 0
    active_subagents: int = 0
    queued: int = 0

    @property
    def active_total(self) -> int:
        return self.active_user_tasks + self.active_subagents

    def active_for(self, capacity_class: CapacityClass) -> int:
        resolved = CapacityClass(capacity_class)
        if resolved is CapacityClass.SUBAGENT:
            return self.active_subagents
        return self.active_user_tasks


def subagent_slots(class_limits: object) -> int:
    """从 ClassLimits 读出子代理槽（供 CapacityLimits 与准入同源）。

    没有类上限时返回 0，由调用方决定回落值（当前是容量默认 8）。
    """
    per_class = getattr(class_limits, "per_class", None)
    if not isinstance(per_class, Mapping):
        return 0
    for key, value in per_class.items():
        if CapacityClass(key) is CapacityClass.SUBAGENT:
            return max(0, int(value))
    return 0


def count_states(
    states: Iterable[RuntimeTaskState],
    task_specs: Optional[Mapping[str, RuntimeTask]] = None,
) -> CapacityCounts:
    """把任务状态投影成按类计数（纯读，不修改任何状态）。

    类别取自任务规格的 ``metadata``（状态本身不带 metadata）；没有规格时按用户任务计，
    保证"未知身份不会被误算成子代理"。
    """
    specs = task_specs or {}
    user_tasks = 0
    subagents = 0
    queued = 0
    for state in states:
        status = RuntimeTaskStatus(state.status)
        if status in _QUEUED_STATUSES:
            queued += 1
        if status not in _ACTIVE_STATUSES:
            continue
        spec = specs.get(str(getattr(state, "task_id", "")))
        metadata = getattr(spec, "metadata", None) if spec is not None else None
        capacity_class = capacity_class_for(
            metadata if isinstance(metadata, Mapping) else None)
        if capacity_class is CapacityClass.SUBAGENT:
            subagents += 1
        else:
            user_tasks += 1
    return CapacityCounts(
        active_user_tasks=user_tasks,
        active_subagents=subagents,
        queued=queued,
    )
