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

from dataclasses import dataclass, replace
from typing import Iterable, Mapping, Optional

from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.orchestration_limit import LimitSource

__all__ = [
    "AgentQuota",
    "DEFAULT_SPAWN_TOOL",
    "LimitResolution",
    "SubagentNestingRejected",
    "agent_quota_for",
    "assert_no_nesting",
    "cap_application_budget",
    "resolve_total",
]

#: 派生工具名：子代理不得获得它（最多一层）。
DEFAULT_SPAWN_TOOL = "spawn_agent"


@dataclass(frozen=True)
class AgentQuota:
    """Per-agent-definition concurrency and per-task budget ceiling."""

    max_concurrent: int = 0
    max_tokens_per_task: int = 0
    max_cost_usd_per_task: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "max_concurrent", max(0, int(self.max_concurrent)))
        object.__setattr__(
            self, "max_tokens_per_task",
            max(0, int(self.max_tokens_per_task)))
        object.__setattr__(
            self, "max_cost_usd_per_task",
            max(0.0, float(self.max_cost_usd_per_task)))


def agent_quota_for(
    definition: str,
    quotas: Mapping[str, AgentQuota] | None,
    default: AgentQuota | None,
) -> AgentQuota:
    name = str(definition or "").strip()
    if quotas and name in quotas:
        return quotas[name]
    return default or AgentQuota()


def cap_application_budget(
    application: ApplicationRequest,
    quota: AgentQuota,
) -> ApplicationRequest:
    """Tighten the task budget with per-agent token/cost ceilings."""
    budget = application.budget
    max_tokens = budget.max_tokens
    if quota.max_tokens_per_task > 0:
        max_tokens = (
            min(max_tokens, quota.max_tokens_per_task)
            if max_tokens is not None else quota.max_tokens_per_task
        )
    max_cost = budget.max_cost_usd
    if quota.max_cost_usd_per_task > 0:
        max_cost = (
            min(max_cost, quota.max_cost_usd_per_task)
            if max_cost is not None else quota.max_cost_usd_per_task
        )
    if max_tokens == budget.max_tokens and max_cost == budget.max_cost_usd:
        return application
    return replace(
        application,
        budget=replace(budget, max_tokens=max_tokens, max_cost_usd=max_cost),
    )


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
