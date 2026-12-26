"""嵌套派生必须被明确拒绝（Wave D，SC-008）。

当前子代理工具集本就不含 `spawn_agent`；本用例把它从"隐式缺失"变成
"显式契约 + 报错且不占槽"。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple

import pytest

from krelcode.core.messages import Message
from krelcode.decision.llm.base import ProviderCapabilities, StreamFinished
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.scheduling.subagent.limits import SubagentNestingRejected, assert_no_nesting
from krelcode.scheduling.subagent.manager import SubagentManager


class _DoneProvider:
    name = "done"
    model = "done-model"
    capabilities = ProviderCapabilities()

    async def stream(self, messages, tools=None):
        yield StreamFinished(
            Message.assistant("done"), finish_reason="stop", usage={})


def test_definition_requiring_spawn_tool_is_rejected() -> None:
    with pytest.raises(SubagentNestingRejected, match="最多一层"):
        assert_no_nesting("researcher", ["read_file", "spawn_agent"])


def test_nesting_error_explains_alternative() -> None:
    with pytest.raises(SubagentNestingRejected) as caught:
        assert_no_nesting("lead", ["spawn_agent"])
    message = str(caught.value)
    assert "父任务直接派生" in message, "报错必须给出替代做法"


def test_rejection_consumes_no_slot(tmp_path: Path) -> None:
    """拒绝发生在提交之前：runtime 里不应出现任务记录。"""
    async def scenario() -> Tuple[int, int]:
        runtime = LocalTaskRuntime()
        manager = SubagentManager(
            llm=_DoneProvider(),
            tool_factory=lambda: [],
            tool_context=ToolContext(
                workspace_root=tmp_path, sandbox_enabled=False),
            policy=AllowAllPolicy(),
        )
        manager.runtime_task_port = runtime  # type: ignore[assignment]

        @dataclass
        class _Handle:
            id: str = "agent-nested"
            definition: str = "nested"

            class agent_contract:  # noqa: N801 - 模拟合同结构
                class authority:  # noqa: N801
                    allowed_tools = ("read_file", "spawn_agent")

        with pytest.raises(SubagentNestingRejected):
            await manager._start_subagent(_Handle(), "嵌套任务")  # type: ignore[arg-type]

        tasks = tuple(runtime.list_tasks())
        return len(tasks), len(runtime.active_task_ids)

    tasks, active = asyncio.run(scenario())
    assert (tasks, active) == (0, 0), "被拒绝的派生不得占槽或进队列"
