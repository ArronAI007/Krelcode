"""Cross-turn task progress and stalled-loop signals."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Sequence


@dataclass(frozen=True)
class TurnProgressSample:
    turn_id: str
    cumulative_cost_usd: float = 0.0
    retry_count: int = 0
    new_fact_count: int = 0
    tool_signatures: tuple[str, ...] = ()
    plan_revision_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("turn_id", "plan_revision_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.turn_id:
            raise ValueError("TurnProgressSample.turn_id 不能为空")
        object.__setattr__(
            self,
            "cumulative_cost_usd",
            max(0.0, float(self.cumulative_cost_usd)),
        )
        for name in ("retry_count", "new_fact_count"):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self,
            "tool_signatures",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.tool_signatures
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class TaskNoProgressPolicy:
    window_turns: int = 4
    no_fact_turn_threshold: int = 3
    repeated_tool_threshold: int = 3
    retry_threshold: int = 3
    minimum_cost_slope_usd_per_turn: float = 0.01

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "window_turns", max(2, int(self.window_turns)))
        object.__setattr__(
            self,
            "no_fact_turn_threshold",
            max(2, int(self.no_fact_turn_threshold)),
        )
        for name in ("repeated_tool_threshold", "retry_threshold"):
            object.__setattr__(
                self, name, max(1, int(getattr(self, name))))
        object.__setattr__(
            self,
            "minimum_cost_slope_usd_per_turn",
            max(0.0, float(self.minimum_cost_slope_usd_per_turn)),
        )


@dataclass(frozen=True)
class TaskNoProgressDecision:
    stalled: bool
    reason: str = ""
    consecutive_no_fact_turns: int = 0
    repeated_tool_signature: str = ""
    repeated_tool_count: int = 0
    retry_count: int = 0
    cost_slope_usd_per_turn: float = 0.0
    action: str = "continue"
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "consecutive_no_fact_turns",
            "repeated_tool_count",
            "retry_count",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self,
            "cost_slope_usd_per_turn",
            max(0.0, float(self.cost_slope_usd_per_turn)),
        )
        object.__setattr__(self, "stalled", bool(self.stalled))
        for name in ("reason", "repeated_tool_signature", "action"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "stalled": self.stalled,
            "reason": self.reason,
            "consecutive_no_fact_turns": self.consecutive_no_fact_turns,
            "repeated_tool_signature": self.repeated_tool_signature,
            "repeated_tool_count": self.repeated_tool_count,
            "retry_count": self.retry_count,
            "cost_slope_usd_per_turn": self.cost_slope_usd_per_turn,
            "action": self.action,
            "metadata": dict(self.metadata),
        }


class TaskNoProgressDetector:
    """Combine Turn progress, Tool repetition, retries and cost growth."""

    def __init__(self, policy: TaskNoProgressPolicy | None = None) -> None:
        self.policy = policy or TaskNoProgressPolicy()

    def inspect(
        self,
        samples: Sequence[TurnProgressSample],
    ) -> TaskNoProgressDecision:
        recent = tuple(samples[-self.policy.window_turns:])
        if not recent:
            return TaskNoProgressDecision(stalled=False)
        no_fact_turns = 0
        for sample in reversed(recent):
            if sample.new_fact_count > 0:
                break
            no_fact_turns += 1
        signatures = Counter(
            signature for sample in recent
            for signature in sample.tool_signatures
        )
        signature, repeat_count = (
            signatures.most_common(1)[0] if signatures else ("", 0))
        retry_count = max(sample.retry_count for sample in recent)
        cost_slope = _cost_slope(recent)
        enough_no_facts = (
            no_fact_turns >= self.policy.no_fact_turn_threshold)
        repeated_tools = (
            repeat_count >= self.policy.repeated_tool_threshold)
        retry_pressure = retry_count >= self.policy.retry_threshold
        cost_pressure = (
            cost_slope >= self.policy.minimum_cost_slope_usd_per_turn)
        stalled = (
            enough_no_facts
            and (repeated_tools or retry_pressure or cost_pressure)
        )
        reasons: list[str] = []
        if enough_no_facts:
            reasons.append(
                f"no new task fact for {no_fact_turns} turns")
        if repeated_tools:
            reasons.append(
                f"tool {signature} repeated {repeat_count} times")
        if retry_pressure:
            reasons.append(f"retry count reached {retry_count}")
        if cost_pressure:
            reasons.append(
                f"cost slope reached {cost_slope:.6f} USD/turn")
        return TaskNoProgressDecision(
            stalled=stalled,
            reason="; ".join(reasons) if stalled else "",
            consecutive_no_fact_turns=no_fact_turns,
            repeated_tool_signature=signature if repeated_tools else "",
            repeated_tool_count=repeat_count,
            retry_count=retry_count,
            cost_slope_usd_per_turn=cost_slope,
            action="pause_and_checkpoint" if stalled else "continue",
            metadata={
                "window_turns": len(recent),
                "turn_ids": [sample.turn_id for sample in recent],
            },
        )


def _cost_slope(samples: Sequence[TurnProgressSample]) -> float:
    if len(samples) < 2:
        return 0.0
    first = samples[0].cumulative_cost_usd
    last = samples[-1].cumulative_cost_usd
    return max(0.0, (last - first) / max(1, len(samples) - 1))


__all__ = [
    "TaskNoProgressDecision",
    "TaskNoProgressDetector",
    "TaskNoProgressPolicy",
    "TurnProgressSample",
]
