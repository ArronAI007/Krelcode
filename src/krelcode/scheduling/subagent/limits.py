"""子代理的编排上限解析与嵌套拒绝。

为什么在这里：``subagent`` 包不允许 import ``runtime``（依赖白名单），所以上限的
**数值解析**放在本包，**执行**仍由 runtime 的调度器负责；两者只共享 ``contracts``。

约定（见 ``contracts/subagent-submission.md`` §3）：

| 配置 | 有效值 | source |
|---|---|---|
| 键缺失（``None``） | ``max_concurrency + 2`` | derived |
| ``> 0`` | 该值 | configured |
| ``= 0`` | ``None`` | disabled（必须提示） |
| ``< 0`` | 记配置问题，按 derived | derived |
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

from krelcode.contracts.orchestration_limit import LimitSource

__all__ = [
    "DEFAULT_SPAWN_TOOL",
    "LimitResolution",
    "SubagentNestingRejected",
    "assert_no_nesting",
    "resolve_total",
]

#: 派生工具名：子代理不得获得它（最多一层）。
DEFAULT_SPAWN_TOOL = "spawn_agent"


class SubagentNestingRejected(ValueError):
    """子代理请求派生：明确拒绝，不消耗任何槽位。"""


@dataclass(frozen=True)
class LimitResolution:
    total: Optional[int]
    source: LimitSource
    issue: str = ""
    basis: str = ""

    @property
    def disabled(self) -> bool:
        return self.total is None


def resolve_total(
    raw: Optional[int],
    max_concurrency: int,
) -> LimitResolution:
    """把配置值解析成有效上限（``None`` 表示显式不设上限）。

    ``raw is None`` 是"键缺失"，与"显式写 0"必须区分：前者推导默认值，
    后者是用户明确要求不设上限。
    """
    concurrency = max(1, int(max_concurrency))
    if raw is None:
        total = concurrency + 2
        return LimitResolution(
            total=total,
            source=LimitSource.DERIVED,
            basis=f"max_concurrency+2={total}",
        )
    value = int(raw)
    if value < 0:
        total = concurrency + 2
        return LimitResolution(
            total=total,
            source=LimitSource.DERIVED,
            issue=(
                f"max_orchestration_concurrency 不能为负（{value}）；"
                f"已按 max_concurrency+2={total} 推导"),
            basis=f"max_concurrency+2={total}",
        )
    if value == 0:
        return LimitResolution(total=None, source=LimitSource.DISABLED)
    return LimitResolution(total=value, source=LimitSource.CONFIGURED)


def assert_no_nesting(
    definition_name: str,
    allowed_tools: Iterable[str] | None,
    *,
    spawn_tool: str = DEFAULT_SPAWN_TOOL,
) -> None:
    """子代理定义里出现派生工具就报错（装配期校验 + 派生期兜底）。"""
    tools = {str(name) for name in (allowed_tools or ())}
    if spawn_tool not in tools:
        return
    raise SubagentNestingRejected(
        f"子代理定义 {definition_name or '<anonymous>'} 声明了派生工具 "
        f"{spawn_tool!r}，但子代理最多一层（不能派生子代理）。"
        "替代做法：由父任务直接派生多个子代理，并把并行工作分给它们。"
    )
