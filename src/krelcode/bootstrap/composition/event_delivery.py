"""订阅者策略的唯一装配点（T038/T039）。

为什么要一个装配点：``EventBus`` 的默认策略是"5 秒上界、非关键"，这对 UI/
telemetry 正好，但对 **recorder / audit** 不对——它们失败等于"这轮没有证据"，
必须 ``critical=True``（fail-closed）且 ``executor="thread"``（可被抢占）。
把"谁是关键订阅者"写在这里，而不是散在 6 个 ``subscribe`` 调用点。

装配期的失败一律转成 :class:`BuildStageError`：用户看到的是"哪个订阅者、
为什么不成立、怎么改"，而不是 subsribe 深处的 ``ValueError`` 堆栈。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional, Tuple

from ...core.event_dispatch import (
    EventDeliveryError,
    SubscriberPolicy,
    ensure_delivery_ready,
)
from ...core.events import EventBus, EventHandler
from ...core.settings import EventDeliverySettings, Settings
from ..application_stages.context import BuildStageError

__all__ = [
    "CRITICAL_SUBSCRIBERS",
    "SubscriberPolicies",
    "bind_subscriber",
    "policies_for",
    "require_ready",
]

#: 失败即"这轮没有证据"的订阅者：必须 fail-closed 且可被抢占。
CRITICAL_SUBSCRIBERS: Tuple[str, ...] = ("recorder", "audit")


@dataclass(frozen=True)
class SubscriberPolicies:
    """按角色（critical / advisory）生成策略；阈值只来自 EventDeliverySettings。"""

    settings: EventDeliverySettings

    def critical(self, name: str) -> SubscriberPolicy:
        return SubscriberPolicy(
            name=name,
            timeout_seconds=self.settings.subscriber_timeout_seconds,
            isolation_threshold=self.settings.subscriber_isolation_threshold,
            rebuildable=False,
            executor="thread",
            critical=True,
        )

    def advisory(
        self,
        name: str,
        *,
        rebuildable: bool = True,
    ) -> SubscriberPolicy:
        return SubscriberPolicy(
            name=name,
            timeout_seconds=self.settings.subscriber_timeout_seconds,
            isolation_threshold=self.settings.subscriber_isolation_threshold,
            rebuildable=rebuildable,
            executor="inline",
            critical=False,
        )


def policies_for(settings: object) -> SubscriberPolicies:
    """接受 ``Settings`` 或 ``EventDeliverySettings``（默认用文档默认值）。"""
    if isinstance(settings, Settings):
        return SubscriberPolicies(settings.event_delivery)
    if isinstance(settings, EventDeliverySettings):
        return SubscriberPolicies(settings)
    return SubscriberPolicies(EventDeliverySettings())


def bind_subscriber(
    bus: EventBus,
    handler: EventHandler,
    policy: SubscriberPolicy,
    *,
    source: str = "",
) -> Callable[[], None]:
    """订阅并在配置错误时给出可执行报错（启动期 fail-fast）。"""
    try:
        return bus.subscribe(handler, policy=policy)
    except ValueError as exc:
        where = f"（{source}）" if source else ""
        raise BuildStageError(
            f"事件订阅者配置错误{where}: {exc}\n"
            "  → 同一策略名只能挂一个订阅者；critical 订阅者必须是 async "
            "handler 或 executor='thread'。"
        ) from exc


def require_ready(
    bus: EventBus,
    *,
    required: Optional[Tuple[str, ...]] = None,
) -> None:
    """装配完成后校验关键订阅者已就位（失败即 BuildStageError）。"""
    try:
        ensure_delivery_ready(
            bus, required=CRITICAL_SUBSCRIBERS if required is None else required)
    except EventDeliveryError as exc:
        raise BuildStageError(
            f"事件投递未就绪: {exc}\n"
            "  → 关键订阅者缺席时事件不会落盘；检查装配阶段是否被跳过。"
        ) from exc
