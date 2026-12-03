"""Durable task-runtime opening with an actionable failure for stale state.

Persisted task state carries frozen ``AgentContract`` values that are
re-validated on load.  State written by an older release (before the contract
freeze) therefore fails re-validation; a raw traceback from deep inside the
runtime is the wrong thing to show an operator, who needs to know which
directory is stale and what to run.
"""

from __future__ import annotations

from ...runtime.execution.task_runtime import LocalTaskRuntime
from ...runtime.execution.task_state_store import RuntimeStateStoreCorrupted
from .context import BuildStageError

__all__ = ["open_task_runtime"]


def open_task_runtime(**kwargs: object) -> LocalTaskRuntime:
    state_directory = kwargs.get("state_directory")
    try:
        return LocalTaskRuntime(**kwargs)  # type: ignore[arg-type]
    except RuntimeStateStoreCorrupted as exc:
        raise BuildStageError(
            "持久化任务状态与当前版本不兼容，无法安全恢复：\n"
            f"  {state_directory}\n"
            "  旧版本写入的 AgentContract 重新校验哈希失败（升级后的预期行为）。\n"
            "  推荐处置（只隔离无法读取的记录，已完成会话与记忆不受影响）：\n"
            "    krelcode doctor --quarantine-stale-state\n"
            "  或手动移走整个目录（会丢弃全部未完成任务历史）：\n"
            f"    mv {state_directory} {state_directory}.stale-$(date +%Y%m%d-%H%M%S)"
        ) from exc
