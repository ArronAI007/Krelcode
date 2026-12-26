"""编排分档上限的装配（唯一落点）。

为什么单独成模块：``bootstrap/application_stages/core.py`` 已在 1320 行上限，
而"用户任务 / 子代理 / 合计"这三个数值必须由装配根解析一次、传给调度器。
"""

from __future__ import annotations

from typing import Optional, Tuple

from krelcode.contracts.capacity import CapacityClass
from krelcode.scheduling.runtime.execution.fair_scheduler import ClassLimits
from krelcode.scheduling.runtime.orchestration.limiter import OrchestrationLimiter
from krelcode.scheduling.subagent.limits import resolve_total

__all__ = [
    "build_class_limits",
    "class_limits_note",
    "wire_orchestration",
]


def build_class_limits(
    *,
    max_concurrency: int,
    max_subagents: int,
    max_orchestration_concurrency: Optional[int],
) -> ClassLimits:
    """用户任务 = max_concurrency；子代理 = max_subagents；合计 = 解析后的总上限。"""
    resolution = resolve_total(
        max_orchestration_concurrency, max_concurrency)
    return ClassLimits(
        per_class={
            CapacityClass.USER_TASK: max(1, int(max_concurrency)),
            CapacityClass.SUBAGENT: max(0, int(max_subagents)),
        },
        total=resolution.total,
    )


def class_limits_note(
    *,
    max_concurrency: int,
    max_orchestration_concurrency: Optional[int],
) -> Tuple[str, ...]:
    """启动提示：总上限低于任务并发时必须说明"用户任务也会被限流"。"""
    resolution = resolve_total(
        max_orchestration_concurrency, max_concurrency)
    if resolution.total is None or resolution.total >= max_concurrency:
        return ()
    return (
        f"[orchestration] 总上限 {resolution.total} 低于 max_concurrency "
        f"{max_concurrency}：用户任务也会被限流",
    )


def wire_orchestration(
    *,
    context: object,
    subagents: object,
    task_runtime: object,
    max_concurrency: int,
    max_orchestration_concurrency: Optional[int],
) -> None:
    """把编排上限与运行时端口接到子代理（等价于 core.py 里原来的 4 行）。"""
    resolution = resolve_total(
        max_orchestration_concurrency, max_concurrency)
    setattr(subagents, "orchestration_limiter", OrchestrationLimiter(
        total=resolution.total or 0,
        task_active=lambda: len(getattr(task_runtime, "active_task_ids", ())),
        source=resolution.source.value,
        basis=resolution.basis,
    ))
    setattr(subagents, "runtime_task_port", task_runtime)
    # 启动时不打印"总上限 4 (derived)"这类装配细节：它是正常默认值，不是事件。
    # 只在**真的会限流**（总上限低于 max_concurrency）时提示一次。
    note = getattr(context, "note", None)
    if callable(note):
        for message in class_limits_note(
            max_concurrency=max_concurrency,
            max_orchestration_concurrency=max_orchestration_concurrency,
        ):
            note(message)
