"""审批决策值对象。

`Decision` 是"这一次工具调用能不能执行"的唯一结果形状，被策略层、治理层、审计与
诊断共同消费。它独立于策略实现存在，因此可以不被 `policy.py` 的实现细节牵连。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Optional

from ..contracts.approvals import ApprovalGrant

__all__ = ["ALLOW", "Decision", "deny", "with_rule_ids"]


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""
    policy_id: str = "runtime-approval"
    approval_id: str = ""
    grant: Optional[ApprovalGrant] = None
    matched_rule_ids: tuple[str, ...] = ()


ALLOW = Decision(True)


def deny(
    reason: str,
    *,
    policy_id: str = "runtime-approval",
    approval_id: str = "",
    matched_rule_ids: tuple[str, ...] = (),
) -> Decision:
    return Decision(
        False, reason, policy_id, approval_id,
        matched_rule_ids=matched_rule_ids)


def with_rule_ids(
    decision: Decision,
    rule_ids: tuple[str, ...],
) -> Decision:
    return replace(
        decision,
        matched_rule_ids=tuple(dict.fromkeys((
            *decision.matched_rule_ids,
            *rule_ids,
        ))),
    )
