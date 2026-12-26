"""子代理的编排接线（Mixin）：把 spawn 变成一次运行时提交。

放在 Mixin 而不是 ``manager.py``：那个文件已到 823 行登记上限，新逻辑必须落新模块。
本模块只依赖 ``contracts`` 端口；实现（``LocalTaskRuntime``）由 ``bootstrap`` 注入。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Optional

from krelcode.contracts.runtime_ports import RuntimeTaskRuntimePort

from .submission import LoopTaskExecutor, build_subagent_task

if TYPE_CHECKING:
    from .models import AgentHandle

__all__ = ["SubagentOrchestrationMixin"]


class SubagentOrchestrationMixin:
    """把"启动一个子代理"翻译成"提交一个运行时任务"。

    没有注入 ``runtime_task_port`` 时回落旧的裸任务路径（SDK/单测场景），
    并在 handle 上标注 ``orchestrated=False``，让上层知道它没进闸门。
    """

    #: 由 bootstrap 注入；None = 未接编排（回落旧路径）。
    runtime_task_port: Optional[RuntimeTaskRuntimePort] = None

    # 由 SubagentControlMixin 提供（回落路径用）
    _run: Any
    _set_state: Any
    is_running: Any

    async def _start_subagent(self, handle: "AgentHandle", message: str) -> None:
        port = getattr(self, "runtime_task_port", None)
        if port is None or getattr(handle, "inline", False):
            handle.orchestrated = False
            handle.task_obj = asyncio.create_task(self._run(handle, message))
            return

        # 派生期兜底：子代理不得再派生（定义里声明派生工具直接拒绝，不占槽）。
        from .limits import assert_no_nesting

        contract = getattr(handle, "agent_contract", None)
        allowed = None
        if contract is not None:
            allowed = tuple(getattr(
                getattr(contract, "authority", None), "allowed_tools", ()) or ())
        assert_no_nesting(str(getattr(handle, "definition", "") or ""), allowed)

        parent_task_id = str(getattr(handle, "origin_task_id", "") or "")
        task = build_subagent_task(
            agent_id=handle.id,
            message=message,
            parent_task_id=parent_task_id,
            definition=str(getattr(handle, "definition", "") or ""),
            delegation_id=str(getattr(
                getattr(handle, "delegation_contract", None),
                "delegation_id", "") or ""),
            application_request=getattr(handle, "application_request", None),
        )
        runtime_handle = port.submit(
            task, LoopTaskExecutor(self, handle, message))
        handle.orchestrated = True
        handle.runtime_task_id = runtime_handle.task_id
        # 保持既有语义：``handle.task_obj`` 仍代表"这个子代理的生命周期"，
        # 只是现在等价于"等运行时任务结束"。
        handle.task_obj = asyncio.create_task(
            self._await_runtime_handle(runtime_handle, handle))

    async def _bounded_shutdown(
        self,
        active: Any,
        active_tasks: Any,
    ) -> None:
        """关停时对子代理收尾设上限；超预算留可见终态（不假装收完）。"""
        from .contracts import STATUS_KILLED

        budget = float(getattr(self, "cancel_finish_budget_seconds", 10.0) or 0.0)
        try:
            if budget > 0:
                await asyncio.wait_for(
                    asyncio.gather(*active_tasks, return_exceptions=True),
                    timeout=budget)
            else:
                await asyncio.gather(*active_tasks, return_exceptions=True)
        except asyncio.TimeoutError:
            for handle in active:
                if self.is_running(handle):
                    await self._set_state(
                        handle, STATUS_KILLED,
                        "shutdown timeout; pending reconcile")

    async def _await_runtime_handle(
        self,
        runtime_handle: Any,
        handle: "AgentHandle",
    ) -> None:
        try:
            await runtime_handle.wait()
        finally:
            # 编排模式下槽位由运行时队列决定；这里只保证句柄生命周期收口。
            release = getattr(self, "_release_slots", None)
            if callable(release):
                release(handle)
