"""事件投递上界与隔离（US2 / Phase A，见 quickstart.md §1）。

这些用例守护的是"等待必须有出口"：任何订阅者的单次投递都不能无上界地
拖住 turn，失败必须变成**可观察事实**而不是静默跳过。
"""

from __future__ import annotations

import asyncio
import time

import pytest

from krelcode.core.event_dispatch import BoundedDispatcher, SubscriberPolicy
from krelcode.core.events import ErrorClassified, EventBus, RunStarted
from krelcode.core.settings import EventDeliverySettings

FAST = EventDeliverySettings(
    subscriber_timeout_seconds=0.05,
    stream_degrade_after_seconds=0.01,
    event_queue_size=8,
    journal_flush_timeout_seconds=0.5,
    cancel_finish_budget_seconds=0.5,
)


def _event(name: str = "hi") -> RunStarted:
    return RunStarted(user_input=name)


def test_duplicate_explicit_name_is_rejected() -> None:
    bus = EventBus()
    bus.subscribe(lambda event: None, policy=SubscriberPolicy(name="dup"))
    with pytest.raises(ValueError, match="重复注册"):
        bus.subscribe(
            lambda event: None, policy=SubscriberPolicy(name="dup"))


def test_critical_subscriber_must_bounded_and_preemptible() -> None:
    bus = EventBus()
    with pytest.raises(ValueError, match="timeout_seconds"):
        bus.subscribe(
            lambda event: None,
            policy=SubscriberPolicy(
                name="c1", timeout_seconds=0, critical=True))
    with pytest.raises(ValueError, match="executor"):
        bus.subscribe(
            lambda event: None,
            policy=SubscriberPolicy(
                name="c2", timeout_seconds=1, critical=True))


def test_hanging_subscriber_is_timed_out() -> None:
    async def run() -> tuple[float, list[str], list[ErrorClassified], EventBus]:
        bus = EventBus(delivery=FAST)
        seen: list[str] = []
        notices: list[ErrorClassified] = []

        async def hanging(event: object) -> None:
            await asyncio.sleep(30)

        async def healthy(event: object) -> None:
            seen.append(type(event).__name__)

        async def collector(event: object) -> None:
            if isinstance(event, ErrorClassified):
                notices.append(event)

        bus.subscribe(collector, policy=SubscriberPolicy(name="collector"))
        bus.subscribe(hanging, policy=SubscriberPolicy(
            name="hanging", timeout_seconds=0.05))
        bus.subscribe(healthy, policy=SubscriberPolicy(name="healthy"))
        started = time.monotonic()
        await bus.emit(_event())
        return time.monotonic() - started, seen, notices, bus

    elapsed, seen, notices, bus = asyncio.run(run())
    assert elapsed < 5, "超时没有生效：turn 被挂死的订阅者拖住"
    assert "RunStarted" in seen, "其余订阅者必须照常收到事件"
    codes = [notice.code for notice in notices]
    assert "subscriber_timeout" in codes
    assert any(
        health.last_failure_kind == "timeout" for health in bus.delivery_health())


def test_failures_stay_visible_and_subscriber_is_never_retired() -> None:
    """失败要一直可见、一直计数；订阅者**不会**被退订（退订不可恢复）。"""

    async def run() -> tuple[list[int], list[ErrorClassified], EventBus]:
        bus = EventBus(delivery=FAST)
        calls: list[int] = []
        notices: list[ErrorClassified] = []

        async def broken(event: object) -> None:
            calls.append(1)
            raise RuntimeError("boom")

        async def collector(event: object) -> None:
            if isinstance(event, ErrorClassified):
                notices.append(event)

        bus.subscribe(collector, policy=SubscriberPolicy(name="collector"))
        bus.subscribe(broken, policy=SubscriberPolicy(name="broken"))
        for _ in range(5):
            await bus.emit(_event())
        return calls, notices, bus

    calls, notices, bus = asyncio.run(run())

    assert len(calls) == 5, "订阅者不能被退订：每次事件都要继续投递"
    health = bus.delivery.health("broken")
    assert health.failure_count == 5, "失败要持续计数（可见性不靠单条事件）"
    assert bus.failure_count == 5
    codes = [notice.code for notice in notices]
    assert codes.count("subscriber_failed") == 1, (
        "同类失败只告警一次，避免告警风暴；计数负责体现持续性")
    assert "subscriber_isolated" not in codes, "不再有永久退订这条路径"


def test_failure_notice_repeats_after_recovery() -> None:
    """恢复后再次失败必须重新告警（否则一次告警会掩盖后续故障）。"""

    async def run() -> list[str]:
        bus = EventBus(delivery=FAST)
        failing = {"on": True}
        notices: list[ErrorClassified] = []
        order: list[str] = []

        async def flaky(event: object) -> None:
            if failing["on"]:
                raise RuntimeError("boom")
            order.append(type(event).__name__)

        async def collector(event: object) -> None:
            if isinstance(event, ErrorClassified):
                notices.append(event)

        bus.subscribe(collector, policy=SubscriberPolicy(name="collector"))
        bus.subscribe(flaky, policy=SubscriberPolicy(name="flaky"))

        await bus.emit(_event())
        failing["on"] = False
        await bus.emit(_event())
        failing["on"] = True
        await bus.emit(_event())
        return [notice.code for notice in notices]

    codes = asyncio.run(run())
    assert codes.count("subscriber_failed") == 2, "复发必须再次可见"


def test_critical_subscriber_failure_fails_closed() -> None:
    async def run() -> None:
        bus = EventBus(delivery=FAST)

        async def failing(event: object) -> None:
            raise RuntimeError("audit unavailable")

        bus.subscribe(failing, policy=SubscriberPolicy(
            name="audit", critical=True, timeout_seconds=0.05))
        await bus.emit(_event())

    with pytest.raises(RuntimeError, match="audit unavailable"):
        asyncio.run(run())


def test_sync_slow_is_reported_not_killed() -> None:
    async def run() -> tuple[list[ErrorClassified], EventBus]:
        bus = EventBus(delivery=FAST)
        notices: list[ErrorClassified] = []

        def slow(event: object) -> None:
            time.sleep(0.03)

        async def collector(event: object) -> None:
            if isinstance(event, ErrorClassified):
                notices.append(event)

        bus.subscribe(collector, policy=SubscriberPolicy(name="collector"))
        bus.subscribe(slow, policy=SubscriberPolicy(
            name="slow", timeout_seconds=0.01))
        await bus.emit(_event())
        return notices, bus

    notices, bus = asyncio.run(run())
    assert any(notice.code == "subscriber_slow" for notice in notices)
    health = bus.delivery.health("slow")
    assert health.sync_slow_count >= 1


def test_strict_mode_still_raises() -> None:
    async def run() -> None:
        bus = EventBus(strict=True, delivery=FAST)

        async def hanging(event: object) -> None:
            await asyncio.sleep(30)

        bus.subscribe(hanging, policy=SubscriberPolicy(
            name="hanging", timeout_seconds=0.02))
        await bus.emit(_event())

    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        asyncio.run(run())


def test_delivery_order_is_preserved() -> None:
    async def run() -> list[str]:
        bus = EventBus(delivery=FAST)
        order: list[str] = []

        async def hanging(event: object) -> None:
            if type(event).__name__ != "RunStarted":
                return
            await asyncio.sleep(5)

        def first(event: object) -> None:
            if isinstance(event, RunStarted):
                order.append("first")

        def last(event: object) -> None:
            if isinstance(event, RunStarted):
                order.append("last")

        bus.subscribe(first, policy=SubscriberPolicy(name="first"))
        bus.subscribe(hanging, policy=SubscriberPolicy(
            name="hanging", timeout_seconds=0.01))
        bus.subscribe(last, policy=SubscriberPolicy(name="last"))
        await bus.emit(_event())
        return order

    assert asyncio.run(run()) == ["first", "last"]


def test_thread_executor_can_be_timed_out() -> None:
    async def run() -> SubscriberPolicy:
        dispatcher = BoundedDispatcher(FAST)
        policy = SubscriberPolicy(
            name="io", timeout_seconds=0.02, executor="thread")
        dispatcher.validate(policy, _blocking)
        outcome = await dispatcher.deliver(_blocking, policy, object())
        assert outcome is not None
        assert outcome.kind == "timeout"
        return policy

    asyncio.run(run())


def _blocking(event: object) -> None:
    time.sleep(0.2)
