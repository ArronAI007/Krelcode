"""Personal single-user gateway quota wiring and provider-scoped limits."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence

import pytest

from krelcode.contracts.gateway_decision import (
    QuotaReservationDenied,
    TenantQuota,
)
from krelcode.contracts.gateway_request import GatewayContext
from krelcode.contracts.gateway_routing_policy import ModelRoutingMode
from krelcode.core.errors import LLMError
from krelcode.core.messages import Message
from krelcode.decision.llm.base import (
    EvidenceChannel,
    LLMEvent,
    ProviderCapabilities,
    StreamFinished,
    TextDelta,
    ToolSpec,
)
from krelcode.scheduling.bootstrap.composition.gateways import (
    configured_agent_gateway_quota,
)
from krelcode.scheduling.bootstrap.composition.providers import (
    build_gateway_quota,
    build_llm,
    build_scoped_llm_gateway,
)
from krelcode.scheduling.gateway.audit import InMemoryGatewayAudit
from krelcode.scheduling.bootstrap.parser import build_parser
from krelcode.scheduling.gateway.llm import LLMGateway, LLMGatewayDenied
from krelcode.scheduling.gateway.metrics import InMemoryGatewayMetrics
from krelcode.scheduling.gateway.quota import InMemoryTenantQuota


class _Provider:
    def __init__(self, name: str = "primary") -> None:
        self.name = name
        self.model = f"{name}-model"
        self.api_key = None
        self.capabilities = ProviderCapabilities()
        self.calls = 0

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None = None,
        *,
        evidence: EvidenceChannel | None = None,
    ) -> AsyncIterator[LLMEvent]:
        self.calls += 1
        yield TextDelta("ok")
        yield StreamFinished(
            Message.assistant("ok"),
            usage={"input_tokens": 2, "output_tokens": 1},
        )


def _context(request_id: str = "req-1") -> GatewayContext:
    return GatewayContext(request_id=request_id, tenant_id="local")


def test_gateway_quota_settings_build_and_disable() -> None:
    enabled = build_gateway_quota({
        "gateway": {
            "quota": {
                "enabled": True,
                "max_concurrent": 3,
                "max_requests_per_minute": 30,
                "max_tokens_per_minute": 3000,
                "max_cost_usd_per_task": 1.5,
                "window_seconds": 30,
                "provider_max_requests_per_minute": 7,
                "provider_max_tokens_per_minute": 700,
            },
        },
    })
    assert isinstance(enabled, InMemoryTenantQuota)
    assert enabled.quota.max_concurrent == 3
    assert enabled.quota.max_requests_per_minute == 30
    assert enabled.quota.max_tokens_per_minute == 3000
    assert enabled.quota.max_cost_usd_per_task == 1.5
    assert enabled.window_seconds == 30.0

    assert build_gateway_quota({
        "gateway": {"quota": {"enabled": False}},
    }) is None


def test_build_llm_uses_shared_quota_gateway_for_off_mode() -> None:
    parser = build_parser()
    args = parser.parse_args(["--provider", "openai", "--retries", "1"])
    llm = build_llm(args, {})
    assert isinstance(llm, LLMGateway)
    assert llm.routing_mode is ModelRoutingMode.OFF
    assert isinstance(llm.quota, InMemoryTenantQuota)

    disabled = build_llm(args, {"gateway": {"quota": {"enabled": False}}})
    assert isinstance(disabled, LLMGateway)
    assert disabled.quota is None


def test_configured_agent_gateway_quota_reuses_shared_instance() -> None:
    shared = InMemoryTenantQuota(TenantQuota(max_concurrent=1))
    assert configured_agent_gateway_quota(
        enterprise_enabled=False,
        quota=shared,
    ) is shared


def test_provider_rate_limit_is_independent_and_settles_actual_tokens() -> None:
    now = [0.0]
    quota = InMemoryTenantQuota(
        TenantQuota(
            max_concurrent=5,
            max_requests_per_minute=100,
            max_tokens_per_minute=1000,
        ),
        window_seconds=60.0,
        clock=lambda: now[0],
        provider_max_requests_per_minute=1,
        provider_max_tokens_per_minute=10,
    )
    first = quota.begin_request(
        "local",
        request_id="r1",
        estimated_tokens=4,
        provider="openai",
    )
    assert first.provider == "openai"
    with pytest.raises(QuotaReservationDenied) as denied:
        quota.begin_request(
            "local",
            request_id="r2",
            estimated_tokens=4,
            provider="openai",
        )
    assert denied.value.decision.route == "quota:provider_rate"
    assert denied.value.decision.metadata["provider"] == "openai"

    # Other providers keep an independent provider window.
    other = quota.begin_request(
        "local",
        request_id="r3",
        estimated_tokens=4,
        provider="anthropic",
    )
    assert other.provider == "anthropic"

    # Settlement updates the provider window from estimate to actual usage.
    quota.settle_request(
        first.reservation_id, tokens=8, cost_usd=0.0, usage_known=True)
    snapshot = quota.provider_quota_snapshot("openai")
    assert snapshot["requests_in_window"] == 1
    assert snapshot["tokens_in_window"] == 8

    # The provider request window expires independently of the global window.
    now[0] = 61.0
    renewed = quota.begin_request(
        "local",
        request_id="r4",
        estimated_tokens=4,
        provider="openai",
    )
    assert renewed.provider == "openai"


def test_llm_gateway_provider_quota_denial_is_audited_and_visible() -> None:
    provider = _Provider()
    quota = InMemoryTenantQuota(
        TenantQuota(max_concurrent=5),
        provider_max_requests_per_minute=1,
        provider_max_tokens_per_minute=1000,
    )
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"primary": provider},
        quota=quota,
        metrics=metrics,
    )

    async def drain(request_id: str) -> None:
        async for _event in gateway.stream(
            [Message.user("hello")],
            context=_context(request_id),
        ):
            pass

    asyncio.run(drain("req-1"))
    assert provider.calls == 1
    with pytest.raises(LLMGatewayDenied, match="provider primary"):
        asyncio.run(drain("req-2"))
    assert provider.calls == 1
    denied = [
        item for item in metrics.decisions
        if item.action == "llm.quota.deny"
    ]
    assert denied
    assert denied[-1].stage.value == "quota"
    assert denied[-1].result == "deny"


def test_gateway_quota_exhaustion_raises_and_denies_before_provider() -> None:
    provider = _Provider()
    quota = InMemoryTenantQuota(
        TenantQuota(
            max_concurrent=1,
            max_requests_per_minute=1,
            max_tokens_per_minute=1000,
        ),
    )
    gateway = LLMGateway({"primary": provider}, quota=quota)

    async def drain(request_id: str) -> None:
        async for _event in gateway.stream(
            [Message.user("hello")],
            context=_context(request_id),
        ):
            pass

    asyncio.run(drain("req-1"))
    with pytest.raises(LLMGatewayDenied):
        asyncio.run(drain("req-2"))
    assert provider.calls == 1


def test_scoped_subagent_gateway_shares_parent_quota() -> None:
    shared = InMemoryTenantQuota(TenantQuota(max_concurrent=1))
    child_metrics = InMemoryGatewayMetrics()
    wrapped = build_scoped_llm_gateway(
        "reviewer",
        _Provider("reviewer"),
        quota=shared,
        metrics=child_metrics,
        retries=2,
    )
    assert isinstance(wrapped, LLMGateway)
    assert wrapped.quota is shared
    assert wrapped.metrics is child_metrics
    assert wrapped.max_total_attempts == 3


def test_quota_denial_is_audited_with_provider_metadata() -> None:
    audit = InMemoryGatewayAudit()
    provider = _Provider()
    quota = InMemoryTenantQuota(
        TenantQuota(max_concurrent=5),
        provider_max_requests_per_minute=1,
        provider_max_tokens_per_minute=1000,
    )
    gateway = LLMGateway({"primary": provider}, quota=quota, audit=audit)

    async def drain(request_id: str) -> None:
        async for _event in gateway.stream(
            [Message.user("hello")],
            context=_context(request_id),
        ):
            pass

    asyncio.run(drain("req-1"))
    with pytest.raises(LLMGatewayDenied):
        asyncio.run(drain("req-2"))
    deny = next(
        item for item in audit.records
        if item.action == "llm.admit" and item.allowed is False
    )
    assert deny.reason.startswith("provider primary")
    assert deny.route == "quota:provider_rate"
