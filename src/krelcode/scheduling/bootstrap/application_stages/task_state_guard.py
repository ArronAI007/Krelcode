"""Durable task-runtime opening with an actionable failure for stale state.

Persisted task state carries frozen ``AgentContract`` values that are
re-validated on load.  State written by an older release (before the contract
freeze) therefore fails re-validation; a raw traceback from deep inside the
runtime is the wrong thing to show an operator, who needs to know which
directory is stale and what to run.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Optional

from krelcode.scheduling.runtime.execution.task_event_commit import attach_event_committer
from krelcode.scheduling.runtime.execution.task_runtime import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.task_state_store import RuntimeStateStoreCorrupted
from .context import BuildStageError

__all__ = ["open_task_runtime"]


def open_task_runtime(
    *,
    state_directory: Optional[Path],
    factory: Callable[[], LocalTaskRuntime],
) -> LocalTaskRuntime:
    try:
        runtime = factory()
        # 事件落盘走"有序单写者 + flush 栅栏"：非关键事件的 state 快照不再
        # 阻塞 emit 热路径；终态/审批/副作用前由 flush_journal 保证落盘。
        attach_event_committer(runtime)
        # 启动期收口"取消收尾超预算"的任务：只在物理任务确实结束后才把
        # CANCELLING 变成 CANCELLED，并留下可审计的迁移（T026）。
        runtime.reconcile_pending_cancels()
        return runtime
    except RuntimeStateStoreCorrupted as exc:
        raise BuildStageError(
            "持久化任务状态与当前版本不兼容，无法安全恢复：\n"
            f"  {state_directory}\n"
            "  旧版本写入的 AgentContract 无法重新校验（升级后的预期行为）。\n"
            "  先试身份迁移（只重算 hash/id，不改语义，保留任务历史）：\n"
            "    krelcode doctor --migrate-task-state\n"
            "  仍无法读取时再隔离（只移走读不了的记录，会话与记忆不受影响）：\n"
            "    krelcode doctor --quarantine-stale-state\n"
            "  或手动移走整个目录（会丢弃全部未完成任务历史）：\n"
            f"    mv {state_directory} {state_directory}.stale-$(date +%Y%m%d-%H%M%S)"
        ) from exc
