"""有界事件投递原语：每个订阅者的等待都必须有出口。

为什么单独成模块：``core/events.py`` 已接近 800 行上限，而"每次投递都有超时、
超时算一次失败、失败到阈值就隔离、隔离要可见"是一组独立不变量，混进事件定义里
会让两者都难测。

约束：

* 只依赖 ``core``（本包内部）；禁止向上引用 ``agent``/``runtime`` 等。
* 分发顺序 = 注册顺序：超时或隔离都不会让事件重排。
* 同步 handler 无法被 Python 抢占，因此只做**计量**（``sync_slow``），
  需要可超时的同步 sink 必须显式声明 ``executor="thread"``。
"""

from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Literal, Optional, Tuple, Union

from .settings import EventDeliverySettings

EventHandlerLike = Callable[[Any], Union[None, Awaitable[None]]]
FailureKind = Literal["timeout", "exception", "sync_slow"]
ExecutorKind = Literal["inline", "thread"]

__all__ = [
    "BoundedDispatcher",
    "DeliveryFailure",
    "EventDeliveryError",
    "ensure_delivery_ready",
    "DeliveryHealth",
    "ExecutorKind",
    "FailureKind",
    "SubscriberPolicy",
]


@dataclass(frozen=True)
class SubscriberPolicy:
    """一个订阅者的投递策略。

    不变量（违反即注册期失败，启动期报错而不是运行期才炸）：

    1. ``name`` 非空且在同一总线内唯一；
    2. ``critical=True`` 必须有超时上界（``timeout_seconds > 0``）；
    3. ``critical=True`` 必须可抢占：handler 是 async，或 ``executor="thread"``。
    """

    name: str
    timeout_seconds: float = 5.0
    isolation_threshold: int = 3
    rebuildable: bool = True
    executor: ExecutorKind = "inline"
    critical: bool = False

    def __post_init__(self) -> None:
        name = str(self.name or "").strip()
        if not name:
            raise ValueError("SubscriberPolicy.name 不能为空")
        object.__setattr__(self, "name", name)
        timeout = float(self.timeout_seconds)
        if timeout < 0:
            raise ValueError(
                f"SubscriberPolicy({name}) 的 timeout_seconds 不能为负: {timeout}")
        object.__setattr__(self, "timeout_seconds", timeout)
        object.__setattr__(
            self, "isolation_threshold",
            max(1, int(self.isolation_threshold)))
        if self.critical and timeout <= 0:
            raise ValueError(
                f"SubscriberPolicy({name}) 是 critical，必须设 timeout_seconds > 0")
        if self.executor not in ("inline", "thread"):
            raise ValueError(
                f"SubscriberPolicy({name}) 的 executor 非法: {self.executor}")


@dataclass
class DeliveryHealth:
    """一个订阅者的投递健康度（可变，由 dispatcher 独占更新）。"""

    subscriber: str
    consecutive_failures: int = 0
    last_failure_kind: str = ""
    last_failure_at: float = 0.0
    isolated: bool = False
    dropped_events: int = 0
    sync_slow_count: int = 0

    def record_success(self) -> None:
        self.consecutive_failures = 0

    def record_failure(self, kind: FailureKind, now: float) -> None:
        self.consecutive_failures += 1
        self.last_failure_kind = kind
        self.last_failure_at = now

    def as_dict(self) -> dict[str, object]:
        return {
            "subscriber": self.subscriber,
            "consecutive_failures": self.consecutive_failures,
            "last_failure_kind": self.last_failure_kind,
            "last_failure_at": self.last_failure_at,
            "isolated": self.isolated,
            "dropped_events": self.dropped_events,
            "sync_slow_count": self.sync_slow_count,
        }


@dataclass(frozen=True)
class DeliveryFailure:
    """一次投递失败（含告警型失败 ``sync_slow``）。"""

    subscriber: str
    kind: FailureKind
    error: Optional[BaseException] = None
    isolated: bool = False
    critical: bool = False
    detail: str = ""

    @property
    def is_warning(self) -> bool:
        return self.kind == "sync_slow"


class EventDeliveryError(RuntimeError):
    """订阅者策略在装配期就不成立（重复命名 / 关键订阅者不可抢占 / 缺失）。"""


class BoundedDispatcher:
    """给每个订阅者的每次投递加上界，并维护隔离状态。"""

    def __init__(
        self,
        settings: Optional[EventDeliverySettings] = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings or EventDeliverySettings()
        self._clock = clock
        self._health: dict[str, DeliveryHealth] = {}
        self._policy_by_name: dict[str, SubscriberPolicy] = {}
        self._auto_names = 0

    # -- policy ------------------------------------------------------------
    def policy_for(
        self,
        handler: object,
        *,
        name: str = "",
    ) -> SubscriberPolicy:
        base = str(name or "").strip() or _handler_name(handler)
        # 未显式命名的订阅者（例如直接 subscribe(list.append)）可能重名；
        # 自动名必须唯一，否则同一 builtin 的两次订阅会互相挤掉健康度。
        self._auto_names += 1
        resolved = f"{base}#{self._auto_names}"
        return SubscriberPolicy(
            name=resolved,
            timeout_seconds=self.settings.subscriber_timeout_seconds,
            isolation_threshold=self.settings.subscriber_isolation_threshold,
            rebuildable=True,
            executor="inline",
            critical=False,
        )

    def validate(self, policy: SubscriberPolicy, handler: object) -> None:
        """注册期校验 C-1.1 / C-1.2。"""
        if policy.name in self._health:
            raise ValueError(
                f"SubscriberPolicy.name 重复注册: {policy.name}")
        if not policy.critical:
            return
        if policy.timeout_seconds <= 0:
            raise ValueError(
                f"critical 订阅者 {policy.name} 必须有超时上界")
        if policy.executor == "thread":
            return
        if not _is_async_handler(handler):
            raise ValueError(
                f"critical 订阅者 {policy.name} 是同步 handler 且 executor=inline，"
                "无法保证收尾上界；请改用 async handler 或 executor='thread'")

    # -- health ------------------------------------------------------------
    def health(self, name: str) -> DeliveryHealth:
        key = str(name or "")
        existing = self._health.get(key)
        if existing is not None:
            return existing
        created = DeliveryHealth(subscriber=key)
        self._health[key] = created
        return created

    def register(self, policy: SubscriberPolicy) -> DeliveryHealth:
        self._policy_by_name[policy.name] = policy
        return self.health(policy.name)

    def unregister(self, name: str) -> None:
        """释放名字，允许同一 handler/名称重新注册。"""
        key = str(name or "")
        self._health.pop(key, None)
        self._policy_by_name.pop(key, None)

    def policies(self) -> Tuple[SubscriberPolicy, ...]:
        return tuple(self._policy_by_name.values())

    def policy_named(self, name: str) -> Optional[SubscriberPolicy]:
        return self._policy_by_name.get(str(name or ""))

    def reset(self, name: str) -> bool:
        health = self._health.get(str(name or ""))
        if health is None:
            return False
        health.isolated = False
        health.consecutive_failures = 0
        return True

    def healths(self) -> Tuple[DeliveryHealth, ...]:
        return tuple(self._health.values())

    # -- delivery ----------------------------------------------------------
    async def deliver(
        self,
        handler: EventHandlerLike,
        policy: SubscriberPolicy,
        event: Any,
    ) -> Optional[DeliveryFailure]:
        health = self.health(policy.name)
        if health.isolated:
            # 隔离后不再投递，但要计数：静默跳过等于隐藏问题。
            health.dropped_events += 1
            return None
        if _should_use_thread(handler, policy):
            return await self._deliver_in_thread(handler, policy, health, event)
        return await self._deliver_inline(handler, policy, health, event)

    async def _deliver_in_thread(
        self,
        handler: EventHandlerLike,
        policy: SubscriberPolicy,
        health: DeliveryHealth,
        event: Any,
    ) -> Optional[DeliveryFailure]:
        try:
            await self._await_bounded(
                asyncio.to_thread(handler, event), policy)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            return self._fail(policy, health, "timeout")
        except Exception as exc:  # noqa: BLE001 - 分类后由调用方决定可见性
            return self._fail(policy, health, "exception", exc)
        health.record_success()
        return None

    async def _deliver_inline(
        self,
        handler: EventHandlerLike,
        policy: SubscriberPolicy,
        health: DeliveryHealth,
        event: Any,
    ) -> Optional[DeliveryFailure]:
        started = self._clock()
        try:
            result = handler(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return self._fail(policy, health, "exception", exc)
        if inspect.isawaitable(result):
            try:
                await self._await_bounded(result, policy)
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                return self._fail(policy, health, "timeout")
            except Exception as exc:  # noqa: BLE001
                return self._fail(policy, health, "exception", exc)
            health.record_success()
            return None
        elapsed = self._clock() - started
        health.record_success()
        budget = policy.timeout_seconds
        if budget > 0 and elapsed > budget:
            health.sync_slow_count += 1
            return DeliveryFailure(
                subscriber=policy.name,
                kind="sync_slow",
                detail=f"{elapsed:.3f}s > {budget:.3f}s",
            )
        return None

    async def _await_bounded(
        self,
        awaitable: Awaitable[Any],
        policy: SubscriberPolicy,
    ) -> None:
        if policy.timeout_seconds <= 0:
            await awaitable
            return
        await asyncio.wait_for(awaitable, timeout=policy.timeout_seconds)

    def _fail(
        self,
        policy: SubscriberPolicy,
        health: DeliveryHealth,
        kind: FailureKind,
        error: Optional[BaseException] = None,
    ) -> DeliveryFailure:
        now = self._clock()
        health.record_failure(kind, now)
        isolated = False
        if (
            not policy.critical
            and not health.isolated
            and health.consecutive_failures >= policy.isolation_threshold
        ):
            health.isolated = True
            isolated = True
        detail = (
            f"{type(error).__name__}: {error}" if error is not None
            else "exceeded delivery budget"
        )
        return DeliveryFailure(
            subscriber=policy.name,
            kind=kind,
            error=error,
            isolated=isolated,
            critical=policy.critical,
            detail=detail[:500],
        )


def _handler_name(handler: object) -> str:
    return str(
        getattr(handler, "__qualname__", "")
        or getattr(handler, "__name__", "")
        or type(handler).__name__
    )


def _is_async_handler(handler: object) -> bool:
    if inspect.iscoroutinefunction(handler):
        return True
    call = getattr(handler, "__call__", None)
    return bool(call is not None and inspect.iscoroutinefunction(call))


def _should_use_thread(
    handler: EventHandlerLike,
    policy: SubscriberPolicy,
) -> bool:
    return policy.executor == "thread" and not _is_async_handler(handler)


def with_policy(policy: SubscriberPolicy, **changes: Any) -> SubscriberPolicy:
    """Small helper for composition code that needs to tweak one field."""
    return replace(policy, **changes)


def ensure_delivery_ready(
    bus: object,
    *,
    required: Tuple[str, ...] = (),
) -> None:
    """装配期/首个 turn 前的 fail-fast 校验。

    三件事必须在**开始跑之前**成立，否则问题会在半夜以"turn 卡住"的形式出现：

    1. ``required`` 里的关键订阅者已经挂上（否则事件没人落盘）；
    2. 所有 ``critical`` 策略都有超时上界（否则收尾可以无限等）；
    3. 所有 ``critical`` 策略都可抢占（``executor="thread"``，或注册期已确认的
       async handler——策略本身不携带 handler，这里只校验寄存器里的声明）。

    """
    delivery = getattr(bus, "delivery", None)
    policies = getattr(delivery, "policies", None)
    if not callable(policies):
        return
    registered = {policy.name: policy for policy in policies()}
    missing = [name for name in required if name not in registered]
    if missing:
        raise EventDeliveryError(
            "关键事件订阅者未挂载: " + ", ".join(missing)
            + "（事件不会被落盘；检查装配阶段是否被跳过）")
    for policy in registered.values():
        if not policy.critical:
            continue
        if policy.timeout_seconds <= 0:
            raise EventDeliveryError(
                f"critical 订阅者 {policy.name} 没有超时上界")
        if policy.executor != "thread":
            # 同步 handler + inline 已在注册期被拒；这里兜底策略被事后替换。
            raise EventDeliveryError(
                f"critical 订阅者 {policy.name} 不可抢占"
                "（需要 async handler 或 executor='thread'）")
