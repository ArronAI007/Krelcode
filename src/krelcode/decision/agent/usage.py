"""用量统计：EventBus 旁路订阅者，累计 LLM 调用的 token 用量。

数据源是 LLMResponseReceived 事件的 usage 字段（llm 层已规范化为
input_tokens/output_tokens/total_tokens；provider 拿不到时为空 dict，
统计自然为 0——不估算、不造假）。
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Callable, Dict, Optional, Protocol

from krelcode.contracts.cost_governance import CostDimensions
from krelcode.core.events import EventBus, LLMResponseReceived, RunStarted
from krelcode.core.events import AgentEvent
from .pricing import estimate_cost, match_pricing


@dataclass
class UsageTotals:
    calls: int = 0
    input: int = 0
    output: int = 0
    total: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    cost: float = 0.0        # USD，估算

    def add(self, usage: Dict[str, int]) -> None:
        self.calls += 1
        self.input += int(usage.get("input_tokens", 0) or 0)
        self.output += int(usage.get("output_tokens", 0) or 0)
        self.total += int(usage.get("total_tokens", 0) or 0)
        self.cache_read += int(usage.get("cache_read", 0) or 0)
        self.cache_creation += int(usage.get("cache_creation", 0) or 0)

    def text(self) -> str:
        base = (f"LLM 调用 {self.calls} 次 · input {self.input} · "
                f"output {self.output} · total {self.total} tokens")
        if self.cache_read or self.cache_creation:
            base += (f" · cache 读 {self.cache_read} / 写 {self.cache_creation}")
        return base


class ModelCostLedgerPort(Protocol):
    def record_model_usage(
        self,
        *,
        tokens: int,
        amount_usd: float,
        dimensions: CostDimensions,
        source_system: str = ...,
        object_id: str = ...,
        entry_id: str = ...,
        attempt_id: str = ...,
        call_id: str = ...,
        usage_known: bool = ...,
        metadata: Dict[str, object] | None = ...,
    ) -> object: ...


class UsageTracker:
    def __init__(
        self,
        model: Optional[str] = None,
        *,
        cost_ledger: ModelCostLedgerPort | None = None,
        dimensions_provider: Callable[[], CostDimensions] | None = None,
    ) -> None:
        self.model = model             # 用于成本估算；None/未知 → 不算钱
        self.session = UsageTotals()   # 进程内累计
        self.turn = UsageTotals()      # 当前/最近一轮
        self.cost_ledger = cost_ledger
        self.dimensions_provider = dimensions_provider
        self._seen_model_calls: set[str] = set()

    def attach_cost_ledger(
        self,
        ledger: ModelCostLedgerPort,
        dimensions_provider: Callable[[], CostDimensions],
    ) -> None:
        self.cost_ledger = ledger
        self.dimensions_provider = dimensions_provider

    def attach(self, bus: EventBus) -> None:
        bus.subscribe(self.on_event)

    def on_event(self, event: AgentEvent) -> None:
        if isinstance(event, RunStarted):
            self.turn = UsageTotals()
        elif isinstance(event, LLMResponseReceived):
            event_key = self._model_event_key(event)
            if event_key and event_key in self._seen_model_calls:
                return
            if event_key:
                self._seen_model_calls.add(event_key)
            self.session.add(event.usage)
            self.turn.add(event.usage)
            cost = estimate_cost(self.model, event.usage)
            if cost is not None:
                self.session.cost += cost
                self.turn.cost += cost
            if (
                self.cost_ledger is not None
                and self.dimensions_provider is not None
            ):
                tokens = int(event.usage.get(
                    "total_tokens",
                    int(event.usage.get("input_tokens", 0) or 0)
                    + int(event.usage.get("output_tokens", 0) or 0),
                ) or 0)
                self.cost_ledger.record_model_usage(
                    tokens=tokens,
                    amount_usd=0.0 if cost is None else cost,
                    dimensions=self.dimensions_provider(),
                    source_system="usage-tracker",
                    object_id=(
                        event.business_task_id
                        or event.runtime_execution_id
                        or event.task_id),
                    entry_id=(
                        f"model-attempt-{event.attempt_id}"
                        if event.attempt_id
                        else f"model-call-{event_key}"
                        if event_key else ""),
                    attempt_id=event.attempt_id,
                    call_id=event.call_id,
                    usage_known=cost is not None,
                    metadata={
                        "model": str(self.model or ""),
                        "cost_estimated": cost is not None,
                        "ledger_role": "usage_tracker_compatibility",
                        "business_task_id": event.business_task_id,
                        "runtime_execution_id": event.runtime_execution_id,
                        "step": event.step,
                    },
                )

    @staticmethod
    def _model_event_key(event: LLMResponseReceived) -> str:
        if event.attempt_id:
            return event.attempt_id
        if not event.call_id:
            return ""
        if event.step > 0:
            return f"{event.call_id}:step:{event.step}"
        digest = hashlib.sha256(
            repr(event.message).encode("utf-8")).hexdigest()[:16]
        return f"{event.call_id}:message:{digest}"

    @property
    def cost_usd(self) -> Optional[float]:
        """会话累计成本估算；模型不在价目表时返回 None（不造假）。"""
        if match_pricing(self.model) is None:
            return None
        return round(self.session.cost, 6)

    @property
    def turn_cost_usd(self) -> Optional[float]:
        """最近一轮成本估算；模型不在价目表时返回 None。"""
        if match_pricing(self.model) is None:
            return None
        return round(self.turn.cost, 6)

    def cost_note(self) -> str:
        cost = self.cost_usd
        if cost is None:
            return ""
        return f" · 估算成本 ${cost:.4f}（内置价目表，仅供参考）"

    def summary(self) -> str:
        return f"{self.session.text()}（本轮: {self.turn.text()}）{self.cost_note()}"
