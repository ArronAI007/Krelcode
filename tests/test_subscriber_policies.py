"""订阅者策略装配与启动期 fail-fast（T038/T039）。

守护的是"关键订阅者必须 fail-closed 且可抢占，配置错误在启动期就报"：
recorder/audit 失败等于"这轮没有证据"，不能悄悄降级成告警。
"""

from __future__ import annotations

import asyncio

import pytest

from krelcode.bootstrap.application_stages.context import BuildStageError
from krelcode.bootstrap.composition.event_delivery import (
    CRITICAL_SUBSCRIBERS,
    SubscriberPolicies,
    bind_subscriber,
    policies_for,
    require_ready,
)
from krelcode.core.event_dispatch import (
    EventDeliveryError,
    SubscriberPolicy,
    ensure_delivery_ready,
)
from krelcode.core.events import EventBus, RunStarted
from krelcode.core.settings import EventDeliverySettings, Settings


def _settings() -> Settings:
    return Settings.from_config({
        "event_delivery": {
            "subscriber_timeout_seconds": 2.5,
            "subscriber_isolation_threshold": 4,
        }
    })


def test_policies_come_from_event_delivery_settings() -> None:
    policies = policies_for(_settings())
    critical = policies.critical("recorder")
    advisory = policies.advisory("telemetry")

    assert critical.timeout_seconds == 2.5
    assert critical.isolation_threshold == 4
    assert critical.critical is True
    assert critical.executor == "thread", "关键订阅者必须可被抢占"
    assert critical.rebuildable is False, "recorder 事件不可重建"
    assert advisory.critical is False
    assert advisory.executor == "inline"
    assert advisory.timeout_seconds == 2.5, "阈值只能来自配置，不写魔法数"


def test_policies_for_accepts_both_shapes() -> None:
    direct = policies_for(EventDeliverySettings(subscriber_timeout_seconds=1.0))
    assert direct.critical("audit").timeout_seconds == 1.0
    fallback = policies_for(object())
    assert fallback.critical("audit").timeout_seconds == 5.0


def test_duplicate_policy_name_fails_at_assembly() -> None:
    bus = EventBus()
    policies = policies_for(_settings())
    bind_subscriber(bus, lambda event: None, policies.advisory("ui"))
    with pytest.raises(BuildStageError, match="事件订阅者配置错误"):
        bind_subscriber(bus, lambda event: None, policies.advisory("ui"))


def test_critical_sync_inline_subscriber_is_rejected() -> None:
    bus = EventBus()
    with pytest.raises(BuildStageError, match="executor"):
        bind_subscriber(
            bus,
            lambda event: None,
            SubscriberPolicy(
                name="inline-critical",
                timeout_seconds=1.0,
                isolation_threshold=1,
                rebuildable=False,
                executor="inline",
                critical=True,
            ),
        )


def test_registration_rejects_unpreemptible_critical_policy() -> None:
    bus = EventBus()
    with pytest.raises(ValueError, match="executor"):
        bus.subscribe(
            lambda event: None,
            policy=SubscriberPolicy(
                name="rogue",
                timeout_seconds=1.0,
                isolation_threshold=1,
                rebuildable=False,
                executor="inline",
                critical=True,
            ),
        )


def test_require_ready_reports_missing_critical_subscribers() -> None:
    bus = EventBus()
    with pytest.raises(BuildStageError) as excinfo:
        require_ready(bus)
    message = str(excinfo.value)
    for name in CRITICAL_SUBSCRIBERS:
        assert name in message
    assert "事件投递未就绪" in message


def test_require_ready_passes_when_critical_attached() -> None:
    bus = EventBus()
    policies = policies_for(_settings())

    async def recorder(event: object) -> None:
        return None

    async def audit(event: object) -> None:
        return None

    bind_subscriber(bus, audit, policies.critical("audit"))
    bind_subscriber(bus, recorder, policies.critical("recorder"))
    require_ready(bus)

    asyncio.run(bus.emit(RunStarted(user_input="hi")))
    names = {health.subscriber for health in bus.delivery_health()}
    assert {"audit", "recorder"} <= names


def test_ensure_ready_is_noop_for_plain_objects() -> None:
    class _Bare:
        pass

    ensure_delivery_ready(_Bare(), required=("recorder",))


def test_ensure_delivery_ready_enforces_required_names_via_core() -> None:
    bus = EventBus()
    with pytest.raises(EventDeliveryError, match="关键事件订阅者未挂载"):
        ensure_delivery_ready(bus, required=("recorder",))
