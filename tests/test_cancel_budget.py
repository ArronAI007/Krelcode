"""取消收尾的时间预算（US1，见 quickstart.md §5 / contracts/cancel-budget.md）。"""

from __future__ import annotations

import asyncio
import time
from typing import List, Optional

from krelcode.decision.agent.turn.replay.cancel_budget import DEFAULT_CANCEL_FINISH_BUDGET_SECONDS, cancel_finish_budget_seconds
from krelcode.decision.agent.turn.replay.loop_runner import TurnLoopRunner
from krelcode.core.events import AgentEvent, ErrorClassified


class _AbortSignal:
    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self, reason: Optional[str] = None, action_only: bool = False) -> None:
        self.cancelled = True


class _HangingHost:
    """收尾阶段卡住的宿主替身（模拟下游不返回）。"""

    def __init__(self, budget: float, hang_emits: int = 1) -> None:
        self.cancel_finish_budget_seconds = budget
        self._turn_abort_signal = _AbortSignal()
        self.current_task_id = "task-1"
        self.repaired = False
        self.events: List[AgentEvent] = []
        self._hang_remaining = hang_emits

    def _repair_after_cancel(self) -> None:
        self.repaired = True

    async def _emit(self, event: AgentEvent) -> None:
        if self._hang_remaining > 0:
            self._hang_remaining -= 1
            await asyncio.sleep(30)
            return
        self.events.append(event)


def test_budget_resolution_order() -> None:
    class _Direct:
        cancel_finish_budget_seconds = 1.5

    class _Delivery:
        cancel_finish_budget_seconds = 2.5

    class _Settings:
        event_delivery = _Delivery()

    class _HostWithSettings:
        settings = _Settings()

    assert cancel_finish_budget_seconds(_Direct()) == 1.5
    assert cancel_finish_budget_seconds(_HostWithSettings()) == 2.5
    assert (
        cancel_finish_budget_seconds(object())
        == DEFAULT_CANCEL_FINISH_BUDGET_SECONDS)


def test_cancel_returns_within_budget() -> None:
    host = _HangingHost(budget=0.05)
    runner = TurnLoopRunner(
        host=host, turn_id="t1", max_steps=1, token_budget=None)

    started = time.monotonic()
    asyncio.run(runner._cancel_turn())
    elapsed = time.monotonic() - started

    assert elapsed < 5, "收尾卡住时取消必须自己返回，而不是跟着挂住"
    assert host.repaired is True, "历史修复必须在预算之外先行完成"
    assert host._turn_abort_signal.cancelled is True


def test_budget_exhausted_leaves_residual_and_visible_fact() -> None:
    host = _HangingHost(budget=0.05, hang_emits=1)
    runner = TurnLoopRunner(
        host=host, turn_id="t1", max_steps=1, token_budget=None)

    asyncio.run(runner._cancel_turn())

    assert runner.last_cancel_residual, "必须留下残留阶段而不是静默忽略"
    codes = [
        event.code for event in host.events
        if isinstance(event, ErrorClassified)]
    assert "cancel_finish_timeout" in codes, "超预算必须产生可观察事实"
    timeout_events = [
        event for event in host.events
        if isinstance(event, ErrorClassified)
        and event.code == "cancel_finish_timeout"]
    assert timeout_events[0].details["residual_state"]
    assert timeout_events[0].requires_user is True


def test_full_budget_completes_without_residual() -> None:
    host = _HangingHost(budget=5.0, hang_emits=0)
    runner = TurnLoopRunner(
        host=host, turn_id="t1", max_steps=1, token_budget=None)

    asyncio.run(runner._cancel_turn())

    assert runner.last_cancel_residual == ""
    assert not any(
        isinstance(event, ErrorClassified)
        and event.code == "cancel_finish_timeout"
        for event in host.events)
