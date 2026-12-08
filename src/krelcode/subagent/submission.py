"""把子代理包装成运行时任务（提交载荷 + 执行器适配）。

本模块只认识 ``contracts`` 端口：``subagent`` 不允许 import ``runtime``，
真正的调度器由 ``bootstrap`` 注入。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from ..contracts.application import (
    ApplicationRequest,
    ApplicationRequestFactory,
    TaskShape,
)
from ..contracts.runtime_task import RuntimeTask

if TYPE_CHECKING:  # 只用于类型，避免把 manager 拉进依赖圈
    from .models import AgentHandle

__all__ = ["LoopTaskExecutor", "build_subagent_task"]

#: 子代理作为任务时的触发来源（与用户任务区分）。
SUBAGENT_TRIGGER = "subagent"


def build_subagent_task(
    *,
    agent_id: str,
    message: str,
    parent_task_id: str = "",
    origin_session_id: str = "",
    definition: str = "",
    delegation_id: str = "",
    turn_id: str = "",
    application_request: Optional[ApplicationRequest] = None,
) -> RuntimeTask:
    """构造子代理的 ``RuntimeTask``。

    ``task_id`` 复用 ``agent_id``（工具层语义不变），``parent_task_id`` 让运行时
    既有的级联取消/对账逻辑直接生效。
    """
    resolved_id = str(agent_id or "").strip()
    if not resolved_id:
        raise ValueError("子代理任务必须有 agent_id")
    application = application_request or ApplicationRequestFactory.from_input_source(
        SUBAGENT_TRIGGER,
        goal=message or "[subagent task]",
        task_shape=TaskShape.MULTI_AGENT,
    )
    parent = str(parent_task_id or "").strip()
    return RuntimeTask(
        turn_id=str(turn_id or f"{resolved_id}-turn"),
        message=message,
        application=application,
        task_id=resolved_id,
        business_task_id=resolved_id,
        runtime_execution_id=resolved_id,
        parent_task_id=parent,
        origin_session_id=str(origin_session_id or ""),
        # 幂等键 = agent_id：重复 spawn 同一 id 必须返回既有句柄（C-1.3）
        idempotency_key=f"subagent:{resolved_id}",
        metadata={
            "subagent": True,
            "agent_id": resolved_id,
            "definition": str(definition or ""),
            "delegation_id": str(delegation_id or ""),
        },
    )


@dataclass
class LoopTaskExecutor:
    """``RuntimeTaskExecutorPort`` 适配器：执行一次子代理 turn。

    真实的 turn 逻辑仍在 ``subagent.execution.run_handle``；这里只负责把
    "运行时调用我"翻译成"跑那个 AgentLoop"。
    """

    manager: Any
    handle: "AgentHandle"
    message: str = ""

    async def execute(self, task: RuntimeTask) -> str:
        from .execution import run_handle  # 延迟导入：避免循环

        message = self.message or task.message
        await run_handle(self.manager, self.handle, message)
        return str(self.handle.result or "")
