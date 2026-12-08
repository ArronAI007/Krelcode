"""编排上限的可读投影（任务 + 子代理共享一条上限）。

纯数据 + 纯函数：不 import IO/时钟；`total=None` 表示**显式不设上限**。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Mapping

__all__ = ["LimitSource", "OrchestrationLimitView"]


class LimitSource(str, Enum):
    CONFIGURED = "configured"
    DERIVED = "derived"
    DISABLED = "disabled"


@dataclass(frozen=True)
class OrchestrationLimitView:
    """某一时刻的编排上限与占用。

    不变量：``total is None`` ⇔ ``source == DISABLED``（"不设上限"必须被显式标注，
    不能靠 0 或缺失来表达）。
    """

    total: int | None = None
    active_tasks: int = 0
    active_subagents: int = 0
    queued: int = 0
    source: LimitSource | str = LimitSource.DERIVED
    default_basis: str = ""
    #: 实际生效的活动上限：``total`` 为空（不设总上限）时等于各类上限之和。
    effective_total: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", LimitSource(self.source))
        if self.total is not None:
            object.__setattr__(self, "total", max(0, int(self.total)))
        for name in ("active_tasks", "active_subagents", "queued"):
            object.__setattr__(self, name, max(0, int(getattr(self, name))))
        if (self.total is None) != (self.source is LimitSource.DISABLED):
            raise ValueError(
                "OrchestrationLimitView.total=None 必须且只能与 source=disabled 搭配")
        if self.effective_total is not None:
            object.__setattr__(
                self, "effective_total", max(0, int(self.effective_total)))
        object.__setattr__(self, "default_basis", str(self.default_basis or ""))

    @property
    def active_total(self) -> int:
        return self.active_tasks + self.active_subagents

    @property
    def ceiling(self) -> int | None:
        """实际封顶：有总上限用它，否则用有效总上限（各类之和）。"""
        return self.total if self.total is not None else self.effective_total

    @property
    def saturated(self) -> bool:
        ceiling = self.ceiling
        if ceiling is None:
            return False
        return self.active_total >= ceiling

    def as_dict(self) -> Mapping[str, object]:
        return {
            "total": self.total,
            "active_tasks": self.active_tasks,
            "active_subagents": self.active_subagents,
            "queued": self.queued,
            "source": LimitSource(self.source).value,
            "default_basis": self.default_basis,
            "effective_total": self.effective_total,
        }
